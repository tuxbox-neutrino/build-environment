import gzip
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from feedhelpers import make_feed
from tuxbox_release import feedpublish, retry
from tuxbox_release.config import Config, Machine
from tuxbox_release.feedindex import read_feed
from tuxbox_release.feedpublish import (published_feed, published_highwater,
                                        published_line,
                                        require_new_generation,
                                        switch_pointer, upload_generation,
                                        verify_generation_online,
                                        verify_line_online,
                                        verify_pointer_online)
from tuxbox_release.runner import RunAborted

BUILD_ID = "20270102T030000Z"
ARCHS = ("all", "cortexa15hf-neon-vfpv4", "hd51")
BASELINE = "ab" * 32


def _line_json(generation: str = BUILD_ID, baseline: str = BASELINE,
               rollback: str = "") -> str:
    return json.dumps({"generation": generation, "kernel_baseline": baseline,
                       "rollback": rollback},
                      indent=2, sort_keys=True) + "\n"


def make_config(tmp_path: Path, **extra) -> Config:
    return Config(
        work_root=tmp_path / "work", tmp_root=tmp_path / "ssd",
        archive_root=tmp_path / "archive", image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment", channel="release",
        mail_to="ops@example.org", token="secret",
        feed_base_url="https://feed.example.org/ipk/", feed_dest="feed-host:",
        feed_line="4.0", pr_authority="a1", **extra)


def _source(tmp_path: Path) -> Path:
    source = make_feed(tmp_path / "staging" / "hd51", {
        arch: [{"name": f"pkg-{arch}", "version": "1.0",
                "files": {"usr/share/x": arch.encode()}},
               {"name": f"lib-{arch}", "version": "2.0"}]
        for arch in ARCHS})
    (source / "highwater.json").write_text(
        json.dumps({"pkg-all": {"version": "1.0"}}), encoding="utf-8")
    (source / "line.json").write_text(_line_json(), encoding="utf-8")
    return source


# --- rsync ---------------------------------------------------------------

def _recording(calls: list, rc: int = 0):
    def fake_run(cmd, **kw):
        calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, rc, "", "x" * 400 + "rsync: boom")
    return fake_run


def test_a_generation_goes_up_in_one_rsync(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(feedpublish.subprocess, "run", _recording(calls))
    source = _source(tmp_path)

    upload_generation(make_config(tmp_path), "hd51", BUILD_ID, source, "")

    assert [cmd for cmd, _ in calls] == [[
        "rsync", "-a", "--checksum", "--delete", "--chmod=D755,F644",
        "--mkpath", "--fsync", "--timeout=120", f"{source}/",
        f"feed-host:4.0/.gen/hd51/{BUILD_ID}/"]]
    assert calls[0][1]["timeout"] == 3600
    assert calls[0][1]["errors"] == "replace"


@pytest.mark.parametrize("dest, link_dest", [
    # rrsync maps one leading slash to the directory it restricts to and
    # refuses ".." in --link-dest.
    ("feed-host:", "/4.0/.gen/hd51/20261201T030000Z/"),
    ("user@feed-host:", "/4.0/.gen/hd51/20261201T030000Z/"),
    ("feed-host:/srv/feed/", "/srv/feed/4.0/.gen/hd51/20261201T030000Z/"),
    ("feed-host://srv//feed/", "/srv/feed/4.0/.gen/hd51/20261201T030000Z/"),
    ("/srv/feed/", "/srv/feed/4.0/.gen/hd51/20261201T030000Z/"),
])
def test_unchanged_files_are_linked_to_the_previous_generation(
        tmp_path, monkeypatch, dest, link_dest):
    calls: list = []
    monkeypatch.setattr(feedpublish.subprocess, "run", _recording(calls))
    source = _source(tmp_path)
    cfg = Config(**{**make_config(tmp_path).__dict__, "feed_dest": dest})

    upload_generation(cfg, "hd51", BUILD_ID, source, "20261201T030000Z")

    assert [cmd for cmd, _ in calls] == [[
        "rsync", "-a", "--checksum", "--delete", "--chmod=D755,F644",
        "--mkpath", "--fsync", "--timeout=120", f"--link-dest={link_dest}", f"{source}/",
        f"{dest}4.0/.gen/hd51/{BUILD_ID}/"]]
    assert ".." not in link_dest


def test_undecodable_rsync_output_is_reported_and_not_raised(tmp_path,
                                                            monkeypatch):
    real = subprocess.run

    def rsync_with_latin1_output(cmd, **kw):
        script = ("import sys; sys.stderr.buffer.write("
                  "b'rsync: \\xe4nderung \\xff verweigert'); sys.exit(23)")
        return real([sys.executable, "-c", script], **kw)
    monkeypatch.setattr(feedpublish.subprocess, "run",
                        rsync_with_latin1_output)
    with pytest.raises(RuntimeError) as error:
        upload_generation(make_config(tmp_path), "hd51", BUILD_ID,
                          _source(tmp_path), "")
    assert not isinstance(error.value, ValueError)  # as UnicodeError is
    assert str(error.value).endswith("rsync: �nderung � verweigert")
    with pytest.raises(RuntimeError, match="Umschalten fehlgeschlagen"):
        switch_pointer(make_config(tmp_path), "hd51", BUILD_ID)


def test_a_failed_upload_is_reported_with_the_end_of_stderr(tmp_path, monkeypatch):
    calls: list = []
    monkeypatch.setattr(feedpublish.subprocess, "run", _recording(calls, rc=12))
    with pytest.raises(RuntimeError, match="hd51") as error:
        upload_generation(make_config(tmp_path), "hd51", BUILD_ID,
                          _source(tmp_path), "")
    assert str(error.value).endswith("rsync: boom")
    assert "x" * 300 not in str(error.value)
    assert len(calls) == len(retry.PAUSES) + 1


@pytest.mark.parametrize("failure", ["rc", "hang"])
@pytest.mark.parametrize("send", [
    lambda cfg, source: upload_generation(cfg, "hd51", BUILD_ID, source, ""),
    lambda cfg, source: switch_pointer(cfg, "hd51", BUILD_ID)],
    ids=["upload", "switch"])
def test_a_transfer_that_fails_is_repeated(tmp_path, monkeypatch, send,
                                           failure):
    # The same call again: rsync goes on from what has arrived.
    calls: list = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if len(calls) > 2:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if failure == "hang":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 12, "", "rsync: boom")
    monkeypatch.setattr(feedpublish.subprocess, "run", fake_run)
    send(make_config(tmp_path), _source(tmp_path))
    assert len(calls) == 3 and calls[0] == calls[1] == calls[2]


