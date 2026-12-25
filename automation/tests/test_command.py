"""The operator's commands of tuxbox-release: run, status, approve, rollback."""
import gzip
import io
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from entryscript import SCRIPT, _load_cli
from fakeline import FakeLine
from feedhelpers import _control_of, make_feed, make_ipk, write_indexes
from tuxbox_release import retry, runner
from tuxbox_release.build import container_command, container_name, tmp_dir
from tuxbox_release.config import Machine, load_config
from tuxbox_release.feed import image_feed_url
from tuxbox_release.feedguard import Finding, GuardResult, fingerprint
from tuxbox_release.feedpublish import RecordUnreadable
from tuxbox_release.feedstore import FeedStore
from tuxbox_release.state import BuildState, acquire_lock, update_run

ID1, ID2 = "20261101T060000Z", "20261102T060000Z"
ROLLBACK_ID = "20261102T120000Z"
ID3, ID4, ID5 = "20261103T060000Z", "20261104T060000Z", "20261105T060000Z"
DAY = date(2026, 11, 1)
FP = "0123456789ab"
FEED_SETTINGS = {"TUXBOX_FEED_BASE_URL": "https://feed.example.org/ipk",
                 "TUXBOX_FEED_DEST": "feed-host:", "TUXBOX_FEED_LINE": "4.0",
                 "TUXBOX_PR_AUTHORITY": "a1"}


@pytest.fixture
def signals() -> list:
    return []


@pytest.fixture
def cli(monkeypatch, signals):
    """The command module; installing signal handlers is only recorded."""
    module = _load_cli()
    monkeypatch.setattr(module, "install_signal_handlers",
                        lambda: signals.append("installed"))
    return module


@pytest.fixture
def line(tmp_path, monkeypatch) -> FakeLine:
    fake = FakeLine(tmp_path / "server")
    fake.install(monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.new_build_id",
                        lambda: ROLLBACK_ID)
    return fake


def _env(tmp_path: Path, feed: bool = True, **values: str) -> Path:
    """An environment file; the secrets keep their placeholders by default."""
    settings = {"TUXBOX_WORK_ROOT": str(tmp_path / "work"),
                "TUXBOX_MACHINES": "hd51,hd60",
                "TUXBOX_REPO": "tuxbox-neutrino/build-environment",
                "TUXBOX_MAIL_TO": "CHANGEME@example.org",
                "GH_TOKEN": "CHANGEME",
                **(FEED_SETTINGS if feed else {}), **values}
    path = tmp_path / "release.env"
    path.write_text("".join(f"{key}={value}\n"
                            for key, value in settings.items()))
    path.chmod(0o600)
    return path


def _cfg(env: Path):
    return load_config(env, require_secrets=False)


def _store(env: Path, machine: str = "hd51") -> FeedStore:
    return FeedStore(_cfg(env).feed_state_dir / machine)


def _tree_of(env: Path, build_id: str, machine: str = "hd51") -> Path:
    """Where a run stages, and keeps, the feed of machine."""
    return _cfg(env).artifacts_dir / build_id / "feed" / machine


def _release(tmp_path: Path, env: Path, build_id: str, a: str,
             b: bool = True, c: bool = False):
    """One packages run of hd51 as the runner makes it: stage a feed with
    package a at version a (b and c at 1.0-r0 when given) where a run
    stages it, release it and record the outcome in the run's state."""
    packages = [{"name": "a", "version": a}]
    packages += [{"name": name, "version": "1.0-r0"}
                 for name, there in (("b", b), ("c", c)) if there]
    return _release_packages(env, build_id, packages)


def _release_packages(env: Path, build_id: str, packages: list[dict]):
    """Stage packages as the feed of hd51 where the run build_id stages
    it, release it and record the outcome in the run's state."""
    source = make_feed(_tree_of(env, build_id), {"all": packages})
    status, result = runner.release_feed(_cfg(env), "hd51", build_id, source,
                                         DAY)
    state = BuildState(_cfg(env).state_dir, build_id, mode="packages")
    state.machine_result("hd51", "ok")
    extra = ({"fingerprint": result.fingerprint,
              "findings": [asdict(f) for f in result.findings]}
             if status == "held" else {})
    generation = (build_id if status == "released"
                  else _store(env).released_generation())
    state.update_machine("hd51", feed=status, generation=generation,
                         changes=len(result.changes), **extra)
    return status, result


def _run(tmp_path: Path, env: Path, build_id: str, a: str = "1.0-r0",
         b: bool = True, c: bool = False):
    return _release(tmp_path, env, build_id, a, b, c)


def _rollback(cli, env: Path, generation: str = ID1,
              machine: str = "hd51") -> int:
    return cli.main(["feed-rollback", "--env", str(env), "--machine", machine,
                     "--generation", generation])


def _approve(cli, env: Path, run: str, fp: str, machine: str = "hd51") -> int:
    return cli.main(["approve", "--env", str(env), "--machine", machine,
                     "--run", run, "--fingerprint", fp])


def _files(root: Path) -> dict[str, bytes]:
    """Every regular file below root by relative path, with its content."""
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


def _two_generations(tmp_path: Path, env: Path) -> None:
    assert _release(tmp_path, env, ID1, "1.0-r0")[0] == "released"
    assert _release(tmp_path, env, ID2, "1.1-r0")[0] == "released"


# --- the command line itself ---------------------------------------------------

def test_the_script_is_executable_and_lists_its_commands():
    assert os.access(SCRIPT, os.X_OK)
    result = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                            capture_output=True, text=True, check=True)
    for command in ("run", "status", "deadman", "publish", "approve",
                    "renumber", "feed-rollback"):
        assert command in result.stdout


@pytest.mark.parametrize("env_first", [False, True])
def test_run_packages_only_reaches_the_runner(tmp_path, cli, signals,
                                              monkeypatch, env_first):
    env = _env(tmp_path, GH_TOKEN="test-token", TUXBOX_MAIL_TO="ops@example.org")
    calls = []
    monkeypatch.setattr(cli, "run",
                        lambda cfg, today, **kw: calls.append(kw) or 0)
    argv = (["--env", str(env), "run", "--packages-only"] if env_first
            else ["run", "--packages-only", "--env", str(env)])
    assert cli.main(argv) == 0
    assert calls == [{"dry_run": False, "keep_draft": False,
                      "packages_only": True}]
    assert signals == ["installed"]


def test_a_plain_run_is_not_packages_only(tmp_path, cli, monkeypatch):
    env = _env(tmp_path, GH_TOKEN="test-token", TUXBOX_MAIL_TO="ops@example.org")
    calls = []
    monkeypatch.setattr(cli, "run",
                        lambda cfg, today, **kw: calls.append(kw) or 0)
    assert cli.main(["run", "--env", str(env), "--dry-run"]) == 0
    assert calls == [{"dry_run": True, "keep_draft": False,
                      "packages_only": False}]


ENV_FILE = "/srv/release.env"
DEFAULT_ENV = "/etc/tuxbox-release.env"


def _call_forms():
    """The forms service units and operators use, with --env placed anywhere."""
    forms = [
        (["run"], "run", False, False),
        (["run", "--dry-run"], "run", True, False),
        (["run", "--keep-draft"], "run", False, True),
        (["--dry-run", "run"], "run", True, False),
        (["--keep-draft", "run"], "run", False, True),
        (["status"], "status", False, False),
        (["deadman"], "deadman", False, False),
    ]
    for argv, command, dry_run, keep_draft in forms:
        yield argv, DEFAULT_ENV, command, dry_run, keep_draft
        yield ["--env", ENV_FILE, *argv], ENV_FILE, command, dry_run, keep_draft
        yield [*argv, "--env", ENV_FILE], ENV_FILE, command, dry_run, keep_draft


@pytest.mark.parametrize("argv, env, command, dry_run, keep_draft",
                         list(_call_forms()),
                         ids=lambda value: " ".join(value)
                         if isinstance(value, list) else None)
def test_the_existing_call_forms_reach_their_command(
        cli, monkeypatch, argv, env, command, dry_run, keep_draft):
    reached = []
    monkeypatch.setattr(cli, "load_config",
                        lambda path, require_secrets: reached.append(
                            ("config", str(path), require_secrets))
                        or "cfg")
    monkeypatch.setattr(cli, "run", lambda cfg, today, **kw: reached.append(
        ("run", cfg, kw)) or 0)
    monkeypatch.setattr(cli, "_status",
                        lambda cfg: reached.append(("status", cfg)) or 0)
    monkeypatch.setattr(cli, "_deadman",
                        lambda cfg: reached.append(("deadman", cfg)) or 0)

    assert cli.main(argv) == 0

    secrets = command == "run" and not dry_run
    expected = {"run": ("run", "cfg", {"dry_run": dry_run,
                                       "keep_draft": keep_draft,
                                       "packages_only": False}),
                "status": ("status", "cfg"),
                "deadman": ("deadman", "cfg")}[command]
    assert reached == [("config", env, secrets), expected]


@pytest.mark.parametrize("option", ["--dry-run", "--keep-draft"])
@pytest.mark.parametrize("argv", [
    ["publish", "--run", ID1],
    ["approve", "--machine", "hd51", "--run", ID1, "--fingerprint", "a" * 12],
    ["renumber", "--machine", "hd51", "--run", ID1],
    ["feed-rollback", "--machine", "hd51", "--generation", ID1],
    ["status"], ["deadman"]], ids=lambda argv: argv[0])
def test_only_a_run_takes_the_options_that_hold_it_back(cli, monkeypatch,
                                                        capsys, argv, option):
    # Taken and ignored, they would let the command change what they promise
    # to spare.
    def reached(*args, **kw):
        raise AssertionError("the command was carried out")
    monkeypatch.setattr(cli, "load_config", reached)
    with pytest.raises(SystemExit) as stopped:
        cli.main([option, *argv])
    assert stopped.value.code == 2
    assert f"{option} belongs to run, not to {argv[0]}" in (
        capsys.readouterr().err)


def _msmtp(monkeypatch, away: int) -> list[str]:
    """The first away calls of msmtp fail; the mails it was given."""
    seen: list[str] = []

    def call(command, **options):
        assert command == ["msmtp", "ops@example.org"], command
        seen.append(options["input"])
        failed = len(seen) <= away
        return subprocess.CompletedProcess(command, 75 if failed else 0, "",
                                           "cannot connect" if failed else "")
    monkeypatch.setattr("tuxbox_release.notify._call", call)
    return seen


def _late_month(cli, monkeypatch) -> None:
    monkeypatch.setattr(cli, "deadman_message",
                        lambda state, today: "Kein Monatsbuild im Oktober")


def test_deadman_sends_its_mail_again_until_the_server_takes_it(
        tmp_path, cli, monkeypatch, capsys):
    # A check the host slept through runs when it boots, before its network
    # is up; the next one may be a day away and meets the same.
    _late_month(cli, monkeypatch)
    seen = _msmtp(monkeypatch, away=2)
    assert cli.main(["deadman", "--env", str(_secrets(tmp_path))]) == 1
    assert len(seen) == 3
    assert "Monatsbuild fehlt\n\nKein Monatsbuild im Oktober\n" in seen[-1]
    assert "liess sich nicht senden" not in capsys.readouterr().err


def test_deadman_names_a_mail_it_could_not_send(tmp_path, cli, monkeypatch,
                                                capsys):
    _late_month(cli, monkeypatch)
    seen = _msmtp(monkeypatch, away=10 ** 6)
    assert cli.main(["deadman", "--env", str(_secrets(tmp_path))]) == 1
    assert len(seen) == len(retry.PAUSES) + 1
    captured = capsys.readouterr()
    assert captured.out == "Kein Monatsbuild im Oktober\n"
    assert captured.err.endswith(
        "liess sich nicht senden: msmtp endete mit 75: cannot connect\n")


def test_deadman_shows_its_alarm_before_it_sends_it(tmp_path, cli,
                                                    monkeypatch):
    # Sending may take its time; a host that goes down meanwhile has the
    # alarm in its journal. Python buffers what goes to a pipe.
    _late_month(cli, monkeypatch)
    pipe = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(pipe))
    shown = []
    monkeypatch.setattr(cli, "deliver_mail",
                        lambda *mail: shown.append(pipe.getvalue()))
    assert cli.main(["deadman", "--env", str(_secrets(tmp_path))]) == 1
    assert shown == [b"Kein Monatsbuild im Oktober\n"]


# --- publish -------------------------------------------------------------------

def _publish(cli, env: Path, run: str = ID1) -> int:
    return cli.main(["publish", "--env", str(env), "--run", run])


def _secrets(tmp_path: Path) -> Path:
    return _env(tmp_path, GH_TOKEN="test-token",
                TUXBOX_MAIL_TO="ops@example.org")


def test_publish_help_names_its_options():
    result = subprocess.run([sys.executable, str(SCRIPT), "publish", "--help"],
                            capture_output=True, text=True, check=True)
    for option in ("--run", "--env"):
        assert option in result.stdout


def test_publish_finishes_the_run_under_the_lock(tmp_path, cli, signals,
                                                 monkeypatch, capsys):
    env = _secrets(tmp_path)
    calls = []

    def finish(cfg, run):
        assert cfg.token == "test-token"
        with pytest.raises(RuntimeError, match="läuft bereits"):
            with acquire_lock(cfg.state_dir):
                pass
        calls.append(run)
        return "Release fertig"
    monkeypatch.setattr(cli, "finish_release", finish)
    assert _publish(cli, env) == 0
    assert calls == [ID1] and signals == ["installed"]
    assert capsys.readouterr().out == "Release fertig\n"
    assert not (_cfg(env).state_dir / "run.lock").exists()


@pytest.mark.parametrize("error", [
    RuntimeError("gh release upload failed: https://bot:geheim@example.org/x"),
    OSError(5, "Input/output error: https://bot:geheim@example.org/x"),
    ValueError("https://bot:geheim@example.org/x")],
    ids=lambda error: type(error).__name__)
def test_publish_says_why_the_release_stays_open(tmp_path, cli, monkeypatch,
                                                 capsys, error):
    env = _secrets(tmp_path)

    def finish(cfg, run):
        raise error
    monkeypatch.setattr(cli, "finish_release", finish)
    assert _publish(cli, env) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "https://***@example.org/x" in captured.err
    assert "geheim" not in captured.err


@pytest.mark.parametrize("run", ["2026-11-01", ID1 + "x", f"../{ID1}", ""])
def test_publish_refuses_what_is_no_build_id(tmp_path, cli, capsys,
                                             monkeypatch, run):
    env = _secrets(tmp_path)
    monkeypatch.setattr(cli, "finish_release", None)
    assert _publish(cli, env, run) == 2
    assert "keine Build-Kennung" in capsys.readouterr().err
    assert not _cfg(env).state_dir.exists()


def test_publish_waits_for_a_running_build(tmp_path, cli, capsys,
                                           monkeypatch):
    env = _secrets(tmp_path)
    monkeypatch.setattr(cli, "finish_release", None)
    with acquire_lock(_cfg(env).state_dir):
        assert _publish(cli, env) == 1
    assert "läuft bereits" in capsys.readouterr().err


def test_publish_needs_the_feed_settings(tmp_path, cli, capsys, monkeypatch):
    # The notes name the feed, and the hold of a rollback lies in its store.
    env = _env(tmp_path, feed=False, GH_TOKEN="test-token",
               TUXBOX_MAIL_TO="ops@example.org")
    monkeypatch.setattr(cli, "finish_release", None)
    assert _publish(cli, env) == 1
    assert "TUXBOX_FEED_BASE_URL" in capsys.readouterr().err


def test_publish_needs_the_token(tmp_path, cli):
    with pytest.raises(ValueError, match="GH_TOKEN"):
        _publish(cli, _env(tmp_path))


