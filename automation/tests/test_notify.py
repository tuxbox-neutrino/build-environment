from datetime import date
from pathlib import Path

import os
import subprocess

import pytest
from tuxbox_release import notify
from tuxbox_release.config import Config, Machine
from tuxbox_release.notify import (deadman_message, issue_fingerprint,
                                   mail_subject, open_issue, send_mail)


def state(build_id, status="ok"):
    return {"build_id": build_id, "phases": [{"phase": "finish", "status": status}]}


def test_silent_when_this_month_succeeded():
    assert deadman_message(state("20261001T060000Z"), date(2026, 10, 15)) is None


def test_alarms_when_no_run_happened_this_month():
    msg = deadman_message(state("20260901T060000Z"), date(2026, 10, 15))
    assert msg is not None and "2026-10" in msg


def test_alarms_when_nothing_ever_ran():
    assert deadman_message(None, date(2026, 10, 15)) is not None


def test_stays_silent_during_the_grace_period():
    assert deadman_message(state("20260901T060000Z"), date(2026, 10, 2)) is None


def test_alarms_when_this_months_run_failed():
    msg = deadman_message(state("20261001T060000Z", status="failed"), date(2026, 10, 15))
    assert msg is not None


def test_the_alarm_names_the_command_for_a_release_left_open():
    failed = {**state("20261001T060000Z", status="release-open"),
              "release": {"tag": "v4.0.35.501-2026.10"}}
    command = "tuxbox-release publish --run 20261001T060000Z"
    assert command in deadman_message(failed, date(2026, 10, 15))
    # With only its copy in the archive missing, the release is out.
    failed["phases"].append({"phase": "publish", "status": "ok",
                             "archive_error": "No space left"})
    assert "publish" not in deadman_message(failed, date(2026, 10, 15))
    failed["phases"].pop()
    del failed["release"]
    assert "publish" not in deadman_message(failed, date(2026, 10, 15))


def test_the_alarm_asks_for_a_new_run_after_a_rollback():
    withdrawn = {**state("20261001T060000Z", status="release-open"),
                 "release": {"tag": "v4.0.35.501-2026.10"},
                 "machines": {"hd51": {"rolled_back": "20260901T060000Z"}}}
    text = deadman_message(withdrawn, date(2026, 10, 15))
    assert "publish" not in text and text.endswith("neuen Monatsbuild.")


def test_missing_wakeup_is_named_as_the_likely_cause():
    msg = deadman_message(state("20260901T060000Z"), date(2026, 10, 15))
    assert "aufgewacht" in msg


def test_fingerprint_is_stable_for_the_same_failure():
    a = issue_fingerprint("hd51", "do_compile failed in linux-tuxbox")
    b = issue_fingerprint("hd51", "do_compile failed in linux-tuxbox")
    assert a == b and len(a) == 12


def test_fingerprint_differs_per_machine():
    assert issue_fingerprint("hd51", "x") != issue_fingerprint("hd60", "x")


def test_the_mail_subject_names_the_host_at_runtime(monkeypatch):
    # It used to be hard-coded, which put the machine's name into a public
    # repository and made the code wrong on any other host.
    monkeypatch.setattr("tuxbox_release.notify.socket.gethostname",
                        lambda: "somehost")
    assert mail_subject("Monatsbuild fehlt") == "somehost: Monatsbuild fehlt"


def test_the_log_excerpt_keeps_only_error_lines(tmp_path):
    from tuxbox_release.notify import log_excerpt
    log = tmp_path / "hd51.log"
    log.write_text("NOTE: Running task 1 of 9\n"
                   "ERROR: linux-tuxbox-4.10.12-r0 do_compile: oe_runmake failed\n"
                   "WARNING: something minor\n"
                   "  ERROR: indented, not a bitbake error line\n"
                   "ERROR: Task (linux-tuxbox.bb:do_compile) failed\n")
    assert log_excerpt(log) == (
        "ERROR: linux-tuxbox-4.10.12-r0 do_compile: oe_runmake failed\n"
        "ERROR: Task (linux-tuxbox.bb:do_compile) failed")


def test_the_log_excerpt_masks_secrets(tmp_path):
    from tuxbox_release.notify import log_excerpt
    log = tmp_path / "hd51.log"
    log.write_text("ERROR: env GH_TOKEN=abc failed\n"
                   "ERROR: Password: hunter2 rejected\n"
                   "ERROR: api_key=k1 secret:s2 passwd = p3\n")
    excerpt = log_excerpt(log)
    for secret in ("abc", "hunter2", "k1", "s2", "p3"):
        assert secret not in excerpt
    assert "GH_TOKEN=***" in excerpt and "Password: ***" in excerpt