def test_a_signal_ends_a_transfer_for_good(tmp_path, monkeypatch):
    calls: list = []

    def stopped(cmd, **kw):
        calls.append(cmd)
        raise RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr(feedpublish.subprocess, "run", stopped)
    with pytest.raises(RunAborted):
        upload_generation(make_config(tmp_path), "hd51", BUILD_ID,
                          _source(tmp_path), "")
    assert len(calls) == 1


def test_a_hanging_upload_is_reported(tmp_path, monkeypatch):
    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(feedpublish.subprocess, "run", hang)
    with pytest.raises(RuntimeError, match="hd51"):
        upload_generation(make_config(tmp_path), "hd51", BUILD_ID,
                          _source(tmp_path), "")


@pytest.mark.parametrize("build_id, previous", [
    ("../x", ""), ("", ""), (BUILD_ID, "../../4.1"), (BUILD_ID, ".hidden")])
def test_a_generation_name_must_be_a_plain_directory(tmp_path, monkeypatch,
                                                      build_id, previous):
    calls: list = []
    monkeypatch.setattr(feedpublish.subprocess, "run", _recording(calls))
    with pytest.raises(RuntimeError, match="hd51"):
        upload_generation(make_config(tmp_path), "hd51", build_id,
                          _source(tmp_path), previous)
    assert calls == []


def test_the_pointer_is_switched_by_sending_one_symbolic_link(tmp_path, monkeypatch):
    seen: list = []

    def fake_run(cmd, **kw):
        link = Path(cmd[-2])
        seen.append((cmd, link.name, link.is_symlink(),
                     os.readlink(link) if link.is_symlink() else None, kw))
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr(feedpublish.subprocess, "run", fake_run)

    switch_pointer(make_config(tmp_path), "hd51", BUILD_ID)

    (cmd, name, is_link, target, kw), = seen
    assert cmd[:4] == ["rsync", "-l", "--fsync", "--timeout=120"]
    assert cmd[-1] == "feed-host:4.0/"
    assert kw["errors"] == "replace"
    assert (name, is_link, target) == ("hd51", True, f".gen/hd51/{BUILD_ID}")
    assert kw.get("timeout")
    assert not Path(cmd[-2]).parent.exists(), "temporary directory left behind"


@pytest.mark.parametrize("failure", ["rc", "hang"])
def test_a_failed_switch_is_reported_and_leaves_nothing_behind(tmp_path, monkeypatch,
                                                               failure):
    links: list = []

    def fake_run(cmd, **kw):
        links.append(Path(cmd[-2]))
        if failure == "hang":
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 23, "", "rsync: denied")
    monkeypatch.setattr(feedpublish.subprocess, "run", fake_run)

    with pytest.raises(RuntimeError, match="Feed hd51: Umschalten fehlgeschlagen"):
        switch_pointer(make_config(tmp_path), "hd51", BUILD_ID)
    assert not links[0].parent.exists(), "temporary directory left behind"