def _prepared(env: Path, status: str, **extra) -> None:
    """The image run ID1 prepared a release; a packages run came after it."""
    state = BuildState(_cfg(env).state_dir, ID1)
    state.set("release", {"tag": "v4.0.35.501-2026.11"})
    state.finish("publish", status, **extra)
    BuildState(_cfg(env).state_dir, ID2, mode="packages").finish("finish",
                                                                 "ok")


@pytest.mark.parametrize("status, extra, what", [
    ("failed", {}, "ist nicht fertig"),
    ("ok", {"archive_error": "No space left"}, "ist nicht archiviert")],
    ids=["release", "archive"])
def test_status_names_what_the_newest_image_run_left_open(
        tmp_path, cli, capsys, status, extra, what):
    env = _env(tmp_path)
    _prepared(env, status, **extra)
    assert cli.main(["status", "--env", str(env)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == f"Lauf {ID2}"
    assert lines[-2].startswith("Release v4.0.35.501-2026.11 ")
    assert what in lines[-2]
    assert lines[-1] == f"  tuxbox-release publish --run {ID1}"


def test_status_asks_for_a_new_run_after_a_rollback(tmp_path, cli, capsys):
    # The command would refuse the release from now on.
    env = _env(tmp_path)
    _prepared(env, "failed")
    update_run(_cfg(env).state_dir, ID1, "hd51",
               rolled_back="20261001T060000Z")
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert "publish --run" not in out
    said = out.splitlines()[-1]
    assert said.startswith(f"Release v4.0.35.501-2026.11 des Laufs {ID1} ")
    assert said.endswith("neuen Monatsbuild")


def test_status_says_nothing_of_a_release_that_is_out(tmp_path, cli, capsys):
    env = _env(tmp_path)
    _prepared(env, "ok")
    assert cli.main(["status", "--env", str(env)]) == 0
    assert "publish --run" not in capsys.readouterr().out


# --- approve -------------------------------------------------------------------

def test_approve_help_names_its_options():
    result = subprocess.run([sys.executable, str(SCRIPT), "approve", "--help"],
                            capture_output=True, text=True, check=True)
    for option in ("--machine", "--run", "--fingerprint", "--env"):
        assert option in result.stdout


@pytest.mark.parametrize("machine, run, fp", [
    ("hd52", ID2, FP),                  # not configured
    ("hd51", "2026-11-02", FP),         # not a build id
    ("hd51", ID2 + "x", FP),
    ("hd51", f"../{ID2}", FP),
    ("hd51", "", FP),
    ("hd51", ID2, FP[:11]),             # too short
    ("hd51", ID2, FP + "c"),            # too long
    ("hd51", ID2, FP[:11] + "g"),       # not hex
    ("hd51", ID2, ""),
])
def test_approve_refuses_bad_input_and_writes_nothing(tmp_path, cli, capsys,
                                                      signals, machine, run,
                                                      fp):
    env = _env(tmp_path)
    assert _approve(cli, env, run, fp, machine) == 2
    assert not (tmp_path / "work").exists()
    captured = capsys.readouterr()
    assert captured.err and not captured.out
    assert signals == []


def test_approve_refuses_an_incomplete_feed_configuration(tmp_path, cli,
                                                          capsys):
    env = _env(tmp_path, feed=False)
    assert _approve(cli, env, ID2, FP) == 1
    assert not (tmp_path / "work").exists()
    assert "TUXBOX_FEED_BASE_URL" in capsys.readouterr().err


def _held(tmp_path: Path, env: Path, build_id: str = ID2, **spec):
    """ID1 released, then build_id held; returns its guard result."""
    assert _run(tmp_path, env, ID1)[0] == "released"
    status, result = _run(tmp_path, env, build_id, **spec)
    assert status == "held"
    return result


def test_approve_publishes_exactly_the_held_build(tmp_path, cli, line,
                                                  signals, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    assert [(f.kind, f.package) for f in held.findings] == [("vanished", "b")]
    tree = _tree_of(env, ID2)
    kept = _files(tree)
    capsys.readouterr()

    assert _approve(cli, env, ID2, held.fingerprint.upper()) == 0

    assert capsys.readouterr().out == (
        f"Feed von hd51 freigegeben: der Stand des Laufs {ID2} ist "
        f"online.\n")
    assert signals == ["installed"]
    assert line.pointer == {"hd51": ID2}
    assert line.uploads[-1] == ("hd51", ID2, ID1)
    served = _files(line.root / "hd51" / ID2)
    assert {name: served.get(name) for name in kept} == kept
    store = _store(env)
    assert store.released_generation() == ID2
    assert store.load_highwater()["b"]["gone"] is True
    assert json.loads(served["line.json"])["rollback"] == ""
    assert not tree.exists() and not tree.parent.exists()
    entry = json.loads((_cfg(env).state_dir / f"{ID2}.json").read_text()
                       )["machines"]["hd51"]
    assert (entry["feed"], entry["generation"], entry["approved"]) == (
        "released", ID2, True)


@pytest.mark.parametrize("images", [False, True])
def test_an_approve_removes_the_run_directory_once_it_is_empty(
        tmp_path, cli, line, images):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    root = _cfg(env).artifacts_dir / ID2
    if images:
        (root / "images").mkdir()
    assert _approve(cli, env, ID2, held.fingerprint) == 0
    assert not (root / "feed").exists()
    assert root.is_dir() is images
    if images:
        assert [p.name for p in root.iterdir()] == ["images"]


def test_a_later_run_does_not_change_what_approve_publishes(tmp_path, cli,
                                                            line):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    # The next night builds a newer a and is held for the same findings.
    status, later = _run(tmp_path, env, ID3, a="1.1-r0", b=False)
    assert status == "held" and later.fingerprint == held.fingerprint
    index = (_tree_of(env, ID2) / "all" / "Packages").read_bytes()

    assert _approve(cli, env, ID2, held.fingerprint) == 0

    served = line.root / "hd51" / ID2 / "all"
    assert (served / "Packages").read_bytes() == index
    assert b"Version: 1.0-r0" in index and b"1.1-r0" not in index
    assert "a_1.1-r0_all.ipk" not in {p.name for p in served.iterdir()}
    assert _tree_of(env, ID3).is_dir()
    # Released with b gone, the next build without b is not held.
    assert _run(tmp_path, env, ID4, a="1.1-r0", b=False)[0] == "released"


def _refused(cli, env: Path, line: FakeLine, capsys, run: str, fp: str,
             says: str) -> None:
    """approve returns 1 with says on stderr; nothing goes online."""
    uploads, pointer = list(line.uploads), dict(line.pointer)
    generation = _store(env).released_generation()
    capsys.readouterr()
    assert _approve(cli, env, run, fp) == 1
    captured = capsys.readouterr()
    assert captured.err == f"{says}\n" and not captured.out
    assert line.uploads == uploads and line.pointer == pointer
    assert _store(env).released_generation() == generation


def test_approve_refuses_another_fingerprint(tmp_path, cli, line, capsys):
    # A mistyped fingerprint is not a change of the findings.
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    _refused(cli, env, line, capsys, ID2, FP,
             f"Feed hd51: der Fingerabdruck passt nicht zu Lauf {ID2} (dort "
             f"{held.fingerprint}); nichts freigegeben")
    assert _tree_of(env, ID2).is_dir()


def test_approve_of_a_run_without_a_recorded_fingerprint_compares_anew(
        tmp_path, cli, line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    path = _cfg(env).state_dir / f"{ID2}.json"
    data = json.loads(path.read_text())
    del data["machines"]["hd51"]["fingerprint"]
    path.write_text(json.dumps(data))
    _refused(cli, env, line, capsys, ID2, FP,
             f"Feed hd51: die Befunde haben sich seit dem Lauf {ID2} "
             f"geaendert (jetzt {held.fingerprint}); nichts freigegeben")


@pytest.mark.parametrize("removed", [False, True])
def test_approve_refuses_a_run_whose_tree_is_gone(tmp_path, cli, line,
                                                  capsys, removed):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    run = ID2 if removed else "20261031T060000Z"
    if removed:
        shutil.rmtree(_tree_of(env, ID2))
    _refused(cli, env, line, capsys, run, held.fingerprint,
             f"Feed hd51: der angehaltene Stand des Laufs {run} liegt nicht "
             f"mehr vor; den naechsten Lauf abwarten")


def test_approve_refuses_findings_that_cannot_be_approved(tmp_path, cli,
                                                          line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, a="0.9-r0")
    assert [f.kind for f in held.findings] == ["backwards"]
    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             f"Feed hd51: die Befunde des Laufs {ID2} sind nicht freigebbar")
    # The findings are those the run recorded: status keeps naming renumber.
    assert "spent" not in _entry(env, ID2)


CHANGED = ("Feed hd51: die Befunde haben sich seit dem Lauf {run} "
           "geaendert; nichts freigegeben, den naechsten Lauf abwarten")


def test_approve_refuses_findings_changed_by_a_later_release(tmp_path, cli,
                                                             line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    assert _run(tmp_path, env, ID3, c=True)[0] == "released"
    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             CHANGED.format(run=ID2))


def test_the_recorded_fingerprint_is_compared_before_the_guard_runs(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)

    def unread(*args, **kwargs):
        raise AssertionError("the guard ran before the fingerprint check")
    for name in ("_guard", "evaluate", "read_feed"):
        monkeypatch.setattr(f"tuxbox_release.runner.{name}", unread)
    _refused(cli, env, line, capsys, ID2, FP,
             f"Feed hd51: der Fingerabdruck passt nicht zu Lauf {ID2} (dort "
             f"{held.fingerprint}); nichts freigegeben")


def test_status_no_longer_names_approve_for_a_run_whose_findings_changed(
        tmp_path, cli, line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    # A release that records no run state changes the findings; ID2 stays
    # the newest run status shows.
    source = make_feed(_tree_of(env, ID3), {"all": [
        {"name": name, "version": "1.0-r0"} for name in ("a", "b", "c")]})
    assert runner.release_feed(_cfg(env), "hd51", ID3, source,
                               DAY)[0] == "released"
    capsys.readouterr()
    assert cli.main(["status", "--env", str(env)]) == 0
    assert (f"freigeben: tuxbox-release approve --machine hd51 --run {ID2} "
            in capsys.readouterr().out)

    assert _approve(cli, env, ID2, held.fingerprint) == 1
    assert capsys.readouterr().err == CHANGED.format(run=ID2) + "\n"
    assert _entry(env, ID2)["spent"] is True
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert (f"Fingerabdruck {held.fingerprint}\n"
            f"             Lauf verbraucht, naechsten Lauf abwarten\n") in out
    assert "tuxbox-release approve" not in out


def test_a_run_whose_findings_changed_can_no_longer_be_approved(
        tmp_path, cli, line, capsys):
    # Neither the recorded fingerprint nor the one the findings have now
    # releases the run; the next run reports the new findings with their
    # own fingerprint, and that run can be approved.
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    assert _run(tmp_path, env, ID3, c=True)[0] == "released"
    now = fingerprint([Finding("vanished", "b", "1.0-r0"),
                       Finding("vanished", "c", "1.0-r0")], ID3)
    assert now != held.fingerprint
    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             CHANGED.format(run=ID2))
    assert "jetzt" not in CHANGED and now not in CHANGED.format(run=ID2)
    _refused(cli, env, line, capsys, ID2, now,
             f"Feed hd51: der Lauf {ID2} ist verbraucht; den naechsten Lauf "
             f"abwarten")
    assert line.pointer == {"hd51": ID3}
    assert _tree_of(env, ID2).is_dir()

    status, later = _run(tmp_path, env, ID4, b=False)
    assert status == "held" and later.fingerprint == now
    assert _approve(cli, env, ID4, now) == 0
    assert line.pointer == {"hd51": ID4}


def test_approve_refuses_a_run_without_findings_any_more(tmp_path, cli,
                                                         line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    assert _run(tmp_path, env, ID3, b=False)[0] == "held"
    assert _approve(cli, env, ID3, held.fingerprint) == 0
    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             f"Feed hd51: der Stand des Laufs {ID2} hat keine Befunde mehr; "
             f"der naechste Lauf gibt ihn frei")
    assert _entry(env, ID2)["spent"] is True


def test_a_repeated_approve_after_a_completed_upload_says_what_to_do(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    checks = []

    def flaky(cfg, machine, build_id, source):
        checks.append(build_id)
        if len(checks) == 1:
            raise RuntimeError(f"Feed {machine}/line.json: Inhalt weicht ab")
        line.verify_generation_online(cfg, machine, build_id, source)
    monkeypatch.setattr("tuxbox_release.runner.verify_generation_online",
                        flaky)
    assert _approve(cli, env, ID2, held.fingerprint) == 1
    assert [upload[1] for upload in line.uploads] == [ID1, ID2]

    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             f"Feed hd51: die Generation {ID2} liegt nach einem "
             f"abgebrochenen Versuch schon auf dem Server; den naechsten "
             f"Lauf abwarten")
    assert line.pointer == {"hd51": ID1}
    assert "gone" not in _store(env).load_highwater()["b"]
    assert _tree_of(env, ID2).is_dir()


def test_status_says_a_run_whose_generation_is_spent_waits_for_the_next(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)

    def broken(cfg, machine, build_id, source):
        raise RuntimeError(f"Feed {machine}/line.json: Inhalt weicht ab")
    # The first approve uploads its generation, then fails.
    monkeypatch.setattr("tuxbox_release.runner.verify_generation_online",
                        broken)
    assert _approve(cli, env, ID2, held.fingerprint) == 1
    capsys.readouterr()
    assert cli.main(["status", "--env", str(env)]) == 0
    assert "freigeben: tuxbox-release approve" in capsys.readouterr().out

    assert _approve(cli, env, ID2, held.fingerprint) == 1
    assert "abgebrochenen Versuch" in capsys.readouterr().err
    assert _entry(env, ID2)["spent"] is True
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert (f"  hd51       ok, Feed held, Generation {ID1}, Fingerabdruck "
            f"{held.fingerprint}\n"
            f"             Lauf verbraucht, naechsten Lauf abwarten\n") in out
    assert "tuxbox-release approve" not in out


def test_an_approve_whose_state_file_breaks_still_succeeds(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    state_file = _cfg(env).state_dir / f"{ID2}.json"

    def upload(cfg, machine, build_id, source, previous):
        state_file.write_text("{not json")
        line.upload_generation(cfg, machine, build_id, source, previous)
    monkeypatch.setattr("tuxbox_release.runner.upload_generation", upload)
    capsys.readouterr()
    assert _approve(cli, env, ID2, held.fingerprint) == 0
    captured = capsys.readouterr()
    assert captured.out == (f"Feed von hd51 freigegeben: der Stand des Laufs "
                            f"{ID2} ist online.\n")
    assert captured.err.startswith(
        "Warnung: Feed von hd51 ist online, aber das Vermerken im "
        "Laufzustand ist fehlgeschlagen: ")
    assert captured.err.count("\n") == 1
    assert line.pointer == {"hd51": ID2}
    # The tree goes only once the run's state says it is online.
    assert _tree_of(env, ID2).is_dir()


def test_an_approve_whose_tree_cannot_be_removed_still_succeeds(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)

    def broken(path):
        raise OSError(13, "Permission denied")
    monkeypatch.setattr("tuxbox_release.runner._remove", broken)
    capsys.readouterr()
    assert _approve(cli, env, ID2, held.fingerprint) == 0
    captured = capsys.readouterr()
    assert captured.out == (f"Feed von hd51 freigegeben: der Stand des Laufs "
                            f"{ID2} ist online.\n")
    assert captured.err == (
        "Warnung: Feed von hd51 ist online, aber das Entfernen des "
        "angehaltenen Stands ist fehlgeschlagen: [Errno 13] Permission "
        "denied\n")
    assert line.pointer == {"hd51": ID2}
    entry = json.loads((_cfg(env).state_dir / f"{ID2}.json").read_text()
                       )["machines"]["hd51"]
    assert entry["feed"] == "released" and entry["approved"] is True
    # The record goes before the tree.
    assert _store(env).pending() is None


def test_an_approve_whose_pointer_check_fails_is_an_error(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)

    def broken(cfg, machine, build_id, source):
        raise RuntimeError(f"Feed {machine}: der Zeiger bedient nicht "
                           f"{build_id}")
    monkeypatch.setattr("tuxbox_release.runner.verify_pointer_online", broken)
    capsys.readouterr()
    assert _approve(cli, env, ID2, held.fingerprint) == 1
    captured = capsys.readouterr()
    assert captured.err == f"Feed hd51: der Zeiger bedient nicht {ID2}\n"
    assert not captured.out


# --- an approve that does not go live -----------------------------------------

APPROVED = "Feed von hd51 freigegeben: der Stand des Laufs {run} ist online.\n"


def _guard_writes(monkeypatch) -> list[str]:
    """What is written to a feed store's table, rollback hold or kernel
    baseline once the store recorded a generation, by method name."""
    writes: list[str] = []
    recorded: list[str] = []
    record = FeedStore.record

    def recording(self, build_id, *args, **kwargs):
        record(self, build_id, *args, **kwargs)
        recorded.append(build_id)
    monkeypatch.setattr(FeedStore, "record", recording)
    for name in ("save_highwater", "clear_rollback", "set_rollback",
                 "set_kernel_baseline"):
        def write(self, *args, _name=name, _write=getattr(FeedStore, name)):
            if recorded:
                writes.append(_name)
            return _write(self, *args)
        monkeypatch.setattr(FeedStore, name, write)
    return writes


def _guard_state(env: Path) -> tuple:
    store = _store(env)
    return store.load_highwater(), store.rollback(), store.kernel_baseline()


def _held_without_b(tmp_path: Path, cli, env: Path, rolled_back: bool
                    ) -> tuple[str, GuardResult]:
    """A run held for the vanished b, after a rollback also for the hold;
    returns the run and its guard result."""
    if not rolled_back:
        return ID2, _held(tmp_path, env, b=False)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    status, held = _release(tmp_path, env, ID3, "1.2-r0", b=False)
    assert status == "held"
    assert sorted(f.kind for f in held.findings) == ["rolled-back", "vanished"]
    return ID3, held


def _approve_unswitched(tmp_path: Path, cli, env: Path, line: FakeLine,
                        capsys, monkeypatch, rolled_back: bool = False,
                        fail=None) -> tuple[str, GuardResult]:
    """Approve a run held for the vanished b while the pointer switch
    fails (or raises fail) and the line keeps serving the generation
    before. The store records the run's generation; its table, rollback
    hold and kernel baseline are not written after that record."""
    run, held = _held_without_b(tmp_path, cli, env, rolled_back)
    before, pointer = _guard_state(env), dict(line.pointer)
    capsys.readouterr()
    with monkeypatch.context() as patched:
        writes = _guard_writes(patched)
        if fail is None:
            line.fail_switch.add("hd51")
        else:
            patched.setattr("tuxbox_release.runner.switch_pointer", fail)
        assert _approve(cli, env, run, held.fingerprint) == 1
        line.fail_switch.clear()
    assert writes == []
    assert line.pointer == pointer
    assert _store(env).released_generation() == run  # used once
    assert _guard_state(env) == before
    assert _entry(env, run)["feed"] == "held"
    return run, held


def _held_again_for_b(tmp_path: Path, env: Path, line: FakeLine,
                      rolled_back: bool) -> None:
    """The next run, with another package set that lacks b as well, is
    held for b (and the hold), not published."""
    pointer = dict(line.pointer)
    status, later = _release(tmp_path, env, ID4, "1.3-r0", b=False, c=True)
    assert status == "held"
    assert sorted((f.kind, f.package) for f in later.findings) == (
        [("rolled-back", "")] if rolled_back else []) + [("vanished", "b")]
    assert line.pointer == pointer


@pytest.mark.parametrize("rolled_back", [False, True])
def test_an_approve_whose_switch_fails_writes_no_guard_state(
        tmp_path, cli, line, capsys, monkeypatch, rolled_back):
    env = _env(tmp_path)
    _approve_unswitched(tmp_path, cli, env, line, capsys, monkeypatch,
                        rolled_back)
    assert capsys.readouterr().err == "Feed hd51: Umschalten fehlgeschlagen\n"
    _held_again_for_b(tmp_path, env, line, rolled_back)


def test_an_approve_interrupted_in_its_switch_writes_no_guard_state(
        tmp_path, cli, line, capsys, monkeypatch):
    def killed(cfg, machine, build_id):
        raise runner.RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    env = _env(tmp_path)
    _approve_unswitched(tmp_path, cli, env, line, capsys, monkeypatch,
                        fail=killed)
    assert capsys.readouterr().err == "SIGTERM erhalten, Lauf abgebrochen\n"
    _held_again_for_b(tmp_path, env, line, rolled_back=False)


@pytest.mark.parametrize("rolled_back", [False, True])
def test_a_second_approve_finishes_one_whose_switch_failed(
        tmp_path, cli, line, capsys, monkeypatch, rolled_back):
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch, rolled_back)
    record = _store(env).pending()
    uploads = list(line.uploads)
    capsys.readouterr()

    assert _approve(cli, env, run, held.fingerprint) == 0

    captured = capsys.readouterr()
    assert captured.out == APPROVED.format(run=run) and not captured.err
    assert line.uploads == uploads
    assert line.pointer == {"hd51": run}
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater() == record.table
    assert store.load_highwater()["b"]["gone"] is True
    assert store.rollback() == ""
    entry = _entry(env, run)
    assert (entry["feed"], entry["generation"], entry["approved"]) == (
        "released", run, True)
    assert not _tree_of(env, run).exists()
    # Released with b gone, the next build without b is not held.
    assert _release(tmp_path, env, ID4, "1.3-r0", b=False)[0] == "released"


@pytest.mark.parametrize("took_effect", [False, True])
def test_a_second_approve_switches_by_the_rule_of_the_first(
        tmp_path, cli, line, capsys, monkeypatch, took_effect):
    # A reported failure counts as done only when the line serves the run.
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    before = _guard_state(env)
    (line.lost_switch_reply if took_effect else line.fail_switch).add("hd51")
    capsys.readouterr()

    assert _approve(cli, env, run, held.fingerprint) == (0 if took_effect
                                                          else 1)

    captured = capsys.readouterr()
    if took_effect:
        assert captured.out == APPROVED.format(run=run)
        assert line.pointer == {"hd51": run}
        assert _store(env).load_highwater()["b"]["gone"] is True
    else:
        assert captured.err == "Feed hd51: Umschalten fehlgeschlagen\n"
        assert line.pointer == {"hd51": ID1}
        assert _guard_state(env) == before
        assert _entry(env, run)["feed"] == "held"


@pytest.mark.parametrize("damage, says", [
    ("package", "Feed hd51/all/a_1.0-r0_all.ipk: fehlt auf dem Server (404)"),
    ("table", "Feed hd51/highwater.json: Inhalt weicht ab"),
    ("line", "Feed hd51/line.json: Inhalt weicht ab")])
def test_a_second_approve_checks_its_generation_before_it_switches(
        tmp_path, cli, line, capsys, monkeypatch, damage, says):
    # What the generation's own address serves must be what the approval
    # recorded; otherwise the pointer stays where it is.
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    before, record = _guard_state(env), _store(env).pending()
    generation = line.root / "hd51" / run
    if damage == "package":
        (generation / "all" / "a_1.0-r0_all.ipk").unlink()
    else:
        name = "highwater.json" if damage == "table" else "line.json"
        data = json.loads((generation / name).read_text())
        if damage == "table":
            del data["b"]["gone"]
        else:
            data["rollback"] = ID1
        (generation / name).write_text(json.dumps(data, indent=2,
                                                  sort_keys=True) + "\n")
    switched = []
    monkeypatch.setattr("tuxbox_release.runner.switch_pointer",
                        lambda *args: switched.append(args))
    capsys.readouterr()

    assert _approve(cli, env, run, held.fingerprint) == 1

    assert capsys.readouterr().err == f"{says}\n"
    assert switched == [] and line.pointer == {"hd51": ID1}
    assert _guard_state(env) == before
    assert _store(env).pending() == record
    assert _tree_of(env, run).is_dir()
    entry = _entry(env, run)
    assert entry["feed"] == "held" and "spent" not in entry


def test_a_second_approve_needs_the_tree_it_approved(tmp_path, cli, line,
                                                     capsys, monkeypatch):
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    shutil.rmtree(_tree_of(env, run))
    _refused(cli, env, line, capsys, run, held.fingerprint,
             f"Feed hd51: der angehaltene Stand des Laufs {run} liegt nicht "
             f"mehr vor; den naechsten Lauf abwarten")
    assert _store(env).pending().run == run


def test_a_second_approve_leaves_no_copy_behind(tmp_path, cli, line, capsys,
                                                monkeypatch):
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    feed_dir = _tree_of(env, run).parent
    line.fail_switch.add("hd51")
    assert _approve(cli, env, run, held.fingerprint) == 1
    assert [p.name for p in feed_dir.iterdir()] == ["hd51"]
    line.fail_switch.clear()
    assert _approve(cli, env, run, held.fingerprint) == 0
    assert not feed_dir.exists()


def test_a_second_approve_leaves_a_line_that_serves_a_newer_generation(
        tmp_path, cli, line, capsys, monkeypatch):
    # The store, put back from a copy, names the approved run's generation
    # while the line already serves a later one: switching back would take
    # the line below what boxes may have installed.
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    root = _store(env).root
    shutil.copytree(root, tmp_path / "copy", symlinks=True)
    assert _run(tmp_path, env, ID3, a="1.1-r0")[0] == "released"
    shutil.rmtree(root)
    shutil.copytree(tmp_path / "copy", root, symlinks=True)
    uploads = list(line.uploads)
    capsys.readouterr()

    assert _approve(cli, env, run, held.fingerprint) == 1

    assert capsys.readouterr().err == (
        f"Feed hd51: die Linie bedient schon die neuere Generation {ID3}; "
        f"nichts freigegeben, den naechsten Lauf abwarten\n")
    assert line.pointer == {"hd51": ID3} and line.uploads == uploads
    assert _tree_of(env, run).is_dir()
    assert _store(env).pending().run == run


def test_an_approve_of_a_run_older_than_the_recorded_generation_is_refused(
        tmp_path, cli, line, capsys, monkeypatch):
    # The approve recorded ID2, then a later run released ID3: ID2 is not
    # the store's generation any more, and nothing of it is resumed.
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    assert _run(tmp_path, env, ID3, a="1.1-r0")[0] == "released"
    assert _store(env).released_generation() == ID3
    _refused(cli, env, line, capsys, run, held.fingerprint,
             f"Feed hd51: die Befunde des Laufs {run} sind nicht freigebbar")
    assert line.pointer == {"hd51": ID3}
    assert _entry(env, run)["feed"] == "held"


@pytest.mark.parametrize("rolled_back", [False, True])
def test_an_approve_whose_switch_took_effect_despite_its_error_stands(
        tmp_path, cli, line, capsys, rolled_back):
    env = _env(tmp_path)
    if rolled_back:
        _two_generations(tmp_path, env)
        assert _rollback(cli, env) == 0
        _, held = _release(tmp_path, env, ID3, "1.2-r0", b=False)
        run = ID3
    else:
        held, run = _held(tmp_path, env, b=False), ID2
    line.lost_switch_reply.add("hd51")
    capsys.readouterr()
    assert _approve(cli, env, run, held.fingerprint) == 0
    assert capsys.readouterr().out == (f"Feed von hd51 freigegeben: der Stand "
                                       f"des Laufs {run} ist online.\n")
    assert line.pointer == {"hd51": run}
    store = _store(env)
    assert store.load_highwater()["b"]["gone"] is True
    assert store.rollback() == ""
    entry = _entry(env, run)
    assert (entry["feed"], entry["approved"]) == ("released", True)


def _switched_then_failed(cli, env: Path, line: FakeLine, monkeypatch,
                          fp: str) -> None:
    """An approve of ID2 whose pointer switched and whose check after the
    switch failed: the line serves ID2, the run's state still says held,
    and table and hold were not written after the record."""
    def broken(cfg, machine, build_id, source):
        raise RuntimeError(f"Feed {machine}: der Zeiger bedient nicht "
                           f"{build_id}")
    before = _guard_state(env)
    with monkeypatch.context() as patched:
        patched.setattr("tuxbox_release.runner.verify_pointer_online", broken)
        writes = _guard_writes(patched)
        assert _approve(cli, env, ID2, fp) == 1
    assert writes == []
    assert line.pointer == {"hd51": ID2}
    assert _entry(env, ID2)["feed"] == "held"
    assert _guard_state(env) == before
    assert "gone" not in _store(env).load_highwater()["b"]


def test_an_approve_that_is_live_already_is_finished_without_an_upload(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    _switched_then_failed(cli, env, line, monkeypatch, held.fingerprint)
    record = _store(env).pending()
    assert record.run == ID2
    uploads = list(line.uploads)
    switched = []
    monkeypatch.setattr("tuxbox_release.runner.switch_pointer",
                        lambda *args: switched.append(args))
    capsys.readouterr()

    assert _approve(cli, env, ID2, held.fingerprint) == 0

    captured = capsys.readouterr()
    assert captured.out == APPROVED.format(run=ID2)
    assert not captured.err
    assert line.uploads == uploads and switched == []
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater() == record.table
    assert store.load_highwater()["b"]["gone"] is True
    entry = _entry(env, ID2)
    assert (entry["feed"], entry["generation"], entry["approved"]) == (
        "released", ID2, True)
    assert not _tree_of(env, ID2).exists()
    assert not (_cfg(env).artifacts_dir / ID2).exists()


def test_an_approve_that_is_live_already_keeps_the_tree_until_recorded(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    _switched_then_failed(cli, env, line, monkeypatch, held.fingerprint)
    uploads = list(line.uploads)

    def broken(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("tuxbox_release.runner.update_run", broken)
    capsys.readouterr()

    assert _approve(cli, env, ID2, held.fingerprint) == 0

    assert capsys.readouterr().err == (
        "Warnung: Feed von hd51 ist online, aber das Vermerken im "
        "Laufzustand ist fehlgeschlagen: [Errno 28] No space left on "
        "device\n")
    assert line.uploads == uploads
    assert _tree_of(env, ID2).is_dir()
    assert _entry(env, ID2)["feed"] == "held"


def test_an_approve_that_is_live_already_needs_no_kept_tree(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    _switched_then_failed(cli, env, line, monkeypatch, held.fingerprint)
    shutil.rmtree(_tree_of(env, ID2))
    uploads = list(line.uploads)
    capsys.readouterr()

    assert _approve(cli, env, ID2, held.fingerprint) == 0

    assert line.uploads == uploads
    entry = _entry(env, ID2)
    assert (entry["feed"], entry["approved"]) == ("released", True)


def test_a_spent_run_is_refused_before_tree_and_line_are_read(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    update_run(_cfg(env).state_dir, ID2, "hd51", spent=True)
    shutil.rmtree(_tree_of(env, ID2))
    with monkeypatch.context() as patched:
        _no_line_reads(patched)
        _refused(cli, env, line, capsys, ID2, held.fingerprint,
                 f"Feed hd51: der Lauf {ID2} ist verbraucht; den naechsten "
                 f"Lauf abwarten")


SPENT_LINE = "             Lauf verbraucht, naechsten Lauf abwarten\n"


def test_a_run_without_findings_any_more_is_spent(tmp_path, cli, line,
                                                  capsys):
    env = _env(tmp_path, TUXBOX_FEED_CHANGE_LIMIT="2")
    assert _run(tmp_path, env, ID1)[0] == "released"
    newer = [{"name": name, "version": "1.1-r0"} for name in ("a", "b")]
    status, held = _release_packages(
        env, ID2, newer + [{"name": "c", "version": "1.0-r0"}])
    assert status == "held"
    assert [f.kind for f in held.findings] == ["too-many-changes"]
    # A release that records no run state takes a and b; ID2 stays the
    # newest run, and its tree now changes only c.
    source = make_feed(_tree_of(env, ID3), {"all": newer})
    assert runner.release_feed(_cfg(env), "hd51", ID3, source,
                               DAY)[0] == "released"

    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             f"Feed hd51: der Stand des Laufs {ID2} hat keine Befunde mehr; "
             f"der naechste Lauf gibt ihn frei")
    assert _entry(env, ID2)["spent"] is True
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert f"Fingerabdruck {held.fingerprint}\n{SPENT_LINE}" in out
    assert "tuxbox-release approve" not in out


def test_a_run_whose_findings_cannot_be_approved_any_more_is_spent(
        tmp_path, cli, line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    # A release that records no run state raises a above the held tree.
    source = make_feed(_tree_of(env, ID3), {"all": [
        {"name": "a", "version": "1.1-r0"}, {"name": "b", "version": "1.0-r0"}]})
    assert runner.release_feed(_cfg(env), "hd51", ID3, source,
                               DAY)[0] == "released"

    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             f"Feed hd51: die Befunde des Laufs {ID2} sind nicht freigebbar")
    assert _entry(env, ID2)["spent"] is True
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert f"Fingerabdruck {held.fingerprint}\n{SPENT_LINE}" in out
    assert "tuxbox-release renumber" not in out


def _no_line_reads(monkeypatch) -> None:
    def unread(*a):
        raise AssertionError("the line was read")
    for name in ("published_line", "published_highwater", "published_feed"):
        monkeypatch.setattr(f"tuxbox_release.runner.{name}", unread)


@pytest.mark.parametrize("recorded", ["failed", "released", "unchanged",
                                      None])
def test_approve_takes_only_a_run_that_held_the_machine(
        tmp_path, cli, line, capsys, monkeypatch, recorded):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    state_dir = _cfg(env).state_dir
    if recorded is None:
        (state_dir / f"{ID2}.json").unlink()
    else:
        BuildState(state_dir, ID2).update_machine("hd51", feed=recorded)
    _no_line_reads(monkeypatch)
    _refused(cli, env, line, capsys, ID2, held.fingerprint,
             f"Feed hd51: der Lauf {ID2} hat den Feed dieser Maschine nicht "
             f"angehalten")
    assert _tree_of(env, ID2).is_dir()


def test_approve_refuses_another_run_s_tree_named_by_mistake(
        tmp_path, cli, line, capsys, monkeypatch):
    # ID3 kept a tree with the same findings, but did not hold hd51.
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    make_feed(_tree_of(env, ID3), {"all": [{"name": "a",
                                            "version": "1.0-r0"}]})
    BuildState(_cfg(env).state_dir, ID3, mode="packages").update_machine(
        "hd51", feed="failed")
    with monkeypatch.context() as patched:
        _no_line_reads(patched)
        _refused(cli, env, line, capsys, ID3, held.fingerprint,
                 f"Feed hd51: der Lauf {ID3} hat den Feed dieser Maschine "
                 f"nicht angehalten")
    assert _approve(cli, env, ID2, held.fingerprint) == 0
    assert line.pointer == {"hd51": ID2}


def test_approve_waits_for_a_running_build(tmp_path, cli, line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    capsys.readouterr()
    with acquire_lock(_cfg(env).state_dir) as lock:
        assert _approve(cli, env, ID2, held.fingerprint) == 1
        assert lock.read_text() == f"{os.getpid()}\n"
    assert "Build" in capsys.readouterr().err
    assert line.pointer == {"hd51": ID1} and len(line.uploads) == 1
    assert _tree_of(env, ID2).is_dir()


def test_a_file_named_approved_does_not_release_a_held_feed(tmp_path, line):
    # A store of an earlier version may still hold one.
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    (_store(env).root / "approved").write_text(f"{held.fingerprint}\n")
    status, again = _run(tmp_path, env, ID3, b=False)
    assert status == "held" and again.fingerprint == held.fingerprint
    assert line.pointer == {"hd51": ID1}


# --- the open approval ---------------------------------------------------------

UNSETTLED = ("Feed hd51: die Freigabe des Laufs {run} ist nicht abgeschlossen "
             "und die Linie laesst sich nicht lesen")
TAKEN_OVER = ("Warnung: Freigabe des Laufs {run} nicht abgeschlossen, Linie "
              "nicht lesbar: Tabelle der Freigabe uebernommen\n")
DIFFERS = ("Feed hd51: die Tabelle der Generation {run} auf dem Server weicht "
           "von der freigegebenen ab")


def _generation_records(line: FakeLine, run: str) -> tuple[dict, dict]:
    """highwater.json and line.json at the address of generation run."""
    generation = line.root / "hd51" / run
    return (json.loads((generation / "highwater.json").read_text()),
            json.loads((generation / "line.json").read_text()))


def _feed(a: str, *names: str) -> list[dict]:
    """Package a at version a and the named packages at 1.0-r0."""
    return [{"name": "a", "version": a}] + [
        {"name": name, "version": "1.0-r0"} for name in names]


def _pointer_check_fails(cli, env: Path, run: str, fp: str,
                         monkeypatch) -> None:
    """An approve of run whose switch succeeds and whose pointer check
    after it fails."""
    def broken(cfg, machine, build_id, source):
        raise RuntimeError(f"Feed {machine}: der Zeiger bedient nicht "
                           f"{build_id}")
    with monkeypatch.context() as patched:
        patched.setattr("tuxbox_release.runner.verify_pointer_online", broken)
        assert _approve(cli, env, run, fp) == 1


@pytest.mark.parametrize("rolled_back", [False, True])
def test_an_approve_keeps_its_record_until_the_guard_state_is_written(
        tmp_path, cli, line, capsys, monkeypatch, rolled_back):
    env = _env(tmp_path)
    run, held = _held_without_b(tmp_path, cli, env, rolled_back)
    before = _guard_state(env)
    seen = {}

    def upload(cfg, machine, build_id, source, previous):
        seen["record"] = _store(env).pending()
        seen["uploaded"] = (
            json.loads((source / "highwater.json").read_text()),
            json.loads((source / "line.json").read_text()))
        line.upload_generation(cfg, machine, build_id, source, previous)

    def check(cfg, machine, build_id, source):
        line.verify_pointer_online(cfg, machine, build_id, source)
        seen["checked"] = _guard_state(env)
    monkeypatch.setattr("tuxbox_release.runner.upload_generation", upload)
    monkeypatch.setattr("tuxbox_release.runner.verify_pointer_online", check)
    capsys.readouterr()

    assert _approve(cli, env, run, held.fingerprint) == 0

    assert capsys.readouterr().out == APPROVED.format(run=run)
    record = seen["record"]
    assert (record.run, (record.table, record.line)) == (run,
                                                        seen["uploaded"])
    # Table and hold were as before while the pointer was checked.
    assert seen["checked"] == before
    store = _store(env)
    assert store.pending() is None
    assert not (store.root / "pending.json").exists()
    assert store.load_highwater() == record.table
    assert store.load_highwater()["b"]["gone"] is True
    assert store.rollback() == ""


@pytest.mark.parametrize("failure", ["upload", "exists"])
def test_an_approve_that_records_nothing_leaves_no_record(
        tmp_path, cli, line, capsys, monkeypatch, failure):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    before = _guard_state(env)
    seen = []
    probe = line.require_new_generation

    def require(cfg, machine, build_id, architectures):
        seen.append(_store(env).pending().run)
        probe(cfg, machine, build_id, architectures)
    monkeypatch.setattr("tuxbox_release.runner.require_new_generation",
                        require)
    if failure == "upload":
        line.fail_upload.add("hd51")
    else:
        left = line.root / "hd51" / ID2 / "all"
        left.mkdir(parents=True)
        (left / "Packages.gz").write_bytes(b"index")
    capsys.readouterr()

    assert _approve(cli, env, ID2, held.fingerprint) == 1

    assert seen == [ID2]  # recorded before the publication started
    store = _store(env)
    assert store.pending() is None
    assert not (store.root / "pending.json").exists()
    assert _guard_state(env) == before
    assert store.released_generation() == ID1
    assert line.pointer == {"hd51": ID1}


@pytest.mark.parametrize("rolled_back", [False, True])
def test_an_approve_whose_switch_fails_keeps_its_record(
        tmp_path, cli, line, capsys, monkeypatch, rolled_back):
    env = _env(tmp_path)
    run, _ = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                 monkeypatch, rolled_back)
    record = _store(env).pending()
    assert (record.run, (record.table, record.line)) == (
        run, _generation_records(line, run))
    assert "gone" not in _store(env).load_highwater()["b"]
    assert record.table["b"]["gone"] is True
    capsys.readouterr()

    assert cli.main(["status", "--env", str(env)]) == 0

    hold = f", zurueckgedreht auf {ID1}" if rolled_back else ""
    assert capsys.readouterr().out.endswith(
        f"Feed-Linie 4.0\n  hd51       Generation {run}{hold}, Freigabe des "
        f"Laufs {run} nicht abgeschlossen\n")


def test_status_names_an_open_approval_only_while_it_is_recorded(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    capsys.readouterr()
    assert cli.main(["status", "--env", str(env)]) == 0
    assert capsys.readouterr().out.endswith(
        f"  hd51       Generation {run}, Freigabe des Laufs {run} nicht "
        f"abgeschlossen\n")

    assert _approve(cli, env, run, held.fingerprint) == 0
    capsys.readouterr()
    assert cli.main(["status", "--env", str(env)]) == 0
    assert capsys.readouterr().out.endswith(
        f"Feed-Linie 4.0\n  hd51       Generation {run}\n")


@pytest.mark.parametrize("rolled_back", [False, True])
def test_a_run_settles_a_live_approval_before_it_is_judged(
        tmp_path, cli, line, capsys, monkeypatch, rolled_back):
    env = _env(tmp_path)
    # An approval marks b gone.
    assert _release_packages(env, ID1, _feed("1.0-r0", "b", "c"))[0] == (
        "released")
    status, first = _release_packages(env, ID2, _feed("1.0-r0", "c"))
    assert status == "held"
    assert _approve(cli, env, ID2, first.fingerprint) == 0
    if rolled_back:
        assert _rollback(cli, env, generation=ID2) == 0
    # The next approved generation brings b back and drops c; its pointer
    # check fails after the switch.
    status, held = _release_packages(env, ID3, _feed("1.1-r0", "b"))
    assert status == "held"
    assert sorted((f.kind, f.package) for f in held.findings) == (
        [("rolled-back", "")] if rolled_back else []) + [("vanished", "c")]
    before = _guard_state(env)
    assert before[0]["b"]["gone"] is True and "gone" not in before[0]["c"]
    _pointer_check_fails(cli, env, ID3, held.fingerprint, monkeypatch)
    assert line.pointer == {"hd51": ID3}
    record = _store(env).pending()
    assert record.run == ID3 and _guard_state(env) == before

    # A run that drops b again is judged against the settled approval.
    status, later = _release_packages(env, ID4, _feed("1.2-r0"))

    assert status == "held"
    assert [(f.kind, f.package) for f in later.findings] == [("vanished", "b")]
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater() == record.table
    assert store.rollback() == ""
    entry = _entry(env, ID3)
    assert (entry["feed"], entry["generation"], entry["approved"]) == (
        "released", ID3, True)
    assert not _tree_of(env, ID3).exists()
    assert line.pointer == {"hd51": ID3}


def test_a_live_approval_with_another_served_table_is_settled_by_a_rollback(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    held = _held(tmp_path, env, a="1.1-r0", b=False)
    _switched_then_failed(cli, env, line, monkeypatch, held.fingerprint)
    record = _store(env).pending()
    assert record.table["a"]["version"] == "1.1-r0"
    (line.root / "hd51" / ID2 / "highwater.json").write_text("{}\n")
    before, uploads = _guard_state(env), list(line.uploads)

    with pytest.raises(RuntimeError, match=f"^{DIFFERS.format(run=ID2)}$"):
        _release(tmp_path, env, ID3, "1.2-r0")
    capsys.readouterr()
    assert _approve(cli, env, ID2, held.fingerprint) == 1
    assert capsys.readouterr().err == f"{DIFFERS.format(run=ID2)}\n"
    assert _guard_state(env) == before
    assert _store(env).pending() == record
    assert line.uploads == uploads and line.pointer == {"hd51": ID2}

    # The rollback settles the approval without comparing the table.
    assert _rollback(cli, env) == 0

    assert line.pointer == {"hd51": ROLLBACK_ID}
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater()["a"]["version"] == "1.1-r0"
    assert _entry(env, ID2)["approved"] is True
    status, later = _release(tmp_path, env, ID4, "1.0-r0")
    assert status == "held"
    assert ("backwards", "a") in [(f.kind, f.package) for f in later.findings]


def test_a_live_approval_whose_table_cannot_be_fetched_waits(
        tmp_path, cli, line, capsys, monkeypatch):
    # A read of the served table that fails is no answer about the table:
    # the error is raised as it is and nothing changes.
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    _switched_then_failed(cli, env, line, monkeypatch, held.fingerprint)
    record, before = _store(env).pending(), _guard_state(env)
    error = "Feed hd51/highwater.json: Antwort unvollstaendig"

    def failing(cfg, machine, once=False):
        raise RuntimeError(error)
    with monkeypatch.context() as patched:
        patched.setattr("tuxbox_release.runner.published_highwater", failing)
        with pytest.raises(RuntimeError, match=f"^{error}$"):
            _release(tmp_path, env, ID3, "1.1-r0")
        capsys.readouterr()
        assert _approve(cli, env, ID2, held.fingerprint) == 1
        assert capsys.readouterr().err == f"{error}\n"
    assert _guard_state(env) == before
    assert _store(env).pending() == record
    assert _entry(env, ID2)["feed"] == "held"

    assert _approve(cli, env, ID2, held.fingerprint) == 0
    assert _store(env).pending() is None


@pytest.mark.parametrize("unreadable", ["missing", "garbage", "failing"])
def test_an_open_approval_on_a_line_that_cannot_be_read(
        tmp_path, cli, line, capsys, monkeypatch, unreadable):
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    record = _store(env).pending()
    before, uploads = _guard_state(env), list(line.uploads)
    served = line.root / "hd51" / ID1 / "line.json"
    if unreadable == "missing":
        served.unlink()
    elif unreadable == "garbage":
        served.write_text("{not json")
    else:
        def failing(cfg, machine, once=False):
            raise RuntimeError("Feed hd51/line.json: Antwort unvollstaendig")
        monkeypatch.setattr("tuxbox_release.runner.published_line", failing)
    says = UNSETTLED.format(run=run)

    with pytest.raises(RuntimeError, match=f"^{says}$"):
        _release(tmp_path, env, ID3, "1.1-r0")
    capsys.readouterr()
    assert _approve(cli, env, run, held.fingerprint) == 1
    assert capsys.readouterr().err == f"{says}\n"
    assert _guard_state(env) == before
    assert _store(env).pending() == record
    assert line.uploads == uploads and line.pointer == {"hd51": ID1}
    assert "spent" not in _entry(env, run)
    # An entry the store knows besides the record's stays: a table only
    # grows.
    extra = {"version": "1.0-r0", "sha256": "0" * 64,
             "filename": "z_1.0-r0_all.ipk", "architecture": "all"}
    _store(env).save_highwater({**before[0], "z": extra})
    during = []

    def upload(cfg, machine, build_id, source, previous):
        during.append(_store(env).pending())
        line.upload_generation(cfg, machine, build_id, source, previous)
    monkeypatch.setattr("tuxbox_release.runner.upload_generation", upload)

    assert _rollback(cli, env) == 0

    assert capsys.readouterr().err.startswith(TAKEN_OVER.format(run=run))
    assert during == [None]  # removed before the rollback went on
    assert line.pointer == {"hd51": ROLLBACK_ID}
    store = _store(env)
    assert store.pending() is None
    table = store.load_highwater()
    assert table == {**record.table, "z": extra}
    assert table["b"]["gone"] is True
    assert store.rollback() == ID1


def test_an_obsolete_open_approval_is_removed_by_the_next_operation(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    # A later run records its generation and fails in its switch as well.
    line.fail_switch.add("hd51")
    with pytest.raises(RuntimeError, match="Umschalten fehlgeschlagen"):
        _release(tmp_path, env, ID3, "1.1-r0")
    line.fail_switch.clear()
    assert _store(env).released_generation() == ID3
    assert _store(env).pending().run == run

    _refused(cli, env, line, capsys, run, held.fingerprint,
             f"Feed hd51: die Befunde des Laufs {run} sind nicht freigebbar")

    assert _store(env).pending() is None
    assert line.pointer == {"hd51": ID1}


def test_an_approve_whose_generation_is_recorded_without_a_record_is_refused(
        tmp_path, cli, line, capsys, monkeypatch):
    # A store that names the run's generation but holds no open approval
    # for it: what the line would serve cannot be checked against a record.
    env = _env(tmp_path)
    run, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                    monkeypatch)
    (_store(env).root / "pending.json").unlink()
    _refused(cli, env, line, capsys, run, held.fingerprint,
             f"Feed hd51: zur Generation {run} gibt es keine offene "
             f"Freigabe; den naechsten Lauf abwarten")
    assert _tree_of(env, run).is_dir()
    assert "spent" not in _entry(env, run)


def test_an_approve_of_a_newer_run_replaces_an_open_approval(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    run, _ = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                 monkeypatch)
    # The approval of run is not live: the next run is held again.
    status, later = _release(tmp_path, env, ID3, "1.1-r0", b=False)
    assert status == "held"
    assert _store(env).pending().run == run
    seen = []

    def upload(cfg, machine, build_id, source, previous):
        seen.append(_store(env).pending().run)
        line.upload_generation(cfg, machine, build_id, source, previous)
    monkeypatch.setattr("tuxbox_release.runner.upload_generation", upload)

    assert _approve(cli, env, ID3, later.fingerprint) == 0

    assert seen == [ID3]
    assert line.pointer == {"hd51": ID3}
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater()["b"]["gone"] is True
    assert _entry(env, run)["feed"] == "held"


@pytest.mark.parametrize("operation", ["release", "rollback"])
def test_a_release_or_a_rollback_removes_an_approval_that_is_not_live(
        tmp_path, cli, line, capsys, monkeypatch, operation):
    env = _env(tmp_path)
    run, _ = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                 monkeypatch)
    if operation == "release":
        assert _release(tmp_path, env, ID3, "1.1-r0")[0] == "released"
        assert line.pointer == {"hd51": ID3}
    else:
        assert _rollback(cli, env) == 0
        assert line.pointer == {"hd51": ROLLBACK_ID}
    store = _store(env)
    assert store.pending() is None
    assert "gone" not in store.load_highwater()["b"]
    assert _entry(env, run)["feed"] == "held"


@pytest.mark.parametrize("operation", ["run", "approve", "rollback"])
def test_an_open_approval_that_cannot_be_read_stops_every_operation(
        tmp_path, cli, line, capsys, operation):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    path = _store(env).root / "pending.json"
    path.write_text(json.dumps({"run": ID2}))
    uploads, pointer = list(line.uploads), dict(line.pointer)
    before = _guard_state(env)
    says = f"Feed-Zustand {path} ist unlesbar"
    capsys.readouterr()

    if operation == "run":
        with pytest.raises(RuntimeError, match=f"^{re.escape(says)}$"):
            _release(tmp_path, env, ID3, "1.1-r0")
    else:
        assert (_approve(cli, env, ID2, held.fingerprint)
                if operation == "approve" else _rollback(cli, env)) == 1
        assert capsys.readouterr().err == f"{says}\n"

    assert line.uploads == uploads and line.pointer == pointer
    assert _guard_state(env) == before
    assert path.read_text() == json.dumps({"run": ID2})
    assert cli.main(["status", "--env", str(env)]) == 0
    assert f"  hd51       {says}\n" in capsys.readouterr().out


# --- settling an open approval -------------------------------------------------

INDEX_DIFFERS = "Feed hd51/all/Packages.gz: Inhalt weicht ab"


def _live_approval(tmp_path: Path, cli, env: Path, line: FakeLine,
                   monkeypatch):
    """ID2 held for the vanished b and approved; the pointer serves ID2,
    the check after the switch failed. Returns the guard result of ID2
    and the open approval's record."""
    held = _held(tmp_path, env, b=False)
    _switched_then_failed(cli, env, line, monkeypatch, held.fingerprint)
    record = _store(env).pending()
    assert record.run == ID2
    return held, record


def _damage_served_index(line: FakeLine) -> dict[str, bytes]:
    """Let the index the line serves for hd51's architecture all differ
    from the kept tree's, readable as before; returns the originals."""
    served = line.root / "hd51" / ID2 / "all"
    original = {name: (served / name).read_bytes()
                for name in ("Packages", "Packages.gz")}
    text = original["Packages"].replace(b"Test package a",
                                        b"Test package A")
    (served / "Packages").write_bytes(text)
    (served / "Packages.gz").write_bytes(gzip.compress(text, mtime=0))
    return original


@pytest.mark.parametrize("operation", ["run", "approve"])
def test_a_live_approval_is_settled_only_after_its_indexes_are_checked(
        tmp_path, cli, line, capsys, monkeypatch, operation):
    env = _env(tmp_path)
    held, record = _live_approval(tmp_path, cli, env, line, monkeypatch)
    tree = _tree_of(env, ID2)
    original = _damage_served_index(line)
    before, uploads = _guard_state(env), list(line.uploads)
    capsys.readouterr()

    if operation == "run":
        with pytest.raises(RuntimeError, match=f"^{INDEX_DIFFERS}$"):
            _release(tmp_path, env, ID3, "1.1-r0", b=False)
    else:
        assert _approve(cli, env, ID2, held.fingerprint) == 1
        assert capsys.readouterr().err == f"{INDEX_DIFFERS}\n"

    assert _store(env).pending() == record
    assert _guard_state(env) == before
    entry = _entry(env, ID2)
    assert entry["feed"] == "held" and "approved" not in entry
    assert [p.name for p in tree.parent.iterdir()] == ["hd51"]  # no copy
    assert line.uploads == uploads and line.pointer == {"hd51": ID2}

    # With the index intact the same operation settles the approval; the
    # pointer is checked against the kept tree with the record's table and
    # line record.
    for name, data in original.items():
        (line.root / "hd51" / ID2 / "all" / name).write_bytes(data)
    checked = []

    def check(cfg, machine, build_id, source):
        if build_id == ID2:
            records = {name: json.loads((source / name).read_text())
                       for name in ("highwater.json", "line.json")}
            files = {name: data for name, data in _files(source).items()
                     if name not in records}
            checked.append((source != tree, files == _files(tree), records))
        line.verify_pointer_online(cfg, machine, build_id, source)
    monkeypatch.setattr("tuxbox_release.runner.verify_pointer_online", check)
    capsys.readouterr()

    if operation == "run":
        assert _release(tmp_path, env, ID4, "1.1-r0", b=False)[0] == (
            "released")
    else:
        assert _approve(cli, env, ID2, held.fingerprint) == 0
        assert capsys.readouterr().out == APPROVED.format(run=ID2)

    assert checked == [(True, True, {"highwater.json": record.table,
                                     "line.json": record.line})]
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater()["b"]["gone"] is True
    if operation == "approve":
        assert store.load_highwater() == record.table
    entry = _entry(env, ID2)
    assert (entry["feed"], entry["approved"]) == ("released", True)
    assert not tree.parent.exists()


@pytest.mark.parametrize("operation", ["run", "approve"])
def test_a_live_approval_without_its_kept_tree_is_settled_on_its_table(
        tmp_path, cli, line, capsys, monkeypatch, operation):
    env = _env(tmp_path)
    held, record = _live_approval(tmp_path, cli, env, line, monkeypatch)
    _damage_served_index(line)
    shutil.rmtree(_tree_of(env, ID2))
    checked = []

    def check(cfg, machine, build_id, source):
        checked.append(build_id)
        line.verify_pointer_online(cfg, machine, build_id, source)
    monkeypatch.setattr("tuxbox_release.runner.verify_pointer_online", check)

    if operation == "run":
        assert _release(tmp_path, env, ID3, "1.1-r0", b=False)[0] == (
            "released")
    else:
        assert _approve(cli, env, ID2, held.fingerprint) == 0

    assert ID2 not in checked
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater()["b"]["gone"] is True
    if operation == "approve":
        assert store.load_highwater() == record.table
    entry = _entry(env, ID2)
    assert (entry["feed"], entry["approved"]) == ("released", True)


def test_a_rollback_settles_a_live_approval_without_checking_its_indexes(
        tmp_path, cli, line, capsys, monkeypatch):
    env = _env(tmp_path)
    _, record = _live_approval(tmp_path, cli, env, line, monkeypatch)
    _damage_served_index(line)
    capsys.readouterr()

    assert _rollback(cli, env) == 0

    assert line.pointer == {"hd51": ROLLBACK_ID}
    store = _store(env)
    assert store.pending() is None
    assert store.load_highwater() == record.table
    assert store.rollback() == ID1
    entry = _entry(env, ID2)
    assert (entry["feed"], entry["approved"]) == ("released", True)
    assert not _tree_of(env, ID2).exists()


@pytest.mark.parametrize("operation", ["run", "approve", "rollback"])
def test_an_open_approval_with_an_unusable_table_entry_stops_every_operation(
        tmp_path, cli, line, capsys, monkeypatch, operation):
    env = _env(tmp_path)
    held, _ = _live_approval(tmp_path, cli, env, line, monkeypatch)
    path = _store(env).root / "pending.json"
    data = json.loads(path.read_text())
    data["table"]["b"]["gone"] = 1
    path.write_text(json.dumps(data))
    content, before = path.read_bytes(), _guard_state(env)
    uploads = list(line.uploads)
    says = f"Feed-Zustand {path} ist unlesbar"
    capsys.readouterr()

    if operation == "run":
        with pytest.raises(RuntimeError, match=f"^{re.escape(says)}$"):
            _release(tmp_path, env, ID3, "1.1-r0", b=False)
    else:
        assert (_approve(cli, env, ID2, held.fingerprint)
                if operation == "approve" else _rollback(cli, env)) == 1
        assert capsys.readouterr().err == f"{says}\n"

    assert path.read_bytes() == content
    assert _guard_state(env) == before
    assert _entry(env, ID2)["feed"] == "held"
    assert _tree_of(env, ID2).is_dir()
    assert line.uploads == uploads and line.pointer == {"hd51": ID2}


@pytest.mark.parametrize("operation", ["run", "approve"])
def test_a_served_table_with_an_unusable_entry_differs_from_the_approval(
        tmp_path, cli, line, capsys, monkeypatch, operation):
    # The gone mark 1 equals True in a plain comparison; the served table
    # is checked as the guard checks a table before it is compared.
    env = _env(tmp_path)
    held, record = _live_approval(tmp_path, cli, env, line, monkeypatch)
    served = line.root / "hd51" / ID2 / "highwater.json"
    table = json.loads(served.read_text())
    table["b"]["gone"] = 1
    served.write_text(json.dumps(table, indent=2, sort_keys=True) + "\n")
    before = _guard_state(env)
    says = DIFFERS.format(run=ID2)
    capsys.readouterr()

    if operation == "run":
        with pytest.raises(RuntimeError, match=f"^{says}$"):
            _release(tmp_path, env, ID3, "1.1-r0", b=False)
    else:
        assert _approve(cli, env, ID2, held.fingerprint) == 1
        assert capsys.readouterr().err == f"{says}\n"

    assert _store(env).pending() == record
    assert _guard_state(env) == before
    assert _entry(env, ID2)["feed"] == "held"


def _outcome(env: Path, line: FakeLine, run: str) -> tuple:
    """What the approval of run left: the guard's state, the record, the
    store's generation, the line, run's entry and its kept tree."""
    store = _store(env)
    entry = {key: value for key, value in _entry(env, run).items()
             if key != "recorded"}
    return (_guard_state(env), store.pending(), store.released_generation(),
            dict(line.pointer), list(line.uploads),
            _files(line.root / "hd51" / run), entry,
            _tree_of(env, run).exists())


def _undisturbed_approve(tmp_path: Path, cli, monkeypatch) -> tuple:
    """The outcome of an approve of ID2, held for the vanished b, that
    nothing disturbs; in an installation and on a line of its own."""
    root = tmp_path / "undisturbed"
    root.mkdir()
    with monkeypatch.context() as patched:
        other = FakeLine(root / "server")
        other.install(patched)
        env = _env(root)
        held = _held(root, env, b=False)
        assert _approve(cli, env, ID2, held.fingerprint) == 0
        return _outcome(env, other, ID2)


FAILURES = {"error": OSError(28, "No space left on device"),
            "interruption": runner.RunAborted("SIGTERM erhalten, Lauf "
                                              "abgebrochen")}


@pytest.mark.parametrize("failure", list(FAILURES))
@pytest.mark.parametrize("place", ["publication", "repeat", "live"])
def test_an_approval_keeps_its_record_until_the_run_state_is_written(
        tmp_path, cli, line, capsys, monkeypatch, place, failure):
    expected = _undisturbed_approve(tmp_path, cli, monkeypatch)
    env = _env(tmp_path)
    if place == "publication":
        held = _held(tmp_path, env, b=False)
    elif place == "repeat":
        _, held = _approve_unswitched(tmp_path, cli, env, line, capsys,
                                      monkeypatch)
    else:
        held, _ = _live_approval(tmp_path, cli, env, line, monkeypatch)
    capsys.readouterr()

    def broken(*args, **kwargs):
        raise FAILURES[failure]
    with monkeypatch.context() as patched:
        patched.setattr("tuxbox_release.runner.update_run", broken)
        assert _approve(cli, env, ID2, held.fingerprint) == (
            0 if failure == "error" else 1)

    assert capsys.readouterr().err == (
        "Warnung: Feed von hd51 ist online, aber das Vermerken im "
        "Laufzustand ist fehlgeschlagen: [Errno 28] No space left on device\n"
        if failure == "error" else "SIGTERM erhalten, Lauf abgebrochen\n")
    store = _store(env)
    assert line.pointer == {"hd51": ID2}
    assert store.pending().run == ID2
    assert store.load_highwater() == store.pending().table
    assert _entry(env, ID2)["feed"] == "held"
    assert _tree_of(env, ID2).is_dir()

    # The next approve settles again and finishes.
    assert _approve(cli, env, ID2, held.fingerprint) == 0

    captured = capsys.readouterr()
    assert captured.out == APPROVED.format(run=ID2) and not captured.err
    assert _outcome(env, line, ID2) == expected


def test_a_rollback_stops_at_a_conflicting_served_table_until_it_is_removed(
        tmp_path, cli, line, capsys):
    # A well-formed served table whose entry has another checksum than the
    # store's at the same version: the rollback refuses it; without the
    # file the rollback takes what the store has.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    served = line.root / "hd51" / ID2 / "highwater.json"
    table = json.loads(served.read_text())
    table["a"]["sha256"] = "f" * 64
    served.write_text(json.dumps(table, indent=2, sort_keys=True) + "\n")
    before, uploads = _guard_state(env), list(line.uploads)
    capsys.readouterr()

    assert _rollback(cli, env) == 1

    assert capsys.readouterr().err == (
        "Feed hd51: a 1.1-r0 hat lokal und auf dem Server verschiedene "
        "Pruefsummen\n")
    assert _guard_state(env) == before
    assert line.uploads == uploads and line.pointer == {"hd51": ID2}

    served.unlink()

    assert _rollback(cli, env) == 0

    captured = capsys.readouterr()
    assert captured.err == (
        "Warnung: der Linie von hd51 fehlen Angaben (highwater.json fehlt); "
        "die Rueckdrehung nimmt, was der Feed-Zustand hat\n")
    assert line.pointer == {"hd51": ROLLBACK_ID}
    store = _store(env)
    assert store.load_highwater() == before[0]
    assert store.rollback() == ID1


# --- renumber ------------------------------------------------------------------

#: The recipe each package of the backwards run comes from.
RECIPES = {"a": "zeta", "b": "alpha", "c": "zeta"}
CLEANSSTATE = ("cd /work && test -r builds/hd51/conf/local.conf && "
               "test -r builds/hd51/conf/bblayers.conf && "
               "source poky/oe-init-build-env /work/builds/hd51 > /dev/null "
               "&& bitbake -c cleansstate alpha zeta")


@pytest.fixture
def docker(monkeypatch):
    """docker as the build module calls it: run_rc is what docker run
    returns, left what docker ps still lists; calls and the log files of
    docker run are recorded."""
    fake = SimpleNamespace(calls=[], logs=[], run_rc=0, left="")

    def fake_run(cmd, **kwargs):
        fake.calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            fake.logs.append(kwargs["stdout"].name)
            return subprocess.CompletedProcess(cmd, fake.run_rc)
        out = fake.left if cmd[:2] == ["docker", "ps"] else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", fake_run)
    return fake


def _renumber_env(tmp_path: Path, configured: bool = True) -> Path:
    """An environment whose TMPDIRs lie below tmp_path; with configured,
    hd51 has a build configuration on the host."""
    env = _env(tmp_path, TUXBOX_TMP_ROOT=str(tmp_path / "ssd"))
    if configured:
        conf = _cfg(env).checkout / "builds" / "hd51" / "conf"
        conf.mkdir(parents=True)
        for name in ("local.conf", "bblayers.conf"):
            (conf / name).write_text("")
    return env


def _backwards(env: Path, recipes: dict | None = None) -> GuardResult:
    """ID1 releases a, b and c at 2.0-r0; ID2 builds them at 1.0-r0 and is
    held for three backwards packages of two recipes (RECIPES, changed by
    recipes; "" leaves the OE field out)."""
    recipes = {**RECIPES, **(recipes or {})}

    def packages(version: str) -> list[dict]:
        return [{"name": name, "version": version, "oe": recipes[name]}
                for name in ("a", "b", "c")]
    assert _release_packages(env, ID1, packages("2.0-r0"))[0] == "released"
    status, result = _release_packages(env, ID2, packages("1.0-r0"))
    assert status == "held"
    assert [(f.kind, f.package) for f in result.findings] == [
        ("backwards", "a"), ("backwards", "b"), ("backwards", "c")]
    return result


def _renumber(cli, env: Path, run: str, machine: str = "hd51") -> int:
    return cli.main(["renumber", "--env", str(env), "--machine", machine,
                     "--run", run])


def _entry(env: Path, run: str, machine: str = "hd51") -> dict:
    return json.loads((_cfg(env).state_dir / f"{run}.json").read_text()
                      )["machines"][machine]


KERNEL_PACKAGE = "kernel-image-zimage-4.10.12"


def _kernel_backwards(env: Path) -> None:
    """ID1 releases the kernel image of recipe linux-hd51 and a of recipe
    zeta at 2.0-r0; ID2 brings both back at 1.0-r0 and is held."""
    def packages(version: str) -> list[dict]:
        return [{"name": KERNEL_PACKAGE, "version": version,
                 "oe": "linux-hd51"},
                {"name": "a", "version": version, "oe": "zeta"}]
    assert _release_packages(env, ID1, packages("2.0-r0"))[0] == "released"
    status, result = _release_packages(env, ID2, packages("1.0-r0"))
    assert status == "held"
    assert {f.kind for f in result.findings} == {"backwards"}


def test_renumber_leaves_the_kernel_recipe_alone_unless_allowed(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _kernel_backwards(env)
    before = _entry(env, ID2)
    _renumber_refused(cli, env, docker, capsys, ID2,
                      "Feed hd51: linux-hd51 liefert das Kernel-Abbild; ein "
                      "neuer Bau kann von dem der Linie abweichen und waere "
                      "dann in dieser Linie nicht veroeffentlichbar. Mit "
                      "--allow-kernel trotzdem neu bauen lassen")
    assert docker.calls == []
    assert _entry(env, ID2) == before


def test_renumber_leaves_any_package_of_the_kernel_recipe_alone(
        tmp_path, cli, line, docker, capsys):
    # Only kernel-dev came back lower, but its recipe ships the image.
    env = _renumber_env(tmp_path)

    def packages(version: str) -> list[dict]:
        return [{"name": KERNEL_PACKAGE, "version": "2.0-r0",
                 "oe": "linux-hd51"},
                {"name": "kernel-dev", "version": version,
                 "oe": "linux-hd51"},
                {"name": "a", "version": "2.0-r0", "oe": "zeta"}]
    assert _release_packages(env, ID1, packages("2.0-r0"))[0] == "released"
    status, result = _release_packages(env, ID2, packages("1.0-r0"))
    assert status == "held"
    assert [(f.kind, f.package) for f in result.findings] == [
        ("backwards", "kernel-dev")]
    _renumber_refused(cli, env, docker, capsys, ID2,
                      "Feed hd51: linux-hd51 liefert das Kernel-Abbild; ein "
                      "neuer Bau kann von dem der Linie abweichen und waere "
                      "dann in dieser Linie nicht veroeffentlichbar. Mit "
                      "--allow-kernel trotzdem neu bauen lassen")
    assert docker.calls == []


@pytest.mark.parametrize("allow_kernel", [False, True])
def test_renumber_needs_the_recipe_of_every_kernel_image_package(
        tmp_path, cli, line, docker, capsys, allow_kernel):
    # Without it nobody can tell whether a selected recipe ships the image.
    env = _renumber_env(tmp_path)

    def packages(version: str) -> list[dict]:
        return [{"name": KERNEL_PACKAGE, "version": "2.0-r0"},
                {"name": "a", "version": version, "oe": "zeta"}]
    assert _release_packages(env, ID1, packages("2.0-r0"))[0] == "released"
    assert _release_packages(env, ID2, packages("1.0-r0"))[0] == "held"
    capsys.readouterr()
    argv = ["renumber", "--env", str(env), "--machine", "hd51", "--run", ID2]
    if allow_kernel:
        assert cli.main(argv + ["--allow-kernel"]) == 0
        assert capsys.readouterr().out.endswith("nummeriert: zeta\n")
        return
    assert cli.main(argv) == 1
    assert capsys.readouterr().err == (f"Feed hd51: zu Paket {KERNEL_PACKAGE} "
                                       f"laesst sich kein Rezept bestimmen\n")
    assert docker.calls == []


def test_renumber_rebuilds_the_kernel_recipe_when_allowed(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _kernel_backwards(env)
    capsys.readouterr()
    assert cli.main(["renumber", "--env", str(env), "--machine", "hd51",
                     "--run", ID2, "--allow-kernel"]) == 0
    assert capsys.readouterr().out == (
        "Fuer hd51 werden beim naechsten Lauf neu gebaut und neu "
        "nummeriert: linux-hd51, zeta\n")
    [run] = [cmd for cmd in docker.calls if cmd[:2] == ["docker", "run"]]
    assert run[-1].endswith(" && bitbake -c cleansstate linux-hd51 zeta")
    assert _entry(env, ID2)["renumbered"] == ["linux-hd51", "zeta"]


def test_renumber_help_names_its_options():
    listing = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                             capture_output=True, text=True, check=True)
    assert ("renumber build and number the packages again that a held run "
            "brought back with a lower revision") in " ".join(
                listing.stdout.split())
    result = subprocess.run([sys.executable, str(SCRIPT), "renumber",
                             "--help"],
                            capture_output=True, text=True, check=True)
    for option in ("--machine", "--run", "--env", "--allow-kernel"):
        assert option in result.stdout
    assert ("--allow-kernel also rebuild the recipe that ships the kernel "
            "image") in " ".join(result.stdout.split())


def test_renumber_drops_the_cached_objects_of_the_backwards_recipes(
        tmp_path, cli, line, docker, signals, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    cfg = _cfg(env)
    store, uploads, pointer = (_files(_store(env).root), list(line.uploads),
                               dict(line.pointer))
    capsys.readouterr()

    assert _renumber(cli, env, ID2) == 0

    captured = capsys.readouterr()
    assert captured.out == ("Fuer hd51 werden beim naechsten Lauf neu gebaut "
                            "und neu nummeriert: alpha, zeta\n")
    assert not captured.err
    assert signals == ["installed"]
    [run] = [cmd for cmd in docker.calls if cmd[:2] == ["docker", "run"]]
    assert run[-1].endswith(" && bitbake -c cleansstate alpha zeta")
    assert run[-1] == CLEANSSTATE
    # Mounts, environment, name and image are those of hd51's build.
    build = container_command(cfg, Machine("hd51", "hd51"),
                              feed_url=image_feed_url(cfg, "hd51"))
    assert run[:-1] == build[:-1]
    assert f"LOCAL_FEED_BASE_URL={image_feed_url(cfg, 'hd51')}" in run
    assert docker.logs == [str(cfg.runs_dir / ID2 / "renumber-hd51.log")]
    assert not tmp_dir(cfg, Machine("hd51", "hd51")).exists()
    assert _entry(env, ID2)["renumbered"] == ["alpha", "zeta"]
    # Nothing goes online and the feed store stays as it was.
    assert line.uploads == uploads and line.pointer == pointer
    assert _files(_store(env).root) == store
    assert _tree_of(env, ID2).is_dir()


def _renumber_refused(cli, env: Path, docker, capsys, run: str,
                      says: str) -> None:
    """renumber returns 1 with says on stderr; no container is started."""
    capsys.readouterr()
    assert _renumber(cli, env, run) == 1
    captured = capsys.readouterr()
    assert captured.err == f"{says}\n" and not captured.out
    assert not [cmd for cmd in docker.calls if cmd[:2] == ["docker", "run"]]
    state = _cfg(env).state_dir / f"{run}.json"
    if state.is_file():
        assert "renumbered" not in _entry(env, run)


def test_renumber_refuses_a_run_that_is_not_recorded(tmp_path, cli, line,
                                                     docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    _renumber_refused(cli, env, docker, capsys, ID5,
                      f"Lauf {ID5} ist nicht aufgezeichnet")
    assert docker.calls == []


def test_renumber_refuses_a_run_that_did_not_hold_the_machine(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    _renumber_refused(cli, env, docker, capsys, ID1,
                      f"Feed hd51: der Lauf {ID1} hat ihn nicht angehalten")
    assert docker.calls == []


def test_renumber_refuses_a_hold_without_backwards_packages(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _held(tmp_path, env, b=False)
    _renumber_refused(cli, env, docker, capsys, ID2,
                      f'Feed hd51: der Lauf {ID2} hat keinen Befund '
                      f'"backwards"; eine neue Nummer hilft hier nicht')
    assert docker.calls == []


def test_renumber_refuses_a_run_whose_tree_is_gone(tmp_path, cli, line,
                                                   docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    shutil.rmtree(_tree_of(env, ID2))
    _renumber_refused(cli, env, docker, capsys, ID2,
                      f"Feed hd51: der angehaltene Stand des Laufs {ID2} "
                      f"liegt nicht mehr vor; den naechsten Lauf abwarten")
    assert docker.calls == []


def test_renumber_refuses_a_package_the_tree_does_not_hold(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    findings = _entry(env, ID2)["findings"] + [
        {"kind": "backwards", "package": "x", "old": "2.0-r0",
         "new": "1.0-r0", "detail": ""}]
    update_run(_cfg(env).state_dir, ID2, "hd51", findings=findings)
    _renumber_refused(cli, env, docker, capsys, ID2,
                      "Feed hd51: zu Paket x laesst sich kein Rezept "
                      "bestimmen")
    assert docker.calls == []


@pytest.mark.parametrize("oe", ["", "al pha", "alpha;reboot"])
def test_renumber_refuses_a_package_without_a_usable_recipe(
        tmp_path, cli, line, docker, capsys, oe):
    env = _renumber_env(tmp_path)
    _backwards(env, {"b": oe})
    _renumber_refused(cli, env, docker, capsys, ID2,
                      "Feed hd51: zu Paket b laesst sich kein Rezept "
                      "bestimmen")
    assert docker.calls == []


def _restate(tree: Path, package: str, field: str, value: str) -> None:
    """Give one field of package's stanza in the index of tree another
    value, in Packages and Packages.gz alike."""
    arch_dir = tree / "all"
    lines = (arch_dir / "Packages").read_text().split("\n")
    stanza = ""
    for at, text in enumerate(lines):
        if text.startswith("Package: "):
            stanza = text[len("Package: "):]
        elif stanza == package and text.startswith(f"{field}: "):
            lines[at] = f"{field}: {value}"
    text = "\n".join(lines)
    (arch_dir / "Packages").write_text(text)
    (arch_dir / "Packages.gz").write_bytes(gzip.compress(text.encode(),
                                                         mtime=0))


def _other_bytes(ipk: Path) -> None:
    """Change the last byte of ipk's data archive: the file keeps its size
    and its control data, with other bytes."""
    blob = bytearray(ipk.read_bytes())
    header = blob.rindex(b"data.tar.")
    size = int(blob[header + 48:header + 58])
    blob[header + 60 + size - 1] ^= 0xFF
    ipk.write_bytes(bytes(blob))


@pytest.mark.parametrize("damage", ["file", "control"])
def test_renumber_takes_a_recipe_only_from_the_file_the_index_names(
        tmp_path, cli, line, docker, capsys, damage):
    env = _renumber_env(tmp_path)
    _backwards(env)
    tree = _tree_of(env, ID2)
    if damage == "file":
        # Another file under the name the index gives b: as large, with the
        # same package, version and architecture, but other bytes.
        ipk = tree / "all" / "b_1.0-r0_all.ipk"
        before = ipk.read_bytes()
        _other_bytes(ipk)
        assert ipk.stat().st_size == len(before)
        assert ipk.read_bytes() != before
        control = _control_of(ipk)
        assert (control["Package"], control["Version"],
                control["Architecture"]) == ("b", "1.0-r0", "all")
    else:
        # The index entry names another version than the file's control.
        _restate(tree, "b", "Version", "1.0-r1")
    _renumber_refused(cli, env, docker, capsys, ID2,
                      "Feed hd51: zu Paket b laesst sich kein Rezept "
                      "bestimmen")
    assert docker.calls == []


@pytest.mark.parametrize("twice", ["b", KERNEL_PACKAGE])
def test_renumber_resolves_no_recipe_for_a_name_indexed_twice(
        tmp_path, cli, line, docker, capsys, twice):
    # Which of the two files decided the recipe could not be told; the
    # guard refuses such a tree as well.
    env = _renumber_env(tmp_path)
    _backwards(env)
    tree = _tree_of(env, ID2)
    if twice == "b":
        places, recipe = ("hd51",), "alpha"
    else:
        places, recipe = ("all", "hd51"), "linux-hd51"
    for arch in places:
        make_ipk(tree / arch, twice, "1.0-r0", arch, oe=recipe)
        write_indexes(tree / arch)
    _renumber_refused(cli, env, docker, capsys, ID2,
                      f"Paket {twice} liegt in zwei Architekturen")
    assert docker.calls == []


def test_renumber_acts_only_on_the_newest_feed_result_of_the_machine(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    # A later run held hd51 again.
    status, _ = _release_packages(env, ID3, [
        {"name": name, "version": "1.0-r0", "oe": RECIPES[name]}
        for name in ("a", "b", "c")])
    assert status == "held"
    _renumber_refused(cli, env, docker, capsys, ID2,
                      f"Feed hd51: der Lauf {ID2} ist nicht mehr der neueste "
                      f"Stand dieser Maschine (neuer: {ID3}); nichts verworfen")
    assert docker.calls == []


def test_renumber_counts_an_unreadable_later_state_as_newer(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    (_cfg(env).state_dir / f"{ID3}.json").write_text("{not json")
    _renumber_refused(cli, env, docker, capsys, ID2,
                      f"Feed hd51: der Lauf {ID2} ist nicht mehr der neueste "
                      f"Stand dieser Maschine (neuer: {ID3}); nichts verworfen")
    assert docker.calls == []


def test_renumber_ignores_later_runs_without_a_feed_result_of_the_machine(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    later = BuildState(_cfg(env).state_dir, ID3, mode="packages")
    later.machine_result("hd51", "failed", returncode=1)
    later.machine_result("hd60", "ok")
    later.update_machine("hd60", feed="released", generation=ID3)
    capsys.readouterr()
    assert _renumber(cli, env, ID2) == 0
    assert "alpha, zeta" in capsys.readouterr().out


def test_renumber_of_a_run_already_renumbered_starts_nothing(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    assert _renumber(cli, env, ID2) == 0
    docker.calls.clear()
    capsys.readouterr()

    assert _renumber(cli, env, ID2) == 0

    captured = capsys.readouterr()
    assert captured.out == (f"Fuer hd51 ist der Lauf {ID2} schon neu "
                            f"nummeriert (alpha, zeta); naechsten Lauf "
                            f"abwarten\n")
    assert not captured.err
    assert docker.calls == []
    assert _entry(env, ID2)["renumbered"] == ["alpha", "zeta"]


def test_renumber_refuses_a_machine_without_a_build_configuration(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path, configured=False)
    _backwards(env)
    _renumber_refused(cli, env, docker, capsys, ID2,
                      "Feed hd51: fuer diese Maschine gibt es noch keine "
                      "Baukonfiguration")
    assert docker.calls == []


def test_a_failed_cleaning_names_its_log_and_records_nothing(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    docker.run_rc = 3
    log = _cfg(env).runs_dir / ID2 / "renumber-hd51.log"
    capsys.readouterr()
    assert _renumber(cli, env, ID2) == 1
    captured = capsys.readouterr()
    assert captured.err == (f"Feed hd51: das Verwerfen der gebauten Staende "
                            f"ist gescheitert, siehe {log}\n")
    assert not captured.out
    assert docker.logs == [str(log)]
    assert not tmp_dir(_cfg(env), Machine("hd51", "hd51")).exists()
    assert "renumbered" not in _entry(env, ID2)


def test_renumber_refuses_while_a_leftover_container_stays(
        tmp_path, cli, line, docker, capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    docker.left = "3f2a1b\n"
    name = container_name(_cfg(env), Machine("hd51", "hd51"))
    assert name.startswith("tuxbox-build-hd51-")
    # The container may still be building there.
    work = tmp_dir(_cfg(env), Machine("hd51", "hd51")) / "work"
    work.mkdir(parents=True)
    (work / "stamp").write_text("busy")
    _renumber_refused(cli, env, docker, capsys, ID2,
                      f"Container {name} laeuft noch und liess sich nicht "
                      f"entfernen")
    assert (work / "stamp").read_text() == "busy"


def test_renumber_waits_for_a_running_build(tmp_path, cli, line, docker,
                                            capsys):
    env = _renumber_env(tmp_path)
    _backwards(env)
    capsys.readouterr()
    with acquire_lock(_cfg(env).state_dir) as lock:
        assert _renumber(cli, env, ID2) == 1
        assert lock.read_text() == f"{os.getpid()}\n"
    assert "Build" in capsys.readouterr().err
    assert docker.calls == []
    assert "renumbered" not in _entry(env, ID2)


@pytest.mark.parametrize("machine, run", [
    ("hd52", ID2), ("hd51", "2026-11-02"), ("hd51", f"../{ID2}"),
    ("hd51", "")])
def test_renumber_refuses_bad_input_and_writes_nothing(
        tmp_path, cli, docker, capsys, signals, machine, run):
    env = _env(tmp_path)
    assert _renumber(cli, env, run, machine) == 2
    assert not (tmp_path / "work").exists()
    captured = capsys.readouterr()
    assert captured.err and not captured.out
    assert signals == [] and docker.calls == []


def test_renumber_refuses_an_incomplete_feed_configuration(tmp_path, cli,
                                                           docker, capsys):
    env = _env(tmp_path, feed=False)
    assert _renumber(cli, env, ID2) == 1
    assert not (tmp_path / "work").exists()
    assert "TUXBOX_FEED_BASE_URL" in capsys.readouterr().err
    assert docker.calls == []


def _held_with(*kinds: str) -> GuardResult:
    findings = tuple(Finding(kind, f"p{n}", "2.0-r0", "1.0-r0")
                     for n, kind in enumerate(kinds))
    return GuardResult(findings=findings, changes=(), kernel_digest="",
                       removed=frozenset(), fingerprint=FP)


RENUMBER_ISSUE = (f"Die Befunde sind nicht freigebbar (Fingerabdruck `{FP}`). "
                  f"Kommen die Pakete nach einem zurueckgenommenen "
                  f"Layer-Stand mit ihrer alten Revision aus dem "
                  f"Zwischenspeicher, auf dem Build-Host neu bauen und neu "
                  f"nummerieren lassen; der naechste Lauf prueft den Stand "
                  f"dann neu:")
EPOCH_ISSUE = ("Ist dagegen die Version selbst niedriger als die "
               "veroeffentlichte, hilft das nicht: dann im Rezept die Epoche "
               "(PE) anheben.")
FIX_ISSUE = (f"Die Befunde sind nicht freigebbar (Fingerabdruck `{FP}`): erst "
             f"die Pakete korrigieren, dann neu bauen.")


@pytest.mark.parametrize("kinds", [("backwards",),
                                   ("backwards", "vanished", "backwards")])
def test_the_held_issue_names_renumber_when_only_backwards_blocks(kinds):
    body = runner._held_issue("hd51", ID3, _held_with(*kinds), packages=True)
    lines = body.splitlines()
    at = lines.index(RENUMBER_ISSUE)
    assert lines[at + 1:] == [
        "", f"    tuxbox-release renumber --machine hd51 --run {ID3}", "",
        EPOCH_ISSUE]
    assert FIX_ISSUE not in lines and "approve" not in body


def test_the_held_issue_keeps_its_sentence_for_other_unapprovable_kinds():
    body = runner._held_issue("hd51", ID3,
                              _held_with("backwards", "same-version-changed"),
                              packages=True)
    assert body.splitlines()[-1] == FIX_ISSUE
    assert "renumber" not in body


def _held_state(env: Path, kinds, **extra) -> None:
    state = _run_state(env)
    state.machine_result("hd51", "ok")
    state.update_machine("hd51", feed="held", generation=ID2, changes=0,
                         fingerprint=FP,
                         findings=[{"kind": kind, "package": f"p{n}",
                                    "old": "2.0-r0", "new": "1.0-r0",
                                    "detail": ""}
                                   for n, kind in enumerate(kinds)],
                         **extra)


@pytest.mark.parametrize("kinds, second", [
    (["backwards"], f"neu nummerieren: tuxbox-release renumber --machine "
                    f"hd51 --run {ID3}"),
    (["backwards", "vanished"], f"neu nummerieren: tuxbox-release renumber "
                                f"--machine hd51 --run {ID3}"),
    (["backwards", "same-version-changed"], "nicht freigebbar")])
def test_status_names_renumber_when_only_backwards_blocks(tmp_path, cli,
                                                          capsys, kinds,
                                                          second):
    env = _env(tmp_path)
    _held_state(env, kinds)
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert (f"  hd51       ok, Feed held, Generation {ID2}, Fingerabdruck "
            f"{FP}\n             {second}\n") in out


@pytest.mark.parametrize("recipes", [["alpha"], ["alpha", "zeta"]])
def test_status_says_a_renumbered_run_waits_for_the_next(tmp_path, cli,
                                                         capsys, recipes):
    env = _env(tmp_path)
    _held_state(env, ["backwards", "backwards"], renumbered=recipes)
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert (f"Fingerabdruck {FP}\n             neu nummeriert (Rezepte: "
            f"{len(recipes)}), naechsten Lauf abwarten\n") in out
    assert "renumber --machine" not in out


def test_status_after_renumber_keeps_a_mixed_hold_unapprovable(tmp_path, cli,
                                                               capsys):
    env = _env(tmp_path)
    _held_state(env, ["backwards", "same-version-changed"],
                renumbered=["alpha"])
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert f"Fingerabdruck {FP}\n             nicht freigebbar\n" in out
    assert "neu nummeriert" not in out


def test_status_after_renumber_names_the_recipes_cleaned(tmp_path, cli, line,
                                                         docker, capsys):
    env = _renumber_env(tmp_path)
    held = _backwards(env)
    assert _renumber(cli, env, ID2) == 0
    capsys.readouterr()
    assert cli.main(["status", "--env", str(env)]) == 0
    assert (f"Fingerabdruck {held.fingerprint}\n             neu nummeriert "
            f"(Rezepte: 2), naechsten Lauf abwarten\n"
            ) in capsys.readouterr().out


# --- feed-rollback -------------------------------------------------------------

def test_feed_rollback_publishes_the_old_indexes_with_the_new_table(
        tmp_path, cli, line, signals, capsys):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    capsys.readouterr()

    assert _rollback(cli, env) == 0

    store = _store(env)
    served = line.root / "hd51" / ROLLBACK_ID
    assert line.pointer == {"hd51": ROLLBACK_ID}
    assert line.uploads[-1] == ("hd51", ROLLBACK_ID, ID2)
    for name in ("Packages", "Packages.gz"):
        assert ((served / "all" / name).read_bytes() ==
                (store.generation_indexes(ID1) / "all" / name).read_bytes())
    assert {"a_1.0-r0_all.ipk", "b_1.0-r0_all.ipk"} <= {
        p.name for p in (served / "all").glob("*.ipk")}
    table = json.loads((served / "highwater.json").read_text())
    assert table["a"]["version"] == "1.1-r0"
    assert store.load_highwater() == table
    assert store.released_generation() == ROLLBACK_ID
    assert store.rollback() == ID1
    assert not (_cfg(env).artifacts_dir / ROLLBACK_ID).exists()
    assert signals == ["installed"]
    assert capsys.readouterr().out == (
        f"Feed von hd51 zurueckgedreht auf {ID1} (neue Generation "
        f"{ROLLBACK_ID}). Die naechste Freigabe fuer hd51 braucht "
        f"\"tuxbox-release approve\".\n")


def test_a_rollback_keeps_the_packages_of_the_released_state(tmp_path, cli,
                                                             line):
    # Boxes that read B's index must still find B's files after the switch.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    served = line.root / "hd51" / ROLLBACK_ID / "all"
    by_b = line.root / "hd51" / ID2 / "all"
    b_files = {p.name for p in by_b.glob("*.ipk")}
    assert "a_1.1-r0_all.ipk" in b_files
    assert b_files <= {p.name for p in served.glob("*.ipk")}
    for name in b_files:
        assert (served / name).read_bytes() == (by_b / name).read_bytes()
    assert (served / "Packages").read_bytes() == (
        _store(env).generation_indexes(ID1) / "all" / "Packages").read_bytes()


def test_a_rollback_from_a_store_behind_the_line_keeps_its_versions(
        tmp_path, cli, line):
    # The store was restored from a copy taken before ID2: the rollback
    # must not publish a table lower than the one the line serves.
    env = _env(tmp_path)
    assert _release(tmp_path, env, ID1, "1.0-r0")[0] == "released"
    root = _store(env).root
    shutil.copytree(root, tmp_path / "copy", symlinks=True)
    assert _release(tmp_path, env, ID2, "1.1-r0")[0] == "released"
    shutil.rmtree(root)
    shutil.copytree(tmp_path / "copy", root, symlinks=True)
    assert _store(env).load_highwater()["a"]["version"] == "1.0-r0"

    assert _rollback(cli, env) == 0
    served = json.loads((line.root / "hd51" / ROLLBACK_ID /
                         "highwater.json").read_text())
    assert served["a"]["version"] == "1.1-r0"
    assert _store(env).load_highwater() == served


def test_a_rollback_whose_switch_fails_keeps_its_tree_and_its_hold(
        tmp_path, cli, line, capsys):
    # Whether the switch took effect is unknown to the runner, so the hold
    # is set before anything is published and stays.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    line.fail_switch.add("hd51")

    assert _rollback(cli, env) == 1

    captured = capsys.readouterr()
    assert "Umschalten fehlgeschlagen" in captured.err and not captured.out
    assert line.pointer == {"hd51": ID2}
    stage = _cfg(env).artifacts_dir / ROLLBACK_ID
    assert (stage / "feed" / "hd51").is_dir()
    assert (stage / "rollback-stage").read_text() == f"hd51 {ID1}\n"
    assert _store(env).rollback() == ID1


def test_a_switch_that_takes_effect_but_reports_failure_leaves_the_hold(
        tmp_path, cli, line):
    # The line names the new generation, so the switch happened and the
    # rollback completes; the hold set before it stays.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    line.lost_switch_reply.add("hd51")
    assert _rollback(cli, env) == 0
    assert line.pointer == {"hd51": ROLLBACK_ID}
    assert _store(env).rollback() == ID1

    line.lost_switch_reply.clear()
    status, result = _release(tmp_path, env, ID3, "1.2-r0")
    assert status == "held"
    assert [f.kind for f in result.findings] == ["rolled-back"]
    assert line.pointer == {"hd51": ROLLBACK_ID}


def test_a_rollback_repairs_a_line_without_its_records_and_warns(
        tmp_path, cli, line, capsys):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    served = line.root / "hd51" / ID2
    (served / "line.json").unlink()
    (served / "highwater.json").unlink()
    capsys.readouterr()
    assert _rollback(cli, env) == 0
    captured = capsys.readouterr()
    assert captured.err.startswith("Warnung: ")
    assert "line.json fehlt" in captured.err
    assert "highwater.json fehlt" in captured.err
    assert line.pointer == {"hd51": ROLLBACK_ID}
    assert "zurueckgedreht" in captured.out


@pytest.mark.parametrize("record, content", [
    ("line.json", "{not json"),
    ("line.json", '{"generation": "x", "kernel_baseline": "", '
                  '"rollback": ""}'),
    ("highwater.json", "{not json"),
    ("highwater.json", "[]"),
    ("highwater.json", '{"p": {}}'),
    ("highwater.json", '{"a": {"version": "1.0-r0", "sha256": "xyz"}}')])
def test_a_rollback_repairs_a_line_whose_records_are_unreadable(
        tmp_path, cli, line, capsys, record, content):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    (line.root / "hd51" / ID2 / record).write_text(content)
    capsys.readouterr()

    assert _rollback(cli, env) == 0

    captured = capsys.readouterr()
    assert captured.err == (f"Warnung: der Linie von hd51 fehlen Angaben "
                            f"({record} unlesbar); die Rueckdrehung nimmt, "
                            f"was der Feed-Zustand hat\n")
    assert line.pointer == {"hd51": ROLLBACK_ID}
    served = line.root / "hd51" / ROLLBACK_ID
    assert json.loads((served / "line.json").read_text())["rollback"] == ID1
    table = json.loads((served / "highwater.json").read_text())
    assert table == _store(env).load_highwater()
    assert table["a"]["version"] == "1.1-r0"
    # A release fails closed on the same input.
    (line.root / "hd51" / ROLLBACK_ID / record).write_text(content)
    with pytest.raises(RuntimeError, match=(
            f"die Linie ist unvollstaendig \\({record} unlesbar\\)")):
        _release(tmp_path, env, ID3, "1.2-r0")


TRUNCATED = "Feed hd51/line.json: Antwort unvollstaendig"


@pytest.mark.parametrize("error, problem", [
    (RecordUnreadable("Feed hd51/line.json: unlesbar"), "line.json unlesbar"),
    (RuntimeError(TRUNCATED), f"line.json nicht lesbar: {TRUNCATED}")])
def test_a_rollback_ignores_a_line_json_its_upload_cannot_read(
        tmp_path, cli, line, capsys, monkeypatch, error, problem):
    # Readable when the rollback starts, unreadable when it publishes.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    reads = []

    def flaky(cfg, machine, once=False):
        reads.append(machine)
        if len(reads) == 2:
            raise error
        return line.published_line(cfg, machine)
    monkeypatch.setattr("tuxbox_release.runner.published_line", flaky)
    capsys.readouterr()
    assert _rollback(cli, env) == 0
    assert capsys.readouterr().err == (
        f"Warnung: der Linie von hd51 fehlen Angaben ({problem}); "
        f"die Rueckdrehung nimmt, was der Feed-Zustand hat\n")
    assert line.pointer == {"hd51": ROLLBACK_ID}
    assert line.uploads[-1] == ("hd51", ROLLBACK_ID, ID2)


@pytest.mark.parametrize("record, reader, error", [
    ("line.json", "published_line", TRUNCATED),
    ("line.json", "published_line", "Feed hd51/line.json: HTTP-Status 500"),
    ("highwater.json", "published_highwater",
     "Feed hd51/highwater.json: Antwort unvollstaendig")])
def test_a_rollback_passes_a_record_the_line_cannot_deliver(
        tmp_path, cli, line, capsys, monkeypatch, record, reader, error):
    # Every request for the record fails; the rollback works from the
    # store and names the record once.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    reads = []

    def failing(cfg, machine, once=False):
        reads.append(machine)
        raise RuntimeError(error)
    monkeypatch.setattr(f"tuxbox_release.runner.{reader}", failing)
    capsys.readouterr()

    assert _rollback(cli, env) == 0

    captured = capsys.readouterr()
    assert captured.err == (f"Warnung: der Linie von hd51 fehlen Angaben "
                            f"({record} nicht lesbar: {error}); die "
                            f"Rueckdrehung nimmt, was der Feed-Zustand hat\n")
    assert reads == ["hd51"] * (2 if record == "line.json" else 1)
    assert line.pointer == {"hd51": ROLLBACK_ID}
    served = line.root / "hd51" / ROLLBACK_ID
    assert json.loads((served / "line.json").read_text())["rollback"] == ID1
    assert json.loads((served / "highwater.json").read_text()
                      ) == _store(env).load_highwater()
    # A release fails on the same read.
    with pytest.raises(RuntimeError, match=f"^{error}$"):
        _release(tmp_path, env, ID3, "1.2-r0")
    assert line.pointer == {"hd51": ROLLBACK_ID}


def test_only_a_rollback_does_not_wait_for_the_records_of_the_line(
        tmp_path, cli, line, capsys, monkeypatch):
    # Boxes wait for it, and it goes on without them; a release and an
    # approval cannot.
    env = _env(tmp_path)
    _approve_unswitched(tmp_path, cli, env, line, capsys, monkeypatch)
    # The next run asks whether the approval went online.
    _held_again_for_b(tmp_path, env, line, rolled_back=False)
    assert {once for _, once in line.reads} == {False}
    line.reads.clear()
    assert _rollback(cli, env) == 0
    assert line.reads == [
        ("line.json", True),  # is the open approval online?
        ("line.json", True), ("highwater.json", True),
        ("line.json", True)]  # before the upload


@pytest.mark.parametrize("at", [1, 2])
def test_an_interruption_while_a_rollback_reads_the_line_aborts_it(
        tmp_path, cli, line, capsys, monkeypatch, at):
    # at: the read that is interrupted, before the rollback starts (1) or
    # when it publishes (2).
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    reads = []

    def killed(cfg, machine, once=False):
        reads.append(machine)
        if len(reads) == at:
            raise runner.RunAborted("SIGTERM erhalten, Lauf abgebrochen")
        return line.published_line(cfg, machine)
    monkeypatch.setattr("tuxbox_release.runner.published_line", killed)
    capsys.readouterr()
    assert _rollback(cli, env) == 1
    assert capsys.readouterr().err == "SIGTERM erhalten, Lauf abgebrochen\n"
    assert len(reads) == at
    assert line.pointer == {"hd51": ID2} and len(line.uploads) == 2


def test_an_os_error_of_a_rollback_is_one_line_on_stderr(tmp_path, cli, line,
                                                         capsys, monkeypatch):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    capsys.readouterr()

    def broken(self, generation, staged):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(FeedStore, "restage", broken)
    assert _rollback(cli, env) == 1
    captured = capsys.readouterr()
    assert captured.err == "[Errno 28] No space left on device\n"
    assert not captured.out and line.pointer == {"hd51": ID2}


def test_a_rollback_to_an_unknown_generation_changes_nothing(tmp_path, cli,
                                                             line, capsys):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env, generation="20260101T000000Z") == 1
    assert "unbekannt" in capsys.readouterr().err
    assert line.pointer == {"hd51": ID2} and len(line.uploads) == 2
    assert _store(env).rollback() == ""
    assert not (_cfg(env).artifacts_dir / ROLLBACK_ID).exists()


def test_a_rollback_of_an_unknown_machine_returns_2(tmp_path, cli, line,
                                                    capsys):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env, machine="hd52") == 2
    assert capsys.readouterr().err
    assert line.pointer == {"hd51": ID2}


def test_a_rollback_refuses_an_incomplete_feed_configuration(tmp_path, cli,
                                                             capsys):
    env = _env(tmp_path, feed=False)
    assert _rollback(cli, env) == 1
    assert "TUXBOX_FEED_BASE_URL" in capsys.readouterr().err
    assert not (tmp_path / "work").exists()


def test_a_rollback_waits_for_a_running_build(tmp_path, cli, line, capsys):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    with acquire_lock(_cfg(env).state_dir) as lock:
        assert _rollback(cli, env) == 1
        # The refused rollback leaves the holder's lock file alone.
        assert lock.read_text() == f"{os.getpid()}\n"
    assert "Build" in capsys.readouterr().err
    assert line.pointer == {"hd51": ID2} and len(line.uploads) == 2


# --- the hold a rollback leaves ------------------------------------------------

def test_after_a_rollback_the_next_release_waits_for_an_approval(
        tmp_path, cli, line):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0

    status, result = _release(tmp_path, env, ID3, "1.2-r0")
    assert status == "held"
    assert [(f.kind, f.package, f.old, f.new, f.detail)
            for f in result.findings] == [
        ("rolled-back", "", ID1, "", "Linie wurde zurueckgedreht")]
    assert line.pointer == {"hd51": ROLLBACK_ID}

    assert result.fingerprint == fingerprint(result.findings, ROLLBACK_ID)
    assert _approve(cli, env, ID3, result.fingerprint) == 0
    assert line.pointer == {"hd51": ID3}
    assert _store(env).rollback() == ""
    status, _ = _release(tmp_path, env, ID4, "1.3-r0")
    assert status == "released" and line.pointer == {"hd51": ID4}


def test_a_rollback_names_its_hold_on_the_line(tmp_path, cli, line):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    served = json.loads((line.root / "hd51" / ROLLBACK_ID /
                         "line.json").read_text())
    assert served["generation"] == ROLLBACK_ID and served["rollback"] == ID1


def test_a_store_restored_from_before_a_rollback_keeps_the_hold(
        tmp_path, cli, line):
    # The backup knows nothing of the rollback; the line does.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    root = _store(env).root
    shutil.copytree(root, tmp_path / "copy", symlinks=True)
    assert _rollback(cli, env) == 0
    shutil.rmtree(root)
    shutil.copytree(tmp_path / "copy", root, symlinks=True)
    assert _store(env).rollback() == ""

    status, result = _release(tmp_path, env, ID3, "1.2-r0")
    assert status == "held"
    assert [(f.kind, f.old) for f in result.findings] == [("rolled-back", ID1)]
    assert _store(env).rollback() == ID1
    assert line.pointer == {"hd51": ROLLBACK_ID}


def test_an_approved_release_ends_the_hold_on_the_line(tmp_path, cli, line):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    _, result = _release(tmp_path, env, ID3, "1.2-r0")
    assert _approve(cli, env, ID3, result.fingerprint) == 0
    served = json.loads((line.root / "hd51" / ID3 / "line.json").read_text())
    assert served["rollback"] == ""


def test_an_approval_killed_while_it_ends_the_hold_is_settled_next(
        tmp_path, cli, line, monkeypatch, capsys):
    # The hold ends only once the approved generation is live; an approval
    # killed then leaves its record, and the next run ends the hold from it
    # before it is judged.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    _, result = _release(tmp_path, env, ID3, "1.2-r0")

    def killed(self):
        raise runner.RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr(FeedStore, "clear_rollback", killed)
    capsys.readouterr()
    assert _approve(cli, env, ID3, result.fingerprint) == 1
    assert capsys.readouterr().err == "SIGTERM erhalten, Lauf abgebrochen\n"
    monkeypatch.undo()
    line.install(monkeypatch)
    store = _store(env)
    assert store.released_generation() == ID3 and store.rollback() == ID1
    assert line.pointer == {"hd51": ID3} and store.pending().run == ID3
    status, again = _release(tmp_path, env, ID4, "1.2-r0")
    assert (status, again.findings) == ("unchanged", ())
    assert store.rollback() == "" and store.pending() is None
    assert _entry(env, ID3)["approved"] is True


def test_the_held_issue_of_a_rollback_has_no_empty_package(tmp_path):
    from tuxbox_release.feedguard import Finding, GuardResult
    result = GuardResult(
        findings=(Finding("rolled-back", "", ID1,
                          detail="Linie wurde zurueckgedreht"),),
        changes=(), kernel_digest="", removed=frozenset(), fingerprint=FP)
    body = runner._held_issue("hd51", ID3, result, packages=True)
    assert (f"    tuxbox-release approve --machine hd51 --run {ID3} "
            f"--fingerprint {FP}") in body.splitlines()
    assert (f"- `rolled-back`: `{ID1}` -> `-` (Linie wurde zurueckgedreht)"
            in body.splitlines())
    assert "``" not in body


# --- status --------------------------------------------------------------------

def _run_state(env: Path, build_id: str = ID3) -> BuildState:
    state = BuildState(_cfg(env).state_dir, build_id, mode="packages")
    state.start("preflight")
    state.finish("preflight", "ok")
    return state


def test_status_shows_a_held_machine_with_its_fingerprint(tmp_path, cli,
                                                          capsys):
    env = _env(tmp_path)
    state = _run_state(env)
    state.machine_result("hd51", "ok")
    state.update_machine("hd51", feed="held", generation=ID2, changes=1,
                         fingerprint=FP, findings=[])
    state.machine_result("hd60", "ok")
    state.update_machine("hd60", feed="released", generation=ID3, changes=2)

    assert cli.main(["status", "--env", str(env)]) == 0

    out = capsys.readouterr().out
    assert out.startswith(f"Lauf {ID3}\n  preflight  ok\n")
    assert (f"  hd51       ok, Feed held, Generation {ID2}, "
            f"Fingerabdruck {FP}\n") in out
    assert f"  hd60       ok, Feed released, Generation {ID3}\n" in out


def test_status_names_the_run_and_fingerprint_to_approve(tmp_path, cli,
                                                         line, capsys):
    env = _env(tmp_path)
    held = _held(tmp_path, env, b=False)
    capsys.readouterr()

    assert cli.main(["status", "--env", str(env)]) == 0

    out = capsys.readouterr().out
    assert out.startswith(f"Lauf {ID2}\n")
    assert (f"  hd51       ok, Feed held, Generation {ID1}, Fingerabdruck "
            f"{held.fingerprint}\n"
            f"             freigeben: tuxbox-release approve --machine hd51 "
            f"--run {ID2} --fingerprint {held.fingerprint}\n") in out


def test_status_says_when_a_hold_cannot_be_approved(tmp_path, cli, line,
                                                    capsys):
    env = _env(tmp_path)
    assert _run(tmp_path, env, ID1)[0] == "released"
    status, held = _release_packages(env, ID2, [
        {"name": "a", "version": "1.0-r0", "files": {"x": b"rebuilt"}},
        {"name": "b", "version": "1.0-r0"}])
    assert status == "held"
    assert [f.kind for f in held.findings] == ["same-version-changed"]
    capsys.readouterr()
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert (f"  hd51       ok, Feed held, Generation {ID1}, Fingerabdruck "
            f"{held.fingerprint}\n"
            f"             nicht freigebbar\n") in out
    assert "tuxbox-release approve" not in out
    assert "tuxbox-release renumber" not in out


def test_status_shows_what_each_feed_store_holds(tmp_path, cli, line,
                                                 capsys):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    (_store(env).root / "approved").write_text(f"{FP}\n")  # ignored
    _run_state(env)
    capsys.readouterr()

    assert cli.main(["status", "--env", str(env)]) == 0

    out = capsys.readouterr().out
    store_part = out[out.index("Feed-Linie 4.0\n"):]
    assert store_part == (f"Feed-Linie 4.0\n  hd51       Generation "
                          f"{ROLLBACK_ID}, zurueckgedreht auf {ID1}\n")


def test_status_names_an_unreadable_feed_store(tmp_path, cli, capsys):
    env = _env(tmp_path)
    _run_state(env)
    states = _store(env).root / "released.d"
    state = states / f"{ID1}.abcdefgh"
    (state / "released").mkdir(parents=True)
    (state / "released.json").write_text("[]")
    (states / "current").symlink_to(state.name)

    assert cli.main(["status", "--env", str(env)]) == 0

    out = capsys.readouterr().out
    assert "  hd51       Feed-Zustand " in out and "unlesbar" in out


def test_status_names_a_recorded_generation_as_such(tmp_path, cli, capsys):
    env = _env(tmp_path)
    state = _run_state(env)
    state.machine_result("hd51", "ok")
    state.update_machine("hd51", feed="failed", recorded_generation=ID3,
                         changes=0, error="Feed hd51: Umschalten "
                                         "fehlgeschlagen")
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert (f"  hd51       ok, Feed failed, aufgezeichnete Generation "
            f"{ID3}\n") in out


def test_status_shows_the_feed_stores_once_a_line_is_configured(tmp_path, cli,
                                                                capsys):
    env = _env(tmp_path, feed=False, TUXBOX_FEED_LINE="4.0")
    _run_state(env)
    _store(env).set_rollback(ID1)
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert out.endswith(f"Feed-Linie 4.0\n  hd51       Generation -, "
                        f"zurueckgedreht auf {ID1}\n")


def test_status_works_before_the_feed_settings_exist(tmp_path, cli, capsys):
    env = _env(tmp_path, feed=False)
    state = _run_state(env)
    state.machine_result("hd51", "ok")

    assert cli.main(["status", "--env", str(env)]) == 0

    assert capsys.readouterr().out == (f"Lauf {ID3}\n  preflight  ok\n"
                                       f"  hd51       ok\n")


def test_status_without_any_run(tmp_path, cli, capsys):
    env = _env(tmp_path)
    assert cli.main(["status", "--env", str(env)]) == 1
    assert capsys.readouterr().out == "noch kein Lauf\n"
