import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from tuxbox_release import state as state_module
from tuxbox_release.state import (LOCK_ATTEMPTS, BuildState, LockHeld,
                                  acquire_lock, is_build_id, last_state,
                                  left_release_alone, new_build_id,
                                  release_gap, update_run)


def test_build_id_is_sortable_utc():
    build_id = new_build_id()
    assert len(build_id) == 16 and build_id.endswith("Z") and "T" in build_id


def test_phase_transitions_are_recorded(tmp_path):
    state = BuildState(tmp_path, "20260922T060000Z")
    state.start("build")
    state.finish("build", "ok", machines=3)
    data = state.read()
    assert data["phases"][-1]["phase"] == "build"
    assert data["phases"][-1]["status"] == "ok"
    assert data["phases"][-1]["machines"] == 3
    assert data["phases"][-1]["ended"] is not None


def _statuses(state: BuildState) -> list[tuple[str, str]]:
    return [(p["phase"], p["status"]) for p in state.read()["phases"]]


def test_finish_closes_the_newest_entry_with_the_status_asked_for(tmp_path):
    state = BuildState(tmp_path, "20260922T060000Z")
    for commit in ("c1", "c2"):
        state.start("update")
        state.finish("update", "restart", commit=commit)
    state.start("build")
    state.finish("update", "failed", was="restart", problem="p")
    assert _statuses(state) == [("update", "restart"), ("update", "failed"),
                                ("build", "running")]
    older, newest, _ = state.read()["phases"]
    assert (newest["commit"], newest["problem"]) == ("c2", "p")
    assert "problem" not in older


def test_finish_without_an_entry_of_that_status_appends_a_closed_one(
        tmp_path):
    state = BuildState(tmp_path, "20260922T060000Z")
    state.start("update")
    state.finish("update", "failed", was="restart", problem="p")
    assert _statuses(state) == [("update", "running"), ("update", "failed")]
    appended = state.read()["phases"][-1]
    assert appended["ended"] is not None and appended["problem"] == "p"


def test_finish_closes_the_running_entry_by_default(tmp_path):
    state = BuildState(tmp_path, "20260922T060000Z")
    state.start("update")
    state.finish("update", "restart")
    state.start("update")
    state.finish("update", "ok")
    assert _statuses(state) == [("update", "restart"), ("update", "ok")]


def test_machine_results_accumulate(tmp_path):
    state = BuildState(tmp_path, "20260922T060000Z")
    state.machine_result("hd51", "ok", image_version="4.0.35.486")
    state.machine_result("hd60", "failed", reason="do_compile")
    data = state.read()
    assert data["machines"]["hd51"]["status"] == "ok"
    assert data["machines"]["hd60"]["reason"] == "do_compile"


def test_last_state_points_at_newest_run(tmp_path):
    BuildState(tmp_path, "20260901T060000Z").finish("finish", "ok")
    BuildState(tmp_path, "20261001T060000Z").finish("finish", "ok")
    assert last_state(tmp_path)["build_id"] == "20261001T060000Z"


def test_lock_refuses_second_holder(tmp_path):
    with acquire_lock(tmp_path):
        with pytest.raises(RuntimeError, match="läuft bereits"):
            with acquire_lock(tmp_path):
                pass


def test_lock_is_released_after_exception(tmp_path):
    with pytest.raises(ZeroDivisionError):
        with acquire_lock(tmp_path):
            1 / 0
    with acquire_lock(tmp_path):
        pass


def test_fail_running_marks_the_phase_that_was_still_open(tmp_path):
    # The rehearsal on 2026-09-22 left "publish: running" behind forever
    # because nothing ever closed the phase after the exception.
    state = BuildState(tmp_path, "20260922T060000Z")
    state.start("publish")
    state.fail_running("gh release create failed: No commit found for SHA")
    entry = state.read()["phases"][-1]
    assert entry["phase"] == "publish"
    assert entry["status"] == "failed"
    assert entry["ended"] is not None
    assert "No commit found" in entry["error"]


def test_fail_running_leaves_a_finished_phase_alone(tmp_path):
    state = BuildState(tmp_path, "20260922T060000Z")
    state.start("publish")
    state.finish("publish", "ok")
    state.fail_running("boom")
    assert [p["status"] for p in state.read()["phases"]] == ["ok"]


def test_a_run_records_its_mode(tmp_path):
    assert BuildState(tmp_path, "20261101T060000Z").read()["mode"] == "image"
    state = BuildState(tmp_path, "20261102T060000Z", mode="packages")
    assert state.read()["mode"] == "packages"


def test_last_state_of_a_mode_skips_newer_runs_of_the_other(tmp_path):
    BuildState(tmp_path, "20261101T060000Z")
    BuildState(tmp_path, "20261102T060000Z", mode="packages")
    assert last_state(tmp_path, mode="image")["build_id"] == "20261101T060000Z"
    assert last_state(tmp_path, mode="packages")["build_id"] == "20261102T060000Z"
    assert last_state(tmp_path)["build_id"] == "20261102T060000Z"


