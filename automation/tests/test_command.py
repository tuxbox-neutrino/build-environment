"""The operator's commands of tuxbox-release: run, status, approve, rollback."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from fakeline import FakeLine
from feedhelpers import make_feed
from tuxbox_release import runner
from tuxbox_release.config import load_config
from tuxbox_release.feedguard import fingerprint
from tuxbox_release.feedstore import FeedStore
from tuxbox_release.state import BuildState, acquire_lock

SCRIPT = Path(__file__).resolve().parent.parent / "tuxbox-release"
ID1, ID2 = "20261101T060000Z", "20261102T060000Z"
ROLLBACK_ID = "20261102T120000Z"
ID3, ID4, ID5 = "20261103T060000Z", "20261104T060000Z", "20261105T060000Z"
DAY = date(2026, 11, 1)
FP = "0123456789ab"
FEED_SETTINGS = {"TUXBOX_FEED_BASE_URL": "https://feed.example.org/ipk",
                 "TUXBOX_FEED_DEST": "feed-host:", "TUXBOX_FEED_LINE": "4.0",
                 "TUXBOX_PR_AUTHORITY": "a1"}


def _load_cli():
    loader = importlib.machinery.SourceFileLoader("tuxbox_release_cli",
                                                  str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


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


def _release(tmp_path: Path, env: Path, build_id: str, a: str):
    """Stage a two-package feed with package a at version a and release it."""
    source = make_feed(tmp_path / "staged" / build_id / "hd51",
                       {"all": [{"name": "a", "version": a},
                                {"name": "b", "version": "1.0-r0"}]})
    return runner.release_feed(_cfg(env), "hd51", build_id, source, DAY)


def _rollback(cli, env: Path, generation: str = ID1,
              machine: str = "hd51") -> int:
    return cli.main(["feed-rollback", "--env", str(env), "--machine", machine,
                     "--generation", generation])


def _approve(cli, env: Path, fp: str, machine: str = "hd51") -> int:
    return cli.main(["approve", "--env", str(env), "--machine", machine,
                     "--fingerprint", fp])


def _two_generations(tmp_path: Path, env: Path) -> None:
    assert _release(tmp_path, env, ID1, "1.0-r0")[0] == "released"
    assert _release(tmp_path, env, ID2, "1.1-r0")[0] == "released"


# --- the command line itself ---------------------------------------------------

def test_the_script_is_executable_and_lists_its_commands():
    assert os.access(SCRIPT, os.X_OK)
    result = subprocess.run([sys.executable, str(SCRIPT), "--help"],
                            capture_output=True, text=True, check=True)
    for command in ("run", "status", "deadman", "approve", "feed-rollback"):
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


# --- approve -------------------------------------------------------------------

@pytest.mark.parametrize("machine, fp", [
    ("hd52", FP),               # not configured
    ("hd51", FP[:11]),          # too short
    ("hd51", FP + "c"),         # too long
    ("hd51", FP[:11] + "g"),    # not hex
    ("hd51", ""),
])
def test_approve_refuses_bad_input_and_writes_nothing(tmp_path, cli, capsys,
                                                      machine, fp):
    env = _env(tmp_path)
    assert _approve(cli, env, fp, machine) == 2
    assert not (tmp_path / "work").exists()
    captured = capsys.readouterr()
    assert captured.err and not captured.out


def test_approve_writes_the_approval_without_secrets_or_lock(tmp_path, cli,
                                                             capsys):
    env = _env(tmp_path)
    cfg = _cfg(env)
    # The lock belongs to runs; an approval may be given while one runs.
    with acquire_lock(cfg.state_dir):
        assert _approve(cli, env, FP.upper()) == 0
    assert _store(env).approval() == FP
    assert capsys.readouterr().out == (
        "Freigabe fuer hd51 vermerkt; sie gilt fuer den naechsten Lauf mit "
        "genau diesen Befunden.\n")


def test_approve_refuses_an_incomplete_feed_configuration(tmp_path, cli,
                                                          capsys):
    env = _env(tmp_path, feed=False)
    assert _approve(cli, env, FP) == 1
    assert not (tmp_path / "work").exists()
    assert "TUXBOX_FEED_BASE_URL" in capsys.readouterr().err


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


def test_a_rollback_removes_a_stored_approval(tmp_path, cli, line):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    _store(env).set_approval(FP)
    assert _rollback(cli, env) == 0
    assert _store(env).approval() == ""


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
    assert _approve(cli, env, result.fingerprint) == 0
    status, _ = _release(tmp_path, env, ID4, "1.2-r0")
    assert status == "released" and line.pointer == {"hd51": ID4}
    store = _store(env)
    assert store.rollback() == "" and store.approval() == ""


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
    assert _approve(cli, env, result.fingerprint) == 0
    assert _release(tmp_path, env, ID4, "1.2-r0")[0] == "released"
    served = json.loads((line.root / "hd51" / ID4 / "line.json").read_text())
    assert served["rollback"] == ""


def test_an_approved_release_after_a_rollback_is_not_held_again(
        tmp_path, cli, line):
    # The approval and the hold are used up once the release is recorded,
    # even when the pointer switch behind the record fails.
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    _, result = _release(tmp_path, env, ID3, "1.2-r0")
    assert _approve(cli, env, result.fingerprint) == 0
    line.fail_switch.add("hd51")
    with pytest.raises(RuntimeError, match="Umschalten"):
        _release(tmp_path, env, ID4, "1.2-r0")
    line.fail_switch.clear()

    status, _ = _release(tmp_path, env, ID5, "1.2-r0")
    assert status == "released" and line.pointer == {"hd51": ID5}
    store = _store(env)
    assert store.rollback() == "" and store.approval() == ""


def test_the_held_issue_of_a_rollback_has_no_empty_package(tmp_path):
    from tuxbox_release.feedguard import Finding, GuardResult
    result = GuardResult(
        findings=(Finding("rolled-back", "", ID1,
                          detail="Linie wurde zurueckgedreht"),),
        changes=(), kernel_digest="", removed=frozenset(), fingerprint=FP)
    body = runner._held_issue("hd51", ID3, result)
    assert f"--fingerprint {FP}" in body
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


def test_status_shows_what_each_feed_store_holds(tmp_path, cli, line,
                                                 capsys):
    env = _env(tmp_path)
    _two_generations(tmp_path, env)
    assert _rollback(cli, env) == 0
    _store(env).set_approval(FP)
    _run_state(env)
    capsys.readouterr()

    assert cli.main(["status", "--env", str(env)]) == 0

    out = capsys.readouterr().out
    store_part = out[out.index("Feed-Linie 4.0\n"):]
    assert store_part == (f"Feed-Linie 4.0\n  hd51       Generation "
                          f"{ROLLBACK_ID}, Freigabe {FP}, zurueckgedreht auf "
                          f"{ID1}\n")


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
    _store(env).set_approval(FP)
    assert cli.main(["status", "--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert out.endswith(f"Feed-Linie 4.0\n  hd51       Generation -, "
                        f"Freigabe {FP}\n")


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