@pytest.mark.parametrize("line, secret, kept", [
    ('ERROR: export PASSWORD="two words secret" failed', "two words",
     'PASSWORD=*** failed'),
    ("ERROR: secret: 'single quoted value' rejected", "quoted value",
     "secret: *** rejected"),
    ('ERROR: api_key = "unterminated quote and more', "unterminated",
     "api_key = ***"),
    ("ERROR: tool --token abc123 --verbose failed", "abc123",
     "--token *** --verbose failed"),
    ("ERROR: tool --password=hunter2 failed", "hunter2",
     "--password=*** failed"),
    ('ERROR: tool --api-key "k e y" failed', "k e y", "--api-key *** failed"),
    ("ERROR: fetch https://user:s3cr3t@git.example.org/repo failed",
     "s3cr3t", "https://***@git.example.org/repo failed"),
    ("ERROR: fetch https://ghp_tokenonly@github.example.org/x failed",
     "ghp_tokenonly", "https://***@github.example.org/x failed"),
    ('ERROR: export password="a\\"b c" failed', 'b c', "password=*** failed"),
    ("ERROR: secret='it\\'s mine' failed", "s mine", "secret=*** failed"),
    ("ERROR: configure --with-service-key=k3yv4lue failed", "k3yv4lue",
     "--with-service-key=*** failed"),
    ('ERROR: TUXBOX_SERVICE_KEY = "k3y v4lue" failed', "k3y v4lue",
     "TUXBOX_SERVICE_KEY = *** failed"),
    ("ERROR: image_service_key=k3yv4lue failed", "k3yv4lue",
     "image_service_key=*** failed"),
    ("ERROR: header X-Tuxbox-Service-Key: k3yv4lue failed", "k3yv4lue",
     "X-Tuxbox-Service-Key: *** failed"),
])
def test_the_log_excerpt_masks_every_form_of_credential(tmp_path, line,
                                                        secret, kept):
    from tuxbox_release.notify import log_excerpt
    log = tmp_path / "hd51.log"
    log.write_text(line + "\n")
    excerpt = log_excerpt(log)
    assert secret not in excerpt
    assert excerpt.endswith(kept), excerpt


def test_any_text_can_be_masked_like_the_excerpt():
    from tuxbox_release.notify import mask_credentials
    text = ("rsync: failed to connect to https://user:secret@feed.example.org/"
            "4.0/ (password=\"x \\\"y\" --token t0k3n)\nnext line")
    masked = mask_credentials(text)
    for secret in ("secret", "x \\\"y", "t0k3n"):
        assert secret not in masked, secret
    assert masked.endswith("\nnext line")
    assert "https://***@feed.example.org/4.0/" in masked


def test_the_log_excerpt_leaves_ordinary_words_alone(tmp_path):
    from tuxbox_release.notify import log_excerpt
    log = tmp_path / "hd51.log"
    text = ("ERROR: passed to tokenizer: secretary.c failed, see "
            "https://git.example.org/repo")
    log.write_text(text + "\n")
    assert log_excerpt(log) == text


def test_the_log_excerpt_is_short(tmp_path):
    from tuxbox_release.notify import log_excerpt
    log = tmp_path / "hd51.log"
    log.write_text("".join(f"ERROR: line {n} {'x' * 400}\n" for n in range(30)))
    lines = log_excerpt(log, limit=5).splitlines()
    assert [line.split()[2] for line in lines] == ["25", "26", "27", "28", "29"]
    assert all(len(line) == 300 for line in lines)


def test_the_log_excerpt_of_a_missing_or_clean_log_is_empty(tmp_path):
    from tuxbox_release.notify import log_excerpt
    assert log_excerpt(tmp_path / "missing.log") == ""
    clean = tmp_path / "clean.log"
    clean.write_text("NOTE: Tasks Summary: all succeeded\n")
    assert log_excerpt(clean) == ""


# --- a notice that was not delivered raises -----------------------------------

def _cfg(tmp_path) -> Config:
    return Config(work_root=tmp_path, tmp_root=tmp_path, archive_root=tmp_path,
                  image="tuxbox-build:ci", machines=(Machine("hd51", "m51"),),
                  repo="tuxbox-neutrino/build-environment", channel="release",
                  mail_to="ops@example.org", token="secret")


def _commands(monkeypatch, answers: dict) -> list:
    """subprocess.run in notify: the first word pair decides the answer."""
    seen = []

    def fake(cmd, **kw):
        seen.append(cmd)
        returncode, out, err = answers.get(" ".join(cmd[:3]), (0, "", ""))
        return subprocess.CompletedProcess(cmd, returncode, out, err)
    monkeypatch.setattr(notify.subprocess, "run", fake)
    return seen


def test_a_mail_that_msmtp_refuses_raises(tmp_path, monkeypatch):
    _commands(monkeypatch, {"msmtp ops@example.org": (
        78, "", "msmtp: account default not found")})
    with pytest.raises(RuntimeError, match=(
            "^msmtp endete mit 78: msmtp: account default not found$")):
        send_mail(_cfg(tmp_path), "subject", "body")