def test_a_state_without_mode_counts_as_an_image_run(tmp_path):
    (tmp_path / "20261001T060000Z.json").write_text(
        json.dumps({"build_id": "20261001T060000Z", "phases": []}))
    BuildState(tmp_path, "20261102T060000Z", mode="packages")
    assert last_state(tmp_path, mode="image")["build_id"] == "20261001T060000Z"


def test_last_state_of_a_mode_that_never_ran_is_none(tmp_path):
    BuildState(tmp_path, "20261102T060000Z", mode="packages")
    assert last_state(tmp_path, mode="image") is None


def test_update_machine_adds_to_the_entry(tmp_path):
    state = BuildState(tmp_path, "20261101T060000Z")
    state.machine_result("hd51", "ok", image_version="4.0.35.501")
    state.update_machine("hd51", feed="released", changes=3)
    entry = state.read()["machines"]["hd51"]
    assert entry["status"] == "ok" and entry["image_version"] == "4.0.35.501"
    assert entry["feed"] == "released" and entry["changes"] == 3


def test_update_run_changes_one_machine_of_an_earlier_run(tmp_path,
                                                         monkeypatch):
    older = BuildState(tmp_path, "20261101T060000Z")
    older.machine_result("hd51", "ok")
    older.update_machine("hd51", feed="held", fingerprint="0123456789ab")
    older.machine_result("hd60", "ok")
    BuildState(tmp_path, "20261102T060000Z")
    last = (tmp_path / "last.json").read_bytes()
    renamed = []
    real = os.replace

    def replace(src, dst):
        renamed.append((Path(src).parent, Path(dst).name))
        real(src, dst)
    monkeypatch.setattr(state_module.os, "replace", replace)

    update_run(tmp_path, "20261101T060000Z", "hd51", feed="released",
               generation="20261101T060000Z", approved=True)

    entry = older.read()["machines"]["hd51"]
    assert entry == {**entry, "status": "ok", "fingerprint": "0123456789ab",
                     "feed": "released", "generation": "20261101T060000Z",
                     "approved": True}
    assert older.read()["machines"]["hd60"]["status"] == "ok"
    assert renamed == [(tmp_path, "20261101T060000Z.json")]
    assert (tmp_path / "last.json").read_bytes() == last
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "20261101T060000Z.json", "20261102T060000Z.json", "last.json"]


def test_update_run_of_a_missing_run_does_nothing(tmp_path):
    update_run(tmp_path, "20261101T060000Z", "hd51", feed="released")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("value, expected", [
    ("20261101T060000Z", True), ("20261101T060000", False),
    ("2026-11-01", False), ("../20261101T060000Z", False),
    ("20261101T060000Z\n", False), ("", False)])
def test_a_build_id_is_what_new_build_id_writes(value, expected):
    assert is_build_id(value) is expected
    assert is_build_id(new_build_id())


# --- the run lock between processes -------------------------------------------

HOLDER = """
import sys
sys.path.insert(0, {automation!r})
from tuxbox_release.state import acquire_lock
with acquire_lock({state_dir!r}):
    print("locked", flush=True)
    sys.stdin.readline()
"""