# --- HTTP ----------------------------------------------------------------

class FeedHandler(SimpleHTTPRequestHandler):
    """Serves a directory; a test can make it redirect, fail or hang up.

    trickle_suffix makes it send matching files one byte at a time;
    short_suffix makes it declare more bytes than it sends, then hang up;
    answer_for answers a matching path with the given callable. fail()
    disturbs single requests, whatever they ask for.
    """
    protocol_version = "HTTP/1.1"
    redirect_suffix = ""
    trickle_suffix = ""
    short_suffix = ""
    status_for: dict[str, int] = {}
    answer_for: dict = {}
    drop_requests = 0
    connections = 0
    requests = 0
    failures: tuple = ()

    @classmethod
    def fail(cls, *failures, after: int = 0) -> None:
        """Answer the next requests with failures, one each: a status or a
        callable. after of them go through first."""
        cls.failures = (None,) * after + failures

    def log_message(self, *args):
        pass

    def setup(self):
        type(self).connections += 1
        super().setup()

    def _trickle(self) -> None:
        body = Path(self.translate_path(self.path)).read_bytes()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            for byte in body:
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _special(self) -> bool:
        cls = type(self)
        cls.requests += 1
        if cls.failures:
            failure, *rest = cls.failures
            cls.failures = tuple(rest)
            if callable(failure):
                failure(self)
                self.close_connection = True
                return True
            if failure is not None:
                self.send_error(failure)
                return True
        if cls.drop_requests:
            cls.drop_requests -= 1
            self.close_connection = True
            return True
        if cls.trickle_suffix and self.path.endswith(cls.trickle_suffix):
            self._trickle()
            return True
        if cls.short_suffix and self.path.endswith(cls.short_suffix):
            body = Path(self.translate_path(self.path)).read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body) + 10))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return True
        if cls.redirect_suffix and self.path.endswith(cls.redirect_suffix):
            self.send_response(302)
            self.send_header("Location", self.path + "?redirected=1")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return True
        for suffix, status in cls.status_for.items():
            if self.path.endswith(suffix):
                self.send_error(status)
                return True
        for suffix, answer in cls.answer_for.items():
            if self.path.endswith(suffix):
                answer(self)
                self.close_connection = True
                return True
        return False

    def do_GET(self):
        if not self._special():
            super().do_GET()

    def do_HEAD(self):
        if not self._special():
            super().do_HEAD()


@pytest.fixture
def server(tmp_path):
    www = tmp_path / "www"
    www.mkdir()

    class Handler(FeedHandler):
        status_for = {}
        answer_for = {}
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                partial(Handler, directory=str(www)))
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        cfg = Config(**{**make_config(tmp_path).__dict__,
                        "feed_base_url":
                        f"http://127.0.0.1:{httpd.server_port}/ipk/"})
        yield cfg, www / "ipk" / "4.0", Handler
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _serve_generation(line: Path, source: Path) -> Path:
    served = line / ".gen" / "hd51" / BUILD_ID
    shutil.copytree(source, served)
    return served


def _serve_pointer(line: Path, source: Path) -> Path:
    served = _serve_generation(line, source)
    (line / "hd51").symlink_to(Path(".gen") / "hd51" / BUILD_ID)
    return served


def test_a_complete_generation_verifies_over_one_connection(tmp_path, server):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_generation(line, source)
    verify_generation_online(cfg, "hd51", BUILD_ID, source)
    assert handler.connections == 1


def test_a_dropped_connection_is_reopened_once(tmp_path, server):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_generation(line, source)
    handler.drop_requests = 1
    verify_generation_online(cfg, "hd51", BUILD_ID, source)
    assert handler.connections == 2


def test_a_connection_that_keeps_dropping_is_an_error(tmp_path, server):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_generation(line, source)
    handler.drop_requests = 1000
    with pytest.raises(RuntimeError, match="hd51/all/Packages.gz"):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


#: Everything that asks the feed server, with the line of _serve_pointer.
CHECKS = {
    "line": lambda cfg, source: published_line(cfg, "hd51"),
    "table": lambda cfg, source: published_highwater(cfg, "hd51"),
    "indexes": lambda cfg, source: published_feed(cfg, "hd51", ARCHS),
    "new": lambda cfg, source: require_new_generation(
        cfg, "hd51", "20270103T030000Z", ARCHS),
    "generation": lambda cfg, source: verify_generation_online(
        cfg, "hd51", BUILD_ID, source),
    "pointer": lambda cfg, source: verify_pointer_online(
        cfg, "hd51", BUILD_ID, source),
    "packages": lambda cfg, source: verify_line_online(
        cfg, "hd51", read_feed(source)),
}