def test_a_mail_msmtp_takes_returns(tmp_path, monkeypatch):
    seen = _commands(monkeypatch, {})
    send_mail(_cfg(tmp_path), "subject", "body")
    assert seen == [["msmtp", "ops@example.org"]]


@pytest.mark.parametrize("existing, failing", [
    ("", "gh issue create"), ("17\n", "gh issue comment")])
def test_an_issue_that_gh_refuses_raises(tmp_path, monkeypatch, existing,
                                         failing):
    _commands(monkeypatch, {"gh issue list": (0, existing, ""),
                            failing: (1, "", "HTTP 403: Forbidden")})
    with pytest.raises(RuntimeError, match=(
            f"^{failing} endete mit 1: HTTP 403: Forbidden$")):
        open_issue(_cfg(tmp_path), "[feed] hd51 angehalten", "body",
                   "0123456789ab")


def test_an_issue_gh_takes_returns(tmp_path, monkeypatch):
    seen = _commands(monkeypatch, {"gh issue list": (0, "17\n", "")})
    open_issue(_cfg(tmp_path), "title", "body", "0123456789ab")
    assert [cmd[:3] for cmd in seen] == [["gh", "issue", "list"],
                                         ["gh", "issue", "comment"]]


def _script(tmp_path, monkeypatch, name: str, text: str) -> None:
    """Put a command name on the PATH that runs text in a shell."""
    script = tmp_path / "bin" / name
    script.parent.mkdir()
    script.write_text(f"#!/bin/sh\n{text}\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{script.parent}:{os.environ['PATH']}")


def test_msmtp_reads_the_mail(tmp_path, monkeypatch):
    mail = tmp_path / "mail"
    _script(tmp_path, monkeypatch, "msmtp", f'cat > "{mail}"')
    send_mail(_cfg(tmp_path), "subject", "body")
    assert mail.read_text() == ("To: ops@example.org\nSubject: subject\n\n"
                                "body\n")


@pytest.mark.parametrize("existing, second", [("", "create"),
                                              ("17", "comment")])
def test_every_call_to_github_has_the_token(tmp_path, monkeypatch, existing,
                                            second):
    calls = tmp_path / "calls"
    monkeypatch.delenv("GH_TOKEN", raising=False)
    _script(tmp_path, monkeypatch, "gh",
            f'echo "$2 $GH_TOKEN" >> "{calls}"\necho {existing}')
    open_issue(_cfg(tmp_path), "title", "body", "0123456789ab")
    assert calls.read_text() == f"list secret\n{second} secret\n"


def _hanging(tmp_path, monkeypatch, name: str, when: str = "",
             answer: str = "") -> Path:
    """Put a command name on the PATH that notes its calls and hangs in
    those whose arguments begin with when; the others print answer."""
    calls = tmp_path / "calls"
    _script(tmp_path, monkeypatch, name,
            f'echo "$1 $2" >> "{calls}"\n'
            f'case "$*" in "{when}"*) exec sleep 60 ;; esac\n'
            f'echo {answer}')
    monkeypatch.setattr(notify, "NOTICE_TIMEOUT", 0.5)
    return calls


def test_a_notice_leaves_a_stopped_run_time_to_end():
    # systemd kills it 90 seconds after the signal.
    assert notify.NOTICE_TIMEOUT <= 60


def test_a_mail_server_that_does_not_answer_is_given_up(tmp_path,
                                                        monkeypatch):
    _hanging(tmp_path, monkeypatch, "msmtp")
    with pytest.raises(RuntimeError) as failed:
        send_mail(_cfg(tmp_path), "subject", "body")
    assert str(failed.value) == ("msmtp endete mit 124: keine Antwort binnen "
                                 "0.5 s")


@pytest.mark.parametrize("existing, hanging", [
    ("", "issue create"), ("17", "issue comment")])
def test_an_issue_github_does_not_answer_is_given_up(tmp_path, monkeypatch,
                                                     existing, hanging):
    # The builds of the other machines and the release wait for it.
    _hanging(tmp_path, monkeypatch, "gh", hanging, existing)
    with pytest.raises(RuntimeError) as failed:
        open_issue(_cfg(tmp_path), "title", "body", "0123456789ab")
    # Nothing of the issue itself, which would come back in its report.
    assert str(failed.value) == (f"gh {hanging} endete mit 124: keine Antwort "
                                 f"binnen 0.5 s")


def test_a_search_github_does_not_answer_finds_nothing(tmp_path, monkeypatch):
    calls = _hanging(tmp_path, monkeypatch, "gh", "issue list")
    open_issue(_cfg(tmp_path), "title", "body", "0123456789ab")
    assert calls.read_text() == "issue list\nissue create\n"