@pytest.fixture
def holder(tmp_path):
    """Another process that holds the lock until its stdin gets a line."""
    automation = str(Path(__file__).resolve().parent.parent)
    proc = subprocess.Popen(
        [sys.executable, "-c",
         HOLDER.format(automation=automation, state_dir=str(tmp_path))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline() == "locked\n"
    yield proc
    if proc.poll() is None:
        proc.stdin.close()
        proc.wait(timeout=30)


def _leave(proc) -> None:
    proc.stdin.write("\n")
    proc.stdin.flush()
    assert proc.wait(timeout=30) == 0


def test_a_refused_attempt_leaves_the_holders_file_and_pid(tmp_path, holder):
    lock = tmp_path / "run.lock"
    assert lock.read_text() == f"{holder.pid}\n"
    with pytest.raises(LockHeld, match=r"^Ein Build läuft bereits "
                                       r"\(Sperre: .*run\.lock\)$"):
        with acquire_lock(tmp_path):
            pass
    assert lock.read_text() == f"{holder.pid}\n"
    # The holder still holds it: a third attempt is refused as well.
    with pytest.raises(RuntimeError, match="läuft bereits"):
        with acquire_lock(tmp_path):
            pass
    assert lock.read_text() == f"{holder.pid}\n"
    _leave(holder)
    assert not lock.exists()


def test_a_leftover_lock_file_without_a_holder_is_taken_over(tmp_path):
    lock = tmp_path / "run.lock"
    lock.write_text("4242\n")
    with acquire_lock(tmp_path) as path:
        assert path == lock and lock.read_text() == f"{os.getpid()}\n"
    assert not lock.exists()


def test_the_holder_removes_the_file_before_it_unlocks(tmp_path, monkeypatch):
    lock = tmp_path / "run.lock"
    real = fcntl.flock
    seen = []

    def flock(handle, operation):
        if operation == fcntl.LOCK_UN:
            seen.append(lock.exists())
        return real(handle, operation)
    monkeypatch.setattr("tuxbox_release.state.fcntl.flock", flock)
    with acquire_lock(tmp_path):
        pass
    assert seen == [False]


def _replacing_flock(monkeypatch, lock: Path, times: int) -> list:
    """flock that puts a new file under the lock's name before locking."""
    real = fcntl.flock
    replaced = []

    def flock(handle, operation):
        if operation & fcntl.LOCK_EX and len(replaced) < times:
            lock.unlink()
            lock.write_text("")
            replaced.append(os.stat(lock).st_ino)
        return real(handle, operation)
    monkeypatch.setattr("tuxbox_release.state.fcntl.flock", flock)
    return replaced


def test_a_lock_file_replaced_before_locking_is_locked_again(tmp_path,
                                                             monkeypatch):
    lock = tmp_path / "run.lock"
    replaced = _replacing_flock(monkeypatch, lock, times=1)
    with acquire_lock(tmp_path):
        # The PID went into the file on disk, not into the replaced one.
        assert len(replaced) == 1
        assert os.stat(lock).st_ino == replaced[0]
        assert lock.read_text() == f"{os.getpid()}\n"
    assert not lock.exists()


def test_a_lock_file_that_keeps_being_replaced_is_given_up(tmp_path,
                                                           monkeypatch):
    lock = tmp_path / "run.lock"
    replaced = _replacing_flock(monkeypatch, lock, times=100)
    with pytest.raises(LockHeld, match="Sperre"):
        with acquire_lock(tmp_path):
            pass
    assert len(replaced) == LOCK_ATTEMPTS == 5


# --- what a run left open of its image release ---------------------------------

@pytest.mark.parametrize("phases, gap", [
    ([], "release"),
    ([("running", {})], "release"),
    ([("failed", {"error": "HTTP 408"})], "release"),
    ([("kept", {"release_lookup_failed": "HTTP 502"})], "release"),
    ([("kept", {"release_kept_for": ["hd60"]})], ""),
    ([("ok", {})], ""),
    ([("ok", {"archive_error": "No space left"})], "archive"),
    ([("failed", {"error": "HTTP 408"}), ("ok", {})], ""),
    ([("failed", {"error": "HTTP 408"}),
      ("ok", {"archive_error": "No space left"})], "archive"),
], ids=["not reached", "killed", "failed", "not asked", "left on purpose",
        "out", "not archived", "finished", "finished, not archived"])
def test_the_newest_publish_phase_says_what_is_open(tmp_path, phases, gap):
    state = BuildState(tmp_path, "20261001T060000Z")
    state.finish("build", "failed", error="kein Bezug zum Release")
    for status, extra in phases:
        state.finish("publish", status, was="none", **extra)
    state.finish("finish", "ok")
    assert release_gap(state.read()) == "", "nothing was prepared"
    state.set("release", {"tag": "v4.0.35.501-2026.10"})
    assert release_gap(state.read()) == gap
    assert state.read()["release"] == {"tag": "v4.0.35.501-2026.10"}


@pytest.mark.parametrize("phases, alone", [
    ([], False),
    ([("kept", {"release_kept_for": ["hd60"]})], True),
    ([("failed", {"error": "HTTP 408"}),
      ("kept", {"release_kept_for": ["hd60"]})], False),
    ([("kept", {"release_lookup_failed": "HTTP 502"})], False),
    ([("ok", {})], False),
], ids=["not reached", "left alone", "begun before", "not asked", "out"])
def test_a_run_that_only_left_a_published_release_alone(tmp_path, phases,
                                                        alone):
    state = BuildState(tmp_path, "20261001T060000Z")
    state.set("release", {"tag": "v4.0.35.501-2026.10"})
    for status, extra in phases:
        state.finish("publish", status, was="none", **extra)
    assert left_release_alone(state.read()) is alone


@pytest.mark.parametrize("extra, gap", [
    ({"error": "HTTP 408"}, "withdrawn"),
    ({"release_kept_for": ["hd60"]}, "")],
    ids=["open", "left on purpose"])
def test_a_rollback_withdraws_a_release_that_is_open(tmp_path, extra, gap):
    state = BuildState(tmp_path, "20261001T060000Z")
    state.set("release", {"tag": "v4.0.35.501-2026.10"})
    state.finish("publish", "failed", **extra)
    state.update_machine("hd60", generation="20261001T060000Z")
    state.update_machine("hd51", generation="20261001T060000Z",
                         rolled_back="20260901T060000Z")
    assert release_gap(state.read()) == gap