@pytest.mark.parametrize("check", CHECKS.values(), ids=CHECKS)
def test_whichever_request_fails_the_check_goes_on(tmp_path, server, check):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    undisturbed = check(cfg, source)
    requests, handler.requests = handler.requests, 0
    assert requests
    for place in range(requests):
        handler.fail(502, after=place)
        assert check(cfg, source) == undisturbed
        assert not handler.failures
    assert handler.requests == requests * (requests + 1)


def _cut_off(handler) -> None:
    """The start of an answer, then nothing more."""
    handler.send_response(200)
    handler.send_header("Content-Length", "100")
    handler.end_headers()
    handler.wfile.write(b"{")


def _hang(handler) -> None:
    time.sleep(0.4)


def _hang_up(handler) -> None:
    pass


@pytest.mark.parametrize("failures", [
    (408,), (425,), (429,), (500,), (502,), (503,), (504,), (_cut_off,),
    (_hang,), (_hang_up, _hang_up), (502, _hang_up, _hang_up, _cut_off, 503)],
    ids=lambda failures: "-".join(getattr(failure, "__name__", str(failure))
                                  for failure in failures))
def test_a_server_that_cannot_answer_just_now_is_asked_again(
        tmp_path, server, monkeypatch, failures):
    cfg, line, handler = server
    _serve_pointer(line, _source(tmp_path))
    monkeypatch.setattr(feedpublish, "VERIFY_TIMEOUT", 0.2)
    handler.fail(*failures)
    assert published_line(cfg, "hd51")["generation"] == BUILD_ID
    assert not handler.failures


@pytest.mark.parametrize("answer, error", [
    (401, "HTTP-Status 401"), (403, "HTTP-Status 403"),
    (404, "fehlt auf dem Server \\(404\\)"),
    (lambda handler: _answer(302, [("Location", "/x")])(handler),
     "HTTP-Weiterleitung \\(302\\)"),
    (lambda handler: _answer(200, [("Content-Length", "x")])(handler),
     "Antwort mit unklarer Laenge"),
    (lambda handler: _answer(200, [("Content-Length", "1")], b"x")(handler),
     "Inhalt weicht ab")],
    ids=["401", "403", "404", "redirect", "unclear", "other content"])
def test_an_answer_that_says_what_is_wrong_is_asked_for_once(
        tmp_path, server, answer, error):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_generation(line, source)
    handler.fail(answer)
    with pytest.raises(RuntimeError, match=(
            f"^Feed hd51/all/Packages.gz: {error}$")):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)
    assert handler.requests == 1


@pytest.mark.parametrize("read", [published_line, published_highwater])
def test_a_record_can_be_asked_for_once(tmp_path, server, read):
    cfg, line, handler = server
    _serve_pointer(line, _source(tmp_path))
    handler.fail(502)
    with pytest.raises(RuntimeError, match="HTTP-Status 502"):
        read(cfg, "hd51", once=True)
    assert handler.requests == 1


def test_the_pauses_count_towards_the_deadline_of_a_check(tmp_path, server,
                                                          monkeypatch):
    cfg, _, handler = server
    handler.status_for = {"/line.json": 502}
    monkeypatch.setattr(feedpublish, "VERIFY_DEADLINE", 1)
    monkeypatch.setattr(retry, "PAUSES", (0.4,) * 100)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51: Online-Pruefung nach 1 s abgebrochen$")):
        published_line(cfg, "hd51")
    assert time.monotonic() - started < 5


