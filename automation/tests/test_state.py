import json
import pytest
from tuxbox_release.state import BuildState, new_build_id, acquire_lock, last_state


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