def test_a_missing_ipk_is_found(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_generation(line, source)
    (served / "hd51" / "lib-hd51_2.0_hd51.ipk").unlink()
    with pytest.raises(RuntimeError, match="hd51/hd51/lib-hd51_2.0_hd51.ipk"):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


def test_a_truncated_ipk_is_found(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_generation(line, source)
    ipk = served / "all" / "pkg-all_1.0_all.ipk"
    ipk.write_bytes(ipk.read_bytes()[:-1])
    with pytest.raises(RuntimeError, match="hd51/all/pkg-all_1.0_all.ipk: .*Groesse"):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


def test_a_changed_index_is_found(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_generation(line, source)
    (served / "cortexa15hf-neon-vfpv4" / "Packages.gz").write_bytes(b"stale")
    with pytest.raises(RuntimeError,
                       match="hd51/cortexa15hf-neon-vfpv4/Packages.gz: .*weicht ab"):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


def test_a_changed_highwater_table_is_found(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_generation(line, source)
    (served / "highwater.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="hd51/highwater.json: .*weicht ab"):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


def test_a_changed_line_json_is_found(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_generation(line, source)
    (served / "line.json").write_text(_line_json(baseline=""),
                                      encoding="utf-8")
    with pytest.raises(RuntimeError, match="hd51/line.json: .*weicht ab"):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


@pytest.mark.parametrize("suffix", ["/Packages.gz", ".ipk", "/highwater.json"])
def test_a_redirect_is_never_followed(tmp_path, server, suffix):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_generation(line, source)
    handler.redirect_suffix = suffix
    with pytest.raises(RuntimeError, match="Weiterleitung"):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


def test_a_generation_without_architectures_is_refused(tmp_path, server):
    cfg, _, _ = server
    empty = tmp_path / "staging" / "hd51"
    empty.mkdir(parents=True)
    (empty / "highwater.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="hd51"):
        verify_generation_online(cfg, "hd51", BUILD_ID, empty)


def test_the_pointer_serves_the_new_indexes(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    verify_pointer_online(cfg, "hd51", BUILD_ID, source)
    (served / "all" / "Packages.gz").write_bytes(b"old generation")
    with pytest.raises(RuntimeError, match="hd51/all/Packages.gz"):
        verify_pointer_online(cfg, "hd51", BUILD_ID, source)


def test_a_pointer_to_another_generation_with_the_same_indexes_is_refused(
        tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    (served / "line.json").write_text(_line_json("20261201T030000Z"),
                                      encoding="utf-8")
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51: der Zeiger bedient 20261201T030000Z statt "
            f"{BUILD_ID}$")):
        verify_pointer_online(cfg, "hd51", BUILD_ID, source)


def test_a_pointer_that_serves_an_older_table_is_refused(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    (served / "highwater.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError,
                       match="^Feed hd51/highwater.json: Inhalt weicht ab$"):
        verify_pointer_online(cfg, "hd51", BUILD_ID, source)


def test_a_pointer_without_line_json_is_refused(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    (served / "line.json").unlink()
    with pytest.raises(RuntimeError, match="hd51/line.json"):
        verify_pointer_online(cfg, "hd51", BUILD_ID, source)


def test_the_published_line_is_read_behind_the_pointer(tmp_path, server):
    cfg, line, _ = server
    served = _serve_pointer(line, _source(tmp_path))
    assert published_line(cfg, "hd51") == {"generation": BUILD_ID,
                                           "kernel_baseline": BASELINE,
                                           "rollback": ""}
    (served / "line.json").write_text(_line_json(rollback="20261201T030000Z"))
    assert published_line(cfg, "hd51")["rollback"] == "20261201T030000Z"


def test_a_line_without_line_json_has_no_published_line(tmp_path, server):
    cfg, line, _ = server
    assert published_line(cfg, "hd51") is None
    served = _serve_pointer(line, _source(tmp_path))
    (served / "line.json").unlink()
    assert published_line(cfg, "hd51") is None


def _line(**fields) -> bytes:
    return json.dumps({"generation": BUILD_ID, "kernel_baseline": "",
                       "rollback": "", **fields}).encode()


@pytest.mark.parametrize("body", [
    b"not json", b"[]", b"\xff\xfe",
    json.dumps({"generation": BUILD_ID}).encode(),
    json.dumps({"generation": BUILD_ID, "kernel_baseline": ""}).encode(),
    _line(extra=""), _line(kernel_baseline=None), _line(generation="../x"),
    _line(generation="2027"), _line(kernel_baseline="x"),
    _line(rollback=None), _line(rollback="../x"), _line(rollback="2026")])
def test_a_malformed_published_line_is_an_error(tmp_path, server, body):
    cfg, line, _ = server
    served = _serve_pointer(line, _source(tmp_path))
    (served / "line.json").write_bytes(body)
    with pytest.raises(RuntimeError, match="^Feed hd51/line.json: "):
        published_line(cfg, "hd51")


def test_a_server_error_is_not_a_missing_line(tmp_path, server):
    cfg, _, handler = server
    handler.status_for = {"/line.json": 500}
    with pytest.raises(RuntimeError, match="500"):
        published_line(cfg, "hd51")


def test_a_generation_the_server_does_not_have_may_be_uploaded(tmp_path,
                                                               server):
    cfg, line, _ = server
    _serve_pointer(line, _source(tmp_path))  # BUILD_ID exists, this does not
    require_new_generation(cfg, "hd51", "20270103T030000Z", ARCHS)


def test_a_generation_with_only_package_files_may_be_uploaded_again(
        tmp_path, server):
    # An upload that stopped before any index left nothing a box can read.
    cfg, line, _ = server
    source = _source(tmp_path)
    partial = line / ".gen" / "hd51" / BUILD_ID / "all"
    partial.mkdir(parents=True)
    shutil.copy(source / "all" / "pkg-all_1.0_all.ipk", partial)
    require_new_generation(cfg, "hd51", BUILD_ID, ARCHS)


@pytest.mark.parametrize("keep", ["line.json", "highwater.json",
                                  "hd51/Packages.gz"])
def test_a_generation_the_server_has_is_never_uploaded_again(tmp_path, server,
                                                             keep):
    cfg, line, _ = server
    source = _source(tmp_path)
    generation = line / ".gen" / "hd51" / BUILD_ID
    (generation / keep).parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(source / keep, generation / keep)
    with pytest.raises(RuntimeError, match=(
            f"^Generation {BUILD_ID} gibt es auf dem Server schon$")):
        require_new_generation(cfg, "hd51", BUILD_ID, ARCHS)


def test_a_server_error_does_not_count_as_a_new_generation(tmp_path, server):
    cfg, _, handler = server
    handler.status_for = {"/highwater.json": 503}
    with pytest.raises(RuntimeError, match="503"):
        require_new_generation(cfg, "hd51", BUILD_ID, ARCHS)


def test_every_package_of_the_line_is_reachable(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    verify_line_online(cfg, "hd51", read_feed(source))


@pytest.mark.parametrize("damage", ["missing", "truncated"])
def test_a_line_with_a_broken_package_names_the_repair(tmp_path, server,
                                                       damage):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    ipk = served / "hd51" / "lib-hd51_2.0_hd51.ipk"
    if damage == "missing":
        ipk.unlink()
    else:
        ipk.write_bytes(ipk.read_bytes()[:-1])
    with pytest.raises(RuntimeError) as error:
        verify_line_online(cfg, "hd51", read_feed(source))
    message = str(error.value)
    assert message.startswith("Feed hd51/hd51/lib-hd51_2.0_hd51.ipk: ")
    assert "tuxbox-release feed-rollback --machine hd51" in message


@pytest.mark.parametrize("deadline, message", [
    (60, ": HTTP-Status 502$"),
    (0.5, "^Feed hd51: Online-Pruefung nach 0.5 s abgebrochen$")],
    ids=["all attempts", "all the time"])
def test_a_server_that_does_not_answer_is_no_broken_line(
        tmp_path, server, monkeypatch, deadline, message):
    # Rolling the line back would not help.
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    handler.status_for = {".ipk": 502}
    monkeypatch.setattr(feedpublish, "VERIFY_DEADLINE", deadline)
    monkeypatch.setattr(retry, "PAUSES", (0.3, 0.3))
    with pytest.raises(RuntimeError, match=message):
        verify_line_online(cfg, "hd51", read_feed(source))


@pytest.mark.parametrize("check", CHECKS.values(), ids=CHECKS)
def test_a_signal_ends_the_waiting_of_a_check(tmp_path, server, monkeypatch,
                                              check):
    # As what it is: the run has to stop, and the line is not broken.
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_pointer(line, source)

    def stopped(seconds):
        raise RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr(retry.time, "sleep", stopped)
    handler.fail(502)
    with pytest.raises(RunAborted, match="^SIGTERM erhalten, Lauf abgebrochen$"):
        check(cfg, source)
    assert handler.requests == 1


def test_the_published_feed_is_read_behind_the_pointer(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    assert published_feed(cfg, "hd51", ARCHS) == read_feed(source)


def test_a_line_without_this_machine_has_no_published_feed(tmp_path, server):
    cfg, _, _ = server
    assert published_feed(cfg, "hd51", ARCHS) is None


def test_a_published_feed_missing_one_architecture_is_an_error(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    shutil.rmtree(served / "hd51")
    with pytest.raises(RuntimeError, match="hd51/hd51/Packages.gz") as error:
        published_feed(cfg, "hd51", ARCHS)
    assert "tuxbox-release feed-rollback --machine hd51" in str(error.value)


def test_a_server_error_is_not_an_empty_feed(tmp_path, server):
    cfg, _, handler = server
    handler.status_for = {"/Packages.gz": 500}
    with pytest.raises(RuntimeError, match="500"):
        published_feed(cfg, "hd51", ARCHS)


def test_an_unreadable_published_index_is_an_error(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    (served / "all" / "Packages.gz").write_bytes(b"not gzip")
    with pytest.raises(RuntimeError, match="hd51/all/Packages.gz"):
        published_feed(cfg, "hd51", ARCHS)


def test_the_published_highwater_table_is_read(tmp_path, server):
    cfg, line, _ = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    assert published_highwater(cfg, "hd51") == {"pkg-all": {"version": "1.0"}}


def test_no_published_highwater_table_is_none(tmp_path, server):
    cfg, _, _ = server
    assert published_highwater(cfg, "hd51") is None


@pytest.mark.parametrize("body", [b"not json", b"[]", b'{"a": 1}'])
def test_a_malformed_published_highwater_table_is_an_error(tmp_path, server, body):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    (served / "highwater.json").write_bytes(body)
    with pytest.raises(RuntimeError, match="hd51/highwater.json"):
        published_highwater(cfg, "hd51")


def test_a_server_error_is_not_a_missing_highwater_table(tmp_path, server):
    cfg, _, handler = server
    handler.status_for = {"/highwater.json": 503}
    with pytest.raises(RuntimeError, match="503"):
        published_highwater(cfg, "hd51")


def test_a_check_that_takes_too_long_in_all_is_abandoned(tmp_path, server,
                                                         monkeypatch):
    # Each byte arrives well within the per-request timeout; only the
    # deadline of the whole check ends it.
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    handler.trickle_suffix = "/Packages.gz"
    monkeypatch.setattr(feedpublish, "VERIFY_DEADLINE", 1)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51: Online-Pruefung nach 1 s abgebrochen$")):
        verify_pointer_online(cfg, "hd51", BUILD_ID, source)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("call, where", [
    (lambda cfg: published_feed(cfg, "hd51", ARCHS), "hd51/all/Packages.gz"),
    (lambda cfg: published_line(cfg, "hd51"), "hd51/line.json"),
    (lambda cfg: published_highwater(cfg, "hd51"), "hd51/highwater.json")])
def test_an_answer_too_large_as_received_is_refused(tmp_path, server,
                                                    monkeypatch, call, where):
    cfg, line, handler = server
    _serve_pointer(line, _source(tmp_path))
    monkeypatch.setattr(feedpublish, "MAX_RESPONSE", 20)
    with pytest.raises(RuntimeError,
                       match=f"^Feed {where}: Antwort zu gross$"):
        call(cfg)
    assert handler.requests == 1, "it says what is wrong, like a 404"


def test_an_index_too_large_when_unpacked_is_refused(tmp_path, server,
                                                     monkeypatch):
    cfg, line, _ = server
    source = _source(tmp_path)
    served = _serve_pointer(line, source)
    unpacked = {arch: len((source / arch / "Packages").read_bytes())
                for arch in ARCHS}
    monkeypatch.setattr(feedpublish, "MAX_INDEX", unpacked["all"] - 1)
    with pytest.raises(RuntimeError,
                       match="^Feed hd51/all/Packages.gz: Antwort zu gross$"):
        published_feed(cfg, "hd51", ARCHS)
    monkeypatch.setattr(feedpublish, "MAX_INDEX", max(unpacked.values()))
    assert published_feed(cfg, "hd51", ARCHS) == read_feed(source)
    # Two members are read like gzip does; trailing garbage is refused.
    gz = served / "all" / "Packages.gz"
    plain = (source / "all" / "Packages").read_bytes()
    half = len(plain) // 2
    gz.write_bytes(gzip.compress(plain[:half]) + gzip.compress(plain[half:]))
    assert published_feed(cfg, "hd51", ARCHS)["all"] == read_feed(source)["all"]
    gz.write_bytes(gzip.compress(plain) + b"garbage")
    with pytest.raises(RuntimeError, match="hd51/all/Packages.gz: Index "
                                           "unlesbar"):
        published_feed(cfg, "hd51", ARCHS)


@pytest.mark.parametrize("call", [
    lambda cfg, source: published_feed(cfg, "hd51", ARCHS),
    lambda cfg, source: verify_pointer_online(cfg, "hd51", BUILD_ID, source)])
def test_an_answer_shorter_than_it_declares_is_refused(tmp_path, server,
                                                       call):
    # Every byte of the real index arrives; the declared length does not.
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    handler.short_suffix = "all/Packages.gz"
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51/all/Packages.gz: Antwort unvollstaendig$")):
        call(cfg, source)


def _answer(status: int, headers: list[tuple[str, str]],
            body: bytes = b"", chunked: bool = False):
    """An answer as written, Content-Length headers included."""
    def answer(handler) -> None:
        handler.send_response(status)
        for name, value in headers:
            handler.send_header(name, value)
        handler.end_headers()
        if handler.command == "HEAD" or status in (204, 304):
            return
        if chunked:
            handler.wfile.write(f"{len(body):x}\r\n".encode() + body +
                                b"\r\n0\r\n\r\n")
        else:
            handler.wfile.write(body)
    return answer


@pytest.mark.parametrize("lengths", [
    ["{n}, {n}"], ["{n}", "{m}"], ["{n}", "{n}"], ["+{n}"], ["{n}.0"],
    ["0x{n}"], ["-1"], [""], ["{n} {n}"]])
def test_an_answer_with_an_unclear_length_is_refused(tmp_path, server,
                                                     lengths):
    # The whole file arrives; how long it is meant to be is unclear.
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    body = (source / "all" / "Packages.gz").read_bytes()
    headers = [("Content-Length", value.format(n=len(body), m=len(body) + 1))
               for value in lengths]
    handler.answer_for = {"all/Packages.gz": _answer(200, headers, body)}
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51/all/Packages.gz: Antwort mit unklarer Laenge$")):
        published_feed(cfg, "hd51", ARCHS)


def test_a_head_answer_with_an_unclear_length_is_refused(tmp_path, server):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_generation(line, source)
    ipk = sorted((source / "all").glob("*.ipk"))[0]
    size = ipk.stat().st_size
    handler.answer_for = {ipk.name: _answer(
        200, [("Content-Length", f"{size}, {size}")])}
    with pytest.raises(RuntimeError, match=(
            f"^Feed hd51/all/{re.escape(ipk.name)}: Antwort mit unklarer "
            f"Laenge$")):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)


def test_a_chunked_answer_is_not_measured_by_its_length_header(tmp_path,
                                                                server):
    cfg, line, handler = server
    source = _source(tmp_path)
    _serve_pointer(line, source)
    body = (source / "all" / "Packages.gz").read_bytes()
    handler.answer_for = {"all/Packages.gz": _answer(
        200, [("Transfer-Encoding", "chunked"),
              ("Content-Length", str(len(body) + 10))], body, chunked=True)}
    assert published_feed(cfg, "hd51", ARCHS) == read_feed(source)


def test_an_answer_without_a_body_is_not_measured(tmp_path, server):
    # A 304 names the length of the file it does not send.
    cfg, line, handler = server
    _serve_pointer(line, _source(tmp_path))
    handler.answer_for = {"/line.json": _answer(
        304, [("Content-Length", "1234")])}
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51/line.json: HTTP-Weiterleitung \\(304\\)$")):
        published_line(cfg, "hd51")

# --- HTTPS -----------------------------------------------------------------

def _openssl(directory: Path, *args: str) -> None:
    subprocess.run(["openssl", *args], cwd=directory, check=True,
                   capture_output=True)


def _test_ca(directory: Path) -> tuple[Path, Path, Path]:
    """A CA made for this test and a certificate for 127.0.0.1 it signed."""
    curve = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-nodes"]
    _openssl(directory, "req", "-x509", *curve, "-keyout", "ca.key",
             "-out", "ca.pem", "-days", "2", "-subj", "/CN=Feed Test CA",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    _openssl(directory, "req", *curve, "-keyout", "server.key",
             "-out", "server.csr", "-subj", "/CN=127.0.0.1")
    (directory / "server.ext").write_text(
        "subjectAltName=IP:127.0.0.1\n"
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n")
    _openssl(directory, "x509", "-req", "-in", "server.csr", "-CA", "ca.pem",
             "-CAkey", "ca.key", "-CAcreateserial", "-out", "server.pem",
             "-days", "2", "-extfile", "server.ext")
    return directory / "ca.pem", directory / "server.pem", \
        directory / "server.key"


@pytest.fixture
def tls_server(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl is not installed")
    keys = tmp_path / "keys"
    keys.mkdir()
    ca, certificate, key = _test_ca(keys)
    www = tmp_path / "www"
    www.mkdir()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                partial(FeedHandler, directory=str(www)))
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        cfg = Config(**{**make_config(tmp_path).__dict__,
                        "feed_base_url":
                        f"https://127.0.0.1:{httpd.server_port}/ipk/"})
        yield cfg, www / "ipk" / "4.0", ca
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_https_trusts_only_what_the_trust_store_holds(tmp_path, tls_server,
                                                      monkeypatch):
    cfg, line, ca = tls_server
    source = _source(tmp_path)
    _serve_generation(line, source)
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51/all/Packages.gz: HTTP-Pruefung fehlgeschlagen: "
            ".*CERTIFICATE_VERIFY_FAILED")):
        verify_generation_online(cfg, "hd51", BUILD_ID, source)

    trusted = ssl.create_default_context(cafile=ca)
    monkeypatch.setattr(feedpublish.ssl, "create_default_context",
                        lambda: trusted)
    verify_generation_online(cfg, "hd51", BUILD_ID, source)


def test_requests_ask_past_caches(tmp_path, server):
    cfg, line, handler = server
    seen: list = []
    original = handler.do_GET

    def recording(self):
        seen.append(self.headers.get("Cache-Control"))
        original(self)
    handler.do_GET = recording
    assert published_highwater(cfg, "hd51") is None
    assert seen == ["no-cache"]
