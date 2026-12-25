import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from entryscript import SCRIPT, _load_cli
from fakegithub import FakeGitHub, FakeRelease
from fakeline import FakeLine
from feedhelpers import make_feed
from tuxbox_release import publish as publish_mod, retry
from tuxbox_release import runner as runner_module
from tuxbox_release.runner import (should_power_off, preflight, PHASES,
                                   MIN_FREE_GB, RunAborted,
                                   commit_is_published, run,
                                   finish_release,
                                   install_signal_handlers, release_feed,
                                   RESTARTED_ENV)
from tuxbox_release.build import container_name
from tuxbox_release.config import Config, Machine
from tuxbox_release.feedguard import fingerprint
from tuxbox_release.feedstore import FeedStore
from tuxbox_release.notify import (deadman_message, issue_fingerprint,
                                   mail_subject)
from tuxbox_release.publish import GhError, PublishedRelease, Release
from tuxbox_release.state import (BuildState, acquire_lock, last_state,
                                  release_gap)

#: The real update step; _prepared_config replaces it for most tests.
_REAL_UPDATE = runner_module._update
#: As often as a call to another host is made before it is given up.
ATTEMPTS = len(retry.PAUSES) + 1
#: The real reading of the automation's tree; _prepared_config replaces it
#: with one that never changes.
_REAL_TREE = runner_module._automation_tree
#: Tree ids of the directory automation in the fake checkout.
TREE_A, TREE_B = "a" * 40, "b" * 40


def make_config(tmp_path: Path) -> Config:
    return Config(
        work_root=tmp_path / "work", tmp_root=tmp_path / "ssd",
        archive_root=tmp_path / "archive", image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment", channel="release",
        mail_to="ops@example.org", token="secret",
    )


def test_phases_are_in_the_documented_order():
    # No separate "verify": deploy-info --require-images --require-manifest
    # and select_assets already refuse an incomplete build.
    assert PHASES == ("preflight", "update", "build", "collect", "publish", "finish")


def test_preflight_complains_about_missing_work_root(tmp_path):
    assert any("work_root" in p for p in preflight(make_config(tmp_path)))


def test_preflight_complains_about_a_missing_checkout(tmp_path):
    cfg = make_config(tmp_path)
    cfg.work_root.mkdir(parents=True)
    cfg.tmp_root.mkdir(parents=True)
    cfg.archive_root.mkdir(parents=True)
    assert any("build-environment" in p for p in preflight(cfg))


def test_preflight_is_silent_when_everything_is_in_place(tmp_path, monkeypatch):
    # Free space is patched: the test dirs live under /tmp, which is a
    # 16 GB tmpfs here and would trip the threshold for reasons that have
    # nothing to do with what this test checks.
    monkeypatch.setattr("tuxbox_release.runner.free_gb", lambda path: 500)
    cfg = make_config(tmp_path)
    (cfg.checkout / ".git").mkdir(parents=True)
    cfg.tmp_root.mkdir(parents=True)
    cfg.archive_root.mkdir(parents=True)
    assert preflight(cfg) == []


def test_preflight_refuses_to_start_without_space(tmp_path, monkeypatch):
    monkeypatch.setattr("tuxbox_release.runner.free_gb", lambda path: MIN_FREE_GB - 1)
    cfg = make_config(tmp_path)
    (cfg.checkout / ".git").mkdir(parents=True)
    cfg.tmp_root.mkdir(parents=True)
    cfg.archive_root.mkdir(parents=True)
    problems = preflight(cfg)
    assert problems and all("zu wenig Platz" in p for p in problems)


def test_free_space_threshold_is_stated_not_implied():
    assert MIN_FREE_GB >= 60


def test_a_real_run_powers_the_host_off():
    assert should_power_off(dry_run=False, keep_draft=False) is True


def test_a_dry_run_does_not_power_the_host_off():
    assert should_power_off(dry_run=True, keep_draft=False) is False


def test_a_rehearsal_does_not_power_the_host_off():
    # A rehearsal is run by hand, usually while someone is still working on
    # the host. Powering it off underneath them would be a rude surprise.
    assert should_power_off(dry_run=False, keep_draft=True) is False


# --- the commit has to exist on the remote before a release can point at it ---

def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=t@example.org",
                    *args], cwd=repo, check=True, capture_output=True)


def _checkout_with_remote(tmp_path: Path) -> Path:
    """A real clone with a real origin - git's own answer is the one that counts."""
    origin, work = tmp_path / "origin.git", tmp_path / "clone"
    subprocess.run(["git", "init", "--bare", "-b", "master", str(origin)],
                   check=True, capture_output=True)
    subprocess.run(["git", "clone", str(origin), str(work)],
                   check=True, capture_output=True)
    (work / "a.txt").write_text("1")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "erster")
    _git(work, "push", "origin", "master")
    return work


def _head(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


def test_a_pushed_commit_counts_as_published(tmp_path):
    work = _checkout_with_remote(tmp_path)
    assert commit_is_published(work, _head(work)) is True


def test_a_local_only_commit_does_not_count_as_published(tmp_path):
    # This is exactly what killed the rehearsal: HEAD was 92f3866, which
    # existed only on the build host, and GitHub answered
    # "No commit found for SHA".
    work = _checkout_with_remote(tmp_path)
    (work / "a.txt").write_text("2")
    _git(work, "commit", "-am", "nur lokal")
    assert commit_is_published(work, _head(work)) is False


# --- run() must survive a phase blowing up, and must not build in vain ---

def _prepared_config(tmp_path: Path, monkeypatch) -> Config:
    cfg = make_config(tmp_path)
    cfg = Config(**{**cfg.__dict__,
                    "feed_base_url": "https://feed.example.org/ipk",
                    "feed_dest": "feed-host:",
                    "feed_line": "4.0", "pr_authority": "a1"})
    (cfg.checkout / ".git").mkdir(parents=True)
    cfg.tmp_root.mkdir(parents=True)
    cfg.archive_root.mkdir(parents=True)
    monkeypatch.setattr("tuxbox_release.runner.free_gb", lambda path: 500)
    # No docker in tests: there is never a leftover container.
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        lambda cfg, machine: True)
    monkeypatch.setattr("tuxbox_release.runner._update",
                        lambda cfg, run_dir: "deadbeef")
    monkeypatch.setattr("tuxbox_release.runner._automation_tree",
                        lambda checkout: TREE_A)
    monkeypatch.setattr("tuxbox_release.runner.backup_pr_database",
                        lambda cfg, build_id: None)
    # No release exists yet unless a test says otherwise.
    monkeypatch.setattr("tuxbox_release.runner.lookup_release",
                        lambda cfg, tag: Release("missing"))
    monkeypatch.setattr("tuxbox_release.runner.published_releases",
                        lambda cfg: ([], ""))
    return cfg


def test_an_unpushed_commit_stops_the_run_before_the_build(tmp_path, monkeypatch):
    # Hours of build time for a release that GitHub will refuse anyway.
    cfg = _prepared_config(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.commit_is_published",
                        lambda checkout, commit: False)
    built = []
    monkeypatch.setattr("tuxbox_release.runner.build_machine",
                        lambda *a, **k: built.append(a) or 0)
    mails = []
    monkeypatch.setattr("tuxbox_release.runner.send_mail",
                        lambda cfg, subject, body: mails.append((subject, body)))

    code = run(cfg, date(2026, 10, 1))

    assert code == 1
    assert built == [], "the build started although the commit is unpublished"
    assert mails and "deadbeef" in mails[0][1]


def test_a_failing_phase_is_recorded_as_failed_and_mailed(tmp_path, monkeypatch):
    # The rehearsal died in publish; the state file claimed "running" for
    # the next 22 hours and nobody was told.
    cfg = _prepared_config(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.publish",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("gh release create failed: nope")))
    mails = []
    monkeypatch.setattr("tuxbox_release.runner.send_mail",
                        lambda cfg, subject, body: mails.append((subject, body)))

    code = run(cfg, date(2026, 10, 1), dry_run=True)

    assert code == 1
    phases = {p["phase"]: p for p in last_state(cfg.state_dir)["phases"]}
    assert phases["publish"]["status"] == "failed"
    assert "nope" in phases["publish"]["error"]
    assert mails, "the run died silently"


def test_a_failing_phase_leaves_the_traceback_on_disk(tmp_path, monkeypatch):
    # /tmp is a tmpfs here, so a traceback that only goes to the console
    # is gone after the next reboot - which is how the first evidence was lost.
    cfg = _prepared_config(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.publish",
                        lambda *a, **k: (_ for _ in ()).throw(
                            RuntimeError("gh release create failed: nope")))
    monkeypatch.setattr("tuxbox_release.runner.send_mail",
                        lambda cfg, subject, body: None)

    run(cfg, date(2026, 10, 1), dry_run=True)

    logs = list(cfg.runs_dir.glob("*/error.log"))
    assert logs, "no traceback was kept"
    assert "RuntimeError" in logs[0].read_text(encoding="utf-8")


# --- SIGTERM must not leave the lock behind -------------------------------
# These run in a child process on purpose: sending the signal to the test
# process would take pytest down whenever the handler is missing - precisely
# the case the suite has to survive and report on.

SIGTERM_CHILD = """
import os, signal, sys
sys.path.insert(0, {automation!r})
from tuxbox_release.runner import install_signal_handlers
from tuxbox_release.state import acquire_lock

install_signal_handlers()
try:
    with acquire_lock({state_dir!r}):
        os.kill(os.getpid(), signal.SIGTERM)
except RuntimeError as exc:
    print("RAISED:" + str(exc))
"""


def _run_child(tmp_path: Path) -> subprocess.CompletedProcess:
    automation = str(Path(__file__).resolve().parent.parent)
    script = SIGTERM_CHILD.format(automation=automation, state_dir=str(tmp_path))
    return subprocess.run([sys.executable, "-c", script],
                          capture_output=True, text=True, timeout=30)


def test_sigterm_is_turned_into_an_exception(tmp_path):
    result = _run_child(tmp_path)
    assert "RAISED:" in result.stdout and "SIGTERM" in result.stdout, \
        f"signal killed the process instead of raising: {result!r}"


def test_the_lock_is_released_when_sigterm_arrives(tmp_path):
    # The point of the exercise: a run stopped with systemctl must not leave
    # run.lock behind. It did on 2026-09-23, and idle-poweroff-check then
    # refused to ever power the host off again.
    _run_child(tmp_path)
    assert not (tmp_path / "run.lock").exists(), "run.lock survived the signal"


# --- what a run puts into the release --------------------------------------

def _publishing_run(tmp_path: Path, monkeypatch) -> dict:
    """A rehearsal through every phase with the outside world stubbed out."""
    return _publishing_run_with(_prepared_config(tmp_path, monkeypatch),
                                tmp_path, monkeypatch)


def _publishing_run_with(cfg: Config, tmp_path: Path, monkeypatch) -> dict:
    from tuxbox_release.collect import MachineArtifacts
    out = tmp_path / "out"
    out.mkdir()
    image = out / "tuxbox-image-hd51_multi.zip"
    image.write_bytes(b"image")
    report = out / "build-log-scan-hd51.md"
    report.write_text("# Build Log Scan\n")
    deploy = make_feed(tmp_path / "deploy" / "ipk",
                       {"all": [{"name": "a", "version": "1"}]}) / "all"

    monkeypatch.setattr("tuxbox_release.runner.SHUTDOWN_MARKER",
                        tmp_path / "shutdown")
    monkeypatch.setattr("tuxbox_release.runner.commit_is_published",
                        lambda checkout, commit: True)
    monkeypatch.setattr("tuxbox_release.runner.build_machine",
                        lambda *a, **k: 0)
    monkeypatch.setattr("tuxbox_release.runner.cleanup_tmpdir",
                        lambda *a, **k: None)

    def fake_collect(cfg, machine, dest):
        dest.mkdir(parents=True, exist_ok=True)
        return MachineArtifacts(machine="hd51", image_version="4.0.35.501",
                                assets=[image],
                                manifest={"git_hash": "deadbee", "machine": "hd51"},
                                deploy_ipk=deploy.parent)
    monkeypatch.setattr("tuxbox_release.runner.collect_machine", fake_collect)
    monkeypatch.setattr("tuxbox_release.runner.verify_image_feed",
                        lambda *a: None)
    monkeypatch.setattr("tuxbox_release.runner.verify_image_update",
                        lambda *a: None)
    monkeypatch.setattr("tuxbox_release.runner.verify_feed_secret",
                        lambda *a: None)
    monkeypatch.setattr("tuxbox_release.runner.local_service_key",
                        lambda cfg: None)
    monkeypatch.setattr("tuxbox_release.runner.release_feed",
                        lambda *a: ("released", None))
    monkeypatch.setattr("tuxbox_release.runner.scan_build_log",
                        lambda cfg, machine, dest: (report, 0))
    monkeypatch.setattr("tuxbox_release.runner.fetch_appimage",
                        lambda repo, token: None)
    monkeypatch.setattr("tuxbox_release.runner.send_mail",
                        lambda cfg, subject, body: None)
    published = {}

    def fake_publish(cfg, tag, notes, assets, commit, **kw):
        published.update(notes=notes, assets=assets, commit=commit)
        return "https://github.invalid/release"
    monkeypatch.setattr("tuxbox_release.runner.publish", fake_publish)

    code = run(cfg, date(2026, 10, 1), keep_draft=True)
    errors = [e.read_text() for e in cfg.runs_dir.glob("*/error.log")]
    assert code == 0, errors
    return published


def test_the_log_scan_report_stays_off_the_release(tmp_path, monkeypatch):
    # An internal diagnostic, not something to download next to an image.
    published = _publishing_run(tmp_path, monkeypatch)
    names = [a.name for a in published["assets"]]
    assert not any(n.startswith("build-log-scan") for n in names), names
    sums = next(a for a in published["assets"] if a.name == "SHA256SUMS")
    assert "build-log-scan" not in sums.read_text(encoding="utf-8")
    assert "build-log-scan" not in published["notes"]


def test_the_notes_link_the_commit_that_was_built(tmp_path, monkeypatch):
    published = _publishing_run(tmp_path, monkeypatch)
    assert ("https://github.com/tuxbox-neutrino/build-environment/tree/deadbeef"
            in published["notes"])


def test_the_notes_count_package_changes_per_section(tmp_path, monkeypatch):
    from tuxbox_release.collect import MachineArtifacts
    from tuxbox_release.notes import write_package_list, write_package_sections
    cfg = _prepared_config(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner._release_feeds",
                        lambda *a: {"hd51": ("released", None)})
    previous = cfg.archive_root / "20261022T095021Z"
    previous.mkdir(parents=True)
    write_package_list({"neutrino": "1", "gone": "1"}, previous, "hd51")
    write_package_sections({"gone": "x11"}, previous, "hd51")
    published_image = "tuxbox-image-hd51-4.0.35.500-20261022095021_multi.zip"
    (previous / published_image).write_bytes(b"image")
    monkeypatch.setattr(
        "tuxbox_release.runner.published_releases",
        lambda cfg: ([PublishedRelease("v4.0.35.500-2026.10", "2026-10-22",
                                       "https://github.invalid/500",
                                       (published_image,))], ""))
    manifest = tmp_path / "img.tuxbox.manifest"
    manifest.write_text("neutrino cortexa15hf 2\nnewbie all 1\n")
    image = tmp_path / "tuxbox-image-hd51_multi.zip"
    image.write_bytes(b"image")

    monkeypatch.setattr("tuxbox_release.runner.SHUTDOWN_MARKER", tmp_path / "shutdown")
    monkeypatch.setattr("tuxbox_release.runner.commit_is_published", lambda c, h: True)
    monkeypatch.setattr("tuxbox_release.runner.build_machine", lambda *a, **k: 0)
    monkeypatch.setattr("tuxbox_release.runner.cleanup_tmpdir", lambda *a, **k: None)
    monkeypatch.setattr("tuxbox_release.runner.scan_build_log",
                        lambda cfg, machine, dest: (None, 0))
    monkeypatch.setattr("tuxbox_release.runner.fetch_appimage", lambda r, t: None)
    monkeypatch.setattr("tuxbox_release.runner.send_mail", lambda c, s, b: None)
    monkeypatch.setattr("tuxbox_release.runner.archive_release", lambda *a: None)

    def fake_collect(cfg, machine, dest):
        dest.mkdir(parents=True, exist_ok=True)
        return MachineArtifacts(
            machine="hd51", image_version="4.0.35.501", assets=[image],
            manifest={"git_hash": "deadbee", "machine": "hd51"},
            package_manifest=manifest,
            package_sections={"neutrino": "libs", "newbie": "neutrino-plugin"})
    monkeypatch.setattr("tuxbox_release.runner.collect_machine", fake_collect)
    published = {}
    monkeypatch.setattr("tuxbox_release.runner.publish",
                        lambda cfg, tag, notes, assets, commit, **kw:
                        published.update(notes=notes) or "https://github.invalid")

    assert run(cfg, date(2026, 11, 1), keep_draft=True) == 0
    notes = published["notes"]
    assert "| hd51 | 1 | 1 | 1 | libs 1 · neutrino-plugin 1 · x11 1 |" in notes, \
        "the removed package lost its section"
    sections = next(cfg.artifacts_dir.glob("*/images/sections-hd51.txt"))
    assert "newbie\tneutrino-plugin" in sections.read_text(encoding="utf-8")


def test_the_notes_link_downloads_in_the_release_repo(tmp_path, monkeypatch):
    cfg = _prepared_config(tmp_path, monkeypatch)
    cfg = Config(**{**cfg.__dict__, "release_repo": "tuxbox-neutrino/images",
                    "machines": (Machine("hd51", "mutant51", "Mut@nt HD51"),)})
    published = _publishing_run_with(cfg, tmp_path, monkeypatch)
    assert ("| Mut@nt HD51 | [multi.zip](https://github.com/tuxbox-neutrino/images/"
            "releases/download/v4.0.35.501-2026.10/tuxbox-image-hd51_multi.zip)"
            in published["notes"])


def test_a_run_keeps_what_it_took_from_the_mirror(tmp_path, monkeypatch):
    # Otherwise next month's run depends on the mirror host being switched on.
    kept = []
    monkeypatch.setattr("tuxbox_release.runner.keep_mirrored_objects",
                        lambda cfg: kept.append(cfg) or (3, 0))
    _publishing_run(tmp_path, monkeypatch)
    assert len(kept) == 1


# --- the package feed: one release per machine --------------------------------

ID1, ID2, ID3 = "20261101T060000Z", "20261102T060000Z", "20261103T060000Z"
ID4, ID5 = "20261104T060000Z", "20261105T060000Z"
KERNEL = "kernel-image-4.10.12"


def _spec(a: str = "1.0-r0", b: str | None = "1.0-r0",
          extra: list[dict] | None = None) -> dict:
    """A small feed: two plain packages and a kernel image."""
    plain = [{"name": "a", "version": a}]
    if b:
        plain.append({"name": "b", "version": b})
    return {"all": plain + (extra or []),
            "hd51": [{"name": KERNEL, "version": "4.10.12-r0",
                      "files": {"boot/zImage-4.10.12": b"kernel"}}]}


def _line_config(tmp_path: Path, machines=("hd51",)) -> Config:
    cfg = make_config(tmp_path)
    return Config(**{**cfg.__dict__,
                     "machines": tuple(Machine(m, m) for m in machines),
                     "feed_base_url": "https://feed.example.org/ipk",
                     "feed_dest": "feed-host:", "feed_line": "4.0",
                     "pr_authority": "a1"})


@pytest.fixture
def line(tmp_path, monkeypatch) -> FakeLine:
    fake = FakeLine(tmp_path / "server")
    fake.install(monkeypatch)
    return fake


def _tree(tmp_path: Path, build_id: str) -> Path:
    """Where the run build_id stages, and keeps, the feed of hd51."""
    return _line_config(tmp_path).artifacts_dir / build_id / "feed" / "hd51"


def _release(tmp_path: Path, build_id: str, spec: dict):
    """Stage spec as a fresh tree, as a run does, release it for hd51 and
    record the feed status in the run's state."""
    cfg = _line_config(tmp_path)
    source = make_feed(_tree(tmp_path, build_id), spec)
    status, result = release_feed(cfg, "hd51", build_id, source,
                                  date(2026, 11, 1))
    BuildState(cfg.state_dir, build_id, mode="packages").update_machine(
        "hd51", feed=status)
    return (status, result), source


def _approve(tmp_path: Path, build_id: str, fp: str) -> None:
    """Release the held tree of the run build_id, as approve does."""
    runner_module.release_held(_line_config(tmp_path), "hd51", build_id, fp,
                               date(2026, 11, 1))


def _files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


def _store(tmp_path: Path) -> FeedStore:
    return FeedStore(_line_config(tmp_path).feed_state_dir / "hd51")


def _snapshot(store: FeedStore) -> tuple:
    return (store.load_highwater(), store.kernel_baseline(),
            store.released_generation(), store.rollback())


def test_a_first_release_records_table_baseline_and_generation(tmp_path, line):
    (status, result), source = _release(tmp_path, ID1, _spec())
    store = _store(tmp_path)
    assert status == "released"
    assert store.released_generation() == ID1
    table = store.load_highwater()
    assert set(table) == {"a", "b", KERNEL}
    assert table["a"]["version"] == "1.0-r0"
    assert result.kernel_digest and store.kernel_baseline() == result.kernel_digest
    assert json.loads((source / "highwater.json").read_text()) == table
    assert line.uploads == [("hd51", ID1, "")]
    assert line.pointer == {"hd51": ID1}


def test_old_index_copies_are_pruned_after_a_record(tmp_path, line,
                                                     monkeypatch):
    pruned = []
    monkeypatch.setattr(FeedStore, "prune_generations",
                        lambda self, keep=30: pruned.append(
                            self.released_generation()))
    _release(tmp_path, ID1, _spec())
    assert pruned == [ID1]


def test_the_same_feed_again_is_unchanged_and_uploads_nothing(tmp_path, line):
    _release(tmp_path, ID1, _spec())
    (status, result), _ = _release(tmp_path, ID2, _spec())
    assert status == "unchanged" and result.changes == ()
    assert len(line.uploads) == 1
    assert _store(tmp_path).released_generation() == ID1


def test_a_version_going_backwards_is_held(tmp_path, line):
    _release(tmp_path, ID1, _spec())
    before = _snapshot(_store(tmp_path))
    (status, result), _ = _release(tmp_path, ID2, _spec(a="0.9-r0"))
    assert status == "held"
    assert [f.kind for f in result.findings] == ["backwards"]
    assert len(line.uploads) == 1 and line.pointer == {"hd51": ID1}
    assert _snapshot(_store(tmp_path)) == before


def test_a_vanished_package_is_released_once_approved(tmp_path, line):
    _release(tmp_path, ID1, _spec())
    (status, result), _ = _release(tmp_path, ID2, _spec(b=None))
    assert status == "held"
    assert [(f.kind, f.package) for f in result.findings] == [("vanished", "b")]
    assert result.fingerprint == fingerprint(result.findings, ID1)

    _approve(tmp_path, ID2, result.fingerprint)
    store = _store(tmp_path)
    assert store.released_generation() == ID2
    assert store.load_highwater()["b"]["gone"] is True
    assert line.pointer == {"hd51": ID2}
    (status, _), _ = _release(tmp_path, ID3, _spec(b=None))
    assert status == "unchanged"


def test_the_companions_of_a_removed_package_are_marked_gone(tmp_path, line):
    from tuxbox_release.feedguard import META_PACKAGE, REMOVAL_LIST
    # One recipe splits all three; the released index names it for each.
    tools = [{"name": name, "version": "1.0-r0", "oe": "exfat-utils"}
             for name in ("exfat-utils", "exfat-utils-dbg",
                          "exfat-utils-dev")]
    _release(tmp_path, ID1, _spec(extra=tools))
    meta = {"name": META_PACKAGE, "version": "1.0-r0",
            "files": {REMOVAL_LIST: b"exfat-utils\n"}}
    (status, result), _ = _release(tmp_path, ID2, _spec(extra=[meta]))
    assert status == "released" and result.findings == ()
    table = _store(tmp_path).load_highwater()
    for name in ("exfat-utils", "exfat-utils-dbg", "exfat-utils-dev"):
        assert table[name]["gone"] is True, name
    assert "gone" not in table["a"]
    served = json.loads((line.served("hd51") / "highwater.json").read_text())
    assert served == table


def test_a_companion_is_judged_by_what_the_line_serves(tmp_path, line):
    # ID2 is recorded but never served: its tree in the store says that
    # exfat-utils-dev comes from exfat-utils, the line still says it does
    # not.
    from tuxbox_release.feedguard import META_PACKAGE, REMOVAL_LIST

    def tools(dev: str, recipe: str) -> list[dict]:
        return [{"name": "exfat-utils", "version": "1.0-r0",
                 "oe": "exfat-utils"},
                {"name": "exfat-utils-dev", "version": dev, "oe": recipe}]
    _release(tmp_path, ID1, _spec(extra=tools("1.0-r0", "exfat-headers")))
    line.fail_switch.add("hd51")
    with pytest.raises(RuntimeError, match="Umschalten"):
        _release(tmp_path, ID2, _spec(extra=tools("1.1-r0", "exfat-utils")))
    line.fail_switch.clear()
    assert _store(tmp_path).released_generation() == ID2
    assert line.pointer == {"hd51": ID1}

    meta = {"name": META_PACKAGE, "version": "1.0-r0",
            "files": {REMOVAL_LIST: b"exfat-utils\n"}}
    (status, result), _ = _release(tmp_path, ID3, _spec(extra=[meta]))
    assert status == "held"
    assert [(f.kind, f.package) for f in result.findings] == [
        ("vanished", "exfat-utils-dev")]
    assert result.removed == frozenset({"exfat-utils"})


def test_an_approval_whose_upload_failed_can_be_given_again(tmp_path, line):
    # The held tree stays as it was built; the next attempt judges it again.
    _release(tmp_path, ID1, _spec())
    (_, held), _ = _release(tmp_path, ID2, _spec(b=None))
    kept = _files(_tree(tmp_path, ID2))
    line.fail_upload.add("hd51")
    with pytest.raises(RuntimeError, match="Feed-Upload"):
        _approve(tmp_path, ID2, held.fingerprint)
    assert _files(_tree(tmp_path, ID2)) == kept
    assert sorted(p.name for p in _tree(tmp_path, ID2).parent.iterdir()) == [
        "hd51"]
    assert _store(tmp_path).released_generation() == ID1
    line.fail_upload.clear()
    _approve(tmp_path, ID2, held.fingerprint)
    assert line.pointer == {"hd51": ID2}
    assert not _tree(tmp_path, ID2).parent.exists()


def test_the_fingerprint_base_is_the_served_generation_of_a_lost_store(
        tmp_path, line):
    _release(tmp_path, ID1, _spec())
    shutil.rmtree(_line_config(tmp_path).feed_state_dir)
    (status, result), _ = _release(tmp_path, ID2, _spec(b=None))
    assert status == "held"
    assert [(f.kind, f.package) for f in result.findings] == [("vanished", "b")]
    assert result.fingerprint == fingerprint(result.findings, ID1)
    assert result.fingerprint != fingerprint(result.findings, "")


def test_an_approval_killed_before_its_table_is_settled_by_the_next_run(
        tmp_path, line, monkeypatch):
    # The line serves the approved generation, the table with the gone
    # mark is not saved: the approval stays recorded, and the next run
    # saves its table before it is judged.
    _release(tmp_path, ID1, _spec())
    (_, held), _ = _release(tmp_path, ID2, _spec(b=None))
    record, save = FeedStore.record, FeedStore.save_highwater
    recorded = []

    def recording(self, *args, **kwargs):
        record(self, *args, **kwargs)
        recorded.append(True)

    def killed(self, table):
        if recorded:
            raise runner_module.RunAborted("SIGTERM erhalten, Lauf "
                                           "abgebrochen")
        save(self, table)
    monkeypatch.setattr(FeedStore, "record", recording)
    monkeypatch.setattr(FeedStore, "save_highwater", killed)
    with pytest.raises(runner_module.RunAborted):
        _approve(tmp_path, ID2, held.fingerprint)
    monkeypatch.undo()
    line.install(monkeypatch)

    store = _store(tmp_path)
    assert store.released_generation() == ID2
    assert line.pointer == {"hd51": ID2}
    assert "gone" not in store.load_highwater()["b"]
    assert store.pending().run == ID2
    (status, result), _ = _release(tmp_path, ID3, _spec(b=None))
    assert (status, result.findings) == ("unchanged", ())
    assert store.load_highwater()["b"]["gone"] is True
    assert store.pending() is None
    assert line.pointer == {"hd51": ID2}


def test_a_failed_switch_keeps_the_record_and_the_next_run_links_to_it(
        tmp_path, line, monkeypatch):
    line.fail_switch.add("hd51")
    with pytest.raises(RuntimeError, match="Umschalten"):
        _release(tmp_path, ID1, _spec())
    assert _store(tmp_path).released_generation() == ID1
    assert line.pointer == {}

    # The next upload goes through the real rsync command line.
    from tuxbox_release import feedpublish
    commands = []
    monkeypatch.setattr(feedpublish.subprocess, "run",
                        lambda cmd, **kw: commands.append(cmd) or
                        subprocess.CompletedProcess(cmd, 0, "", ""))

    def upload(cfg, machine, build_id, source, previous):
        feedpublish.upload_generation(cfg, machine, build_id, source, previous)
        line.upload_generation(cfg, machine, build_id, source, previous)
    monkeypatch.setattr("tuxbox_release.runner.upload_generation", upload)
    line.fail_switch.clear()

    (status, _), _ = _release(tmp_path, ID2, _spec())
    assert status == "released"
    assert line.uploads[-1] == ("hd51", ID2, ID1)
    assert f"--link-dest=/4.0/.gen/hd51/{ID1}/" in commands[-1]
    assert line.pointer == {"hd51": ID2}


def _real_upload_command(line: FakeLine, monkeypatch) -> list:
    """Let uploads build the real rsync command line; return what ran."""
    from tuxbox_release import feedpublish
    commands = []
    monkeypatch.setattr(feedpublish.subprocess, "run",
                        lambda cmd, **kw: commands.append(cmd) or
                        subprocess.CompletedProcess(cmd, 0, "", ""))

    def upload(cfg, machine, build_id, source, previous):
        feedpublish.upload_generation(cfg, machine, build_id, source, previous)
        line.upload_generation(cfg, machine, build_id, source, previous)
    monkeypatch.setattr("tuxbox_release.runner.upload_generation", upload)
    return commands


def test_after_a_lost_store_the_upload_links_to_the_served_generation(
        tmp_path, line, monkeypatch):
    _release(tmp_path, ID1, _spec())
    shutil.rmtree(_line_config(tmp_path).feed_state_dir)
    commands = _real_upload_command(line, monkeypatch)
    (status, _), _ = _release(tmp_path, ID2, _spec(a="1.1-r0"))
    assert status == "released"
    assert line.uploads[-1] == ("hd51", ID2, ID1)
    assert f"--link-dest=/4.0/.gen/hd51/{ID1}/" in commands[-1]


def test_a_build_id_older_than_the_store_s_generation_is_refused(tmp_path,
                                                                 line):
    _release(tmp_path, ID2, _spec())
    with pytest.raises(RuntimeError, match=(
            f"^Generation {ID1} ist nicht neuer als {ID2} \\(Uhr des Hosts "
            f"pruefen\\)$")):
        _release(tmp_path, ID1, _spec(a="1.1-r0"))
    assert len(line.uploads) == 1


def test_a_build_id_older_than_a_kept_generation_is_refused(tmp_path, line):
    _release(tmp_path, ID1, _spec())
    store = _store(tmp_path)
    shutil.copytree(store.generation_indexes(ID1),
                    store.root / "generations" / ID3)
    with pytest.raises(RuntimeError, match=f"nicht neuer als {ID3}"):
        _release(tmp_path, ID2, _spec(a="1.1-r0"))
    assert len(line.uploads) == 1


def test_a_build_id_older_than_the_served_generation_is_refused(tmp_path,
                                                                line):
    _release(tmp_path, ID2, _spec())
    shutil.rmtree(_line_config(tmp_path).feed_state_dir)
    with pytest.raises(RuntimeError, match=f"^Generation {ID1} ist nicht "
                                           f"neuer als {ID2} "):
        _release(tmp_path, ID1, _spec(a="1.1-r0"))
    assert len(line.uploads) == 1


def test_a_generation_the_server_already_has_is_never_uploaded(tmp_path,
                                                               line):
    _release(tmp_path, ID1, _spec())
    left = line.root / "hd51" / ID2 / "all"  # an earlier attempt's index
    left.mkdir(parents=True)
    (left / "Packages.gz").write_bytes(b"index")
    with pytest.raises(RuntimeError, match=(
            f"^Generation {ID2} gibt es auf dem Server schon$")):
        _release(tmp_path, ID2, _spec(a="1.1-r0"))
    assert len(line.uploads) == 1 and line.pointer == {"hd51": ID1}


def test_a_generation_with_only_package_files_is_uploaded_again(tmp_path,
                                                                line):
    _release(tmp_path, ID1, _spec())
    left = line.root / "hd51" / ID2 / "all"
    left.mkdir(parents=True)
    (left / "a_1.1-r0_all.ipk").write_bytes(b"part of a stopped upload")
    assert _release(tmp_path, ID2, _spec(a="1.1-r0"))[0][0] == "released"
    assert line.pointer == {"hd51": ID2}


def test_a_switch_that_happened_despite_its_error_is_released(tmp_path, line):
    line.lost_switch_reply.add("hd51")
    (status, _), _ = _release(tmp_path, ID1, _spec())
    assert status == "released" and line.pointer == {"hd51": ID1}
    assert _store(tmp_path).released_generation() == ID1


def test_an_approved_release_with_a_failed_switch_is_asked_for_again(
        tmp_path, line):
    # The approval did not go live: the next run is judged as if it had
    # not been given, though the store keeps the recorded generation.
    _release(tmp_path, ID1, _spec())
    (_, result), _ = _release(tmp_path, ID2, _spec(b=None))
    line.fail_switch.add("hd51")
    with pytest.raises(RuntimeError, match="Umschalten"):
        _approve(tmp_path, ID2, result.fingerprint)
    line.fail_switch.clear()
    assert _store(tmp_path).released_generation() == ID2
    assert "gone" not in _store(tmp_path).load_highwater()["b"]
    (status, again), _ = _release(tmp_path, ID3, _spec(b=None))
    assert status == "held"
    assert [(f.kind, f.package) for f in again.findings] == [("vanished", "b")]
    assert line.pointer == {"hd51": ID1}


def test_a_repeated_approval_takes_the_kernel_baseline_it_recorded(
        tmp_path, line):
    _release(tmp_path, ID1, _spec())
    (_, held), _ = _release(tmp_path, ID2, _spec(b=None))
    line.fail_switch.add("hd51")
    with pytest.raises(RuntimeError, match="Umschalten"):
        _approve(tmp_path, ID2, held.fingerprint)
    line.fail_switch.clear()
    store = _store(tmp_path)
    baseline = store.kernel_baseline()
    assert baseline
    (store.root / "kernel.sha256").unlink()

    _approve(tmp_path, ID2, held.fingerprint)

    assert line.pointer == {"hd51": ID2}
    served = json.loads((line.served("hd51") / "line.json").read_text())
    assert served["kernel_baseline"] == baseline
    assert store.kernel_baseline() == baseline


LOCAL_KEY = b"LocalKey0123456789"


def _keyed(version: str, key: bytes = LOCAL_KEY) -> dict:
    """neutrino in version, its binary holding key (b"" for none)."""
    return {"name": "neutrino", "version": version,
            "files": {"./usr/bin/neutrino": b"ELF" + key + b"\0"}}


def _release_with_key(tmp_path: Path, build_id: str, spec: dict):
    cfg = _line_config(tmp_path)
    source = make_feed(_tree(tmp_path, build_id), spec)
    return release_feed(cfg, "hd51", build_id, source, date(2026, 11, 1),
                        LOCAL_KEY)


def test_a_superseded_package_with_the_key_is_not_served_again(tmp_path,
                                                              line):
    # Released before the key was checked; its successor is clean.
    _release(tmp_path, ID1, _spec(extra=[_keyed("1.0-r0")]))
    status, _ = _release_with_key(tmp_path, ID2,
                                  _spec(a="1.1-r0", extra=[_keyed("1.1-r0", b"")]))
    assert status == "released"
    served = line.served("hd51") / "all"
    assert (served / "a_1.0-r0_all.ipk").is_file(), "other leftovers stay"
    assert not (served / "neutrino_1.0-r0_all.ipk").exists()
    status, _ = _release_with_key(tmp_path, ID3,
                                  _spec(a="1.2-r0", extra=[_keyed("1.1-r0", b"")]))
    assert status == "released"
    assert not (line.served("hd51") / "all" / "neutrino_1.0-r0_all.ipk").exists()


def test_a_rollback_to_a_generation_with_the_key_is_refused(tmp_path, line,
                                                            monkeypatch):
    # Both released before the key was checked, so the store still holds
    # the old package for a rollback.
    _release(tmp_path, ID1, _spec(extra=[_keyed("1.0-r0")]))
    _release(tmp_path, ID2, _spec(extra=[_keyed("1.1-r0", b"")]))
    monkeypatch.setattr("tuxbox_release.runner.local_service_key",
                        lambda cfg: LOCAL_KEY)
    with pytest.raises(RuntimeError, match="Schluessel"):
        runner_module.rollback_feed(_line_config(tmp_path), "hd51", ID1,
                                    date(2026, 11, 2))
    assert line.pointer == {"hd51": ID2}
    assert _store(tmp_path).rollback() == ""


def test_a_repeated_approval_checks_the_key_first(tmp_path, line,
                                                  monkeypatch):
    # The first attempt ran before the key was checked and carried the
    # superseded keyed package into its generation; the kept tree is clean.
    _release(tmp_path, ID1, _spec(extra=[_keyed("1.0-r0")]))
    (_, held), _ = _release(tmp_path, ID2, _spec(b=None,
                                                 extra=[_keyed("1.1-r0", b"")]))
    line.fail_switch.add("hd51")
    with pytest.raises(RuntimeError, match="Umschalten"):
        _approve(tmp_path, ID2, held.fingerprint)
    line.fail_switch.clear()
    assert (line.root / "hd51" / ID2 / "all" / "neutrino_1.0-r0_all.ipk").is_file()
    monkeypatch.setattr("tuxbox_release.runner.local_service_key",
                        lambda cfg: LOCAL_KEY)
    with pytest.raises(RuntimeError, match="Schluessel"):
        _approve(tmp_path, ID2, held.fingerprint)
    assert line.pointer == {"hd51": ID1}


def test_an_approval_retried_after_a_stopped_upload_serves_no_leftover(
        tmp_path, line, monkeypatch):
    # An attempt before the key was checked stopped after it had uploaded
    # the superseded keyed package, before any index.
    _release(tmp_path, ID1, _spec(extra=[_keyed("1.0-r0")]))
    (_, held), _ = _release(tmp_path, ID2, _spec(b=None,
                                                 extra=[_keyed("1.1-r0", b"")]))
    stale = line.root / "hd51" / ID2 / "all"
    stale.mkdir(parents=True)
    shutil.copy(line.served("hd51") / "all" / "neutrino_1.0-r0_all.ipk", stale)
    monkeypatch.setattr("tuxbox_release.runner.local_service_key",
                        lambda cfg: LOCAL_KEY)
    _approve(tmp_path, ID2, held.fingerprint)
    assert line.pointer == {"hd51": ID2}
    assert not (line.served("hd51") / "all" / "neutrino_1.0-r0_all.ipk").exists()


def test_a_superseded_feed_package_asking_elsewhere_is_not_served_again(
        tmp_path, line):
    cfg = _line_config(tmp_path)

    def feed_config(version: str, url: str) -> dict:
        return {"name": "tuxbox-feed-config", "version": version,
                "files": {"./etc/tuxbox/image-update.conf":
                          f"image_update_url={url}\n"
                          f"image_manifest_file=manifest-hd51.json\n".encode()}}
    _release(tmp_path, ID1,
             _spec(extra=[feed_config("1.0-r6", "http://192.0.2.1:33334/feed")]))
    status, _ = _release_with_key(
        tmp_path, ID2, _spec(extra=[feed_config("1.0-r7", cfg.image_update_url)]))
    assert status == "released"
    served = line.served("hd51") / "all"
    assert (served / "tuxbox-feed-config_1.0-r7_all.ipk").is_file()
    assert not (served / "tuxbox-feed-config_1.0-r6_all.ipk").exists()


def test_a_lost_local_state_is_rebuilt_from_the_published_line(tmp_path, line):
    _release(tmp_path, ID1, _spec())
    shutil.rmtree(_line_config(tmp_path).feed_state_dir)
    (status, result), _ = _release(tmp_path, ID2, _spec(a="0.9-r0"))
    assert status == "held" and result.findings[0].kind == "backwards"
    assert _store(tmp_path).load_highwater()["a"]["version"] == "1.0-r0"


def test_a_published_line_that_lags_behind_is_released_again(tmp_path, line):
    # The local table already knows these versions (a release was recorded),
    # but the line still serves something else: not "unchanged".
    _release(tmp_path, ID1, _spec())
    line.pointer.clear()
    (status, _), _ = _release(tmp_path, ID2, _spec())
    assert status == "released" and line.pointer == {"hd51": ID2}


# --- the line names the generation it serves -----------------------------------

ID4 = "20261104T060000Z"


def test_every_generation_names_itself_and_the_kernel_baseline(tmp_path,
                                                               line):
    (_, result), source = _release(tmp_path, ID1, _spec())
    expected = {"generation": ID1, "kernel_baseline": result.kernel_digest,
                "rollback": ""}
    assert (source / "line.json").read_text() == json.dumps(
        expected, indent=2, sort_keys=True) + "\n"
    assert line.published_line(None, "hd51") == expected


def _copy_store(tmp_path: Path, name: str) -> Path:
    copy = tmp_path / name
    shutil.copytree(_store(tmp_path).root, copy, symlinks=True)
    return copy


def _restore_store(tmp_path: Path, copy: Path) -> FeedStore:
    root = _store(tmp_path).root
    shutil.rmtree(root)
    shutil.copytree(copy, root, symlinks=True)
    return _store(tmp_path)


def test_a_store_restored_from_an_older_copy_takes_marks_from_the_line(
        tmp_path, line):
    (_, first), _ = _release(tmp_path, ID1, _spec())
    copy = _copy_store(tmp_path, "copy")
    (copy / "kernel.sha256").unlink()  # a copy from before the baseline
    (_, held), _ = _release(tmp_path, ID2, _spec(b=None))
    _approve(tmp_path, ID2, held.fingerprint)

    store = _restore_store(tmp_path, copy)
    assert "gone" not in store.load_highwater()["b"]
    assert store.kernel_baseline() == ""
    (status, result), _ = _release(tmp_path, ID4, _spec(a="1.1-r0", b=None))
    assert (status, result.findings) == ("released", ())
    assert store.load_highwater()["b"]["gone"] is True
    assert store.kernel_baseline() == first.kernel_digest


@pytest.mark.parametrize("record, damage, says", [
    ("line.json", "missing", "line.json fehlt"),
    ("highwater.json", "missing", "highwater.json fehlt"),
    ("line.json", "garbage", "line.json unlesbar"),
    ("highwater.json", "garbage", "highwater.json unlesbar"),
    ("highwater.json", "invalid", "highwater.json unlesbar")])
def test_a_line_that_serves_indexes_without_its_records_is_refused(
        tmp_path, line, record, damage, says):
    # Every generation carries both records; a served line without one of
    # them cannot be reconciled.
    _release(tmp_path, ID1, _spec())
    path = line.served("hd51") / record
    if damage == "missing":
        path.unlink()
    elif damage == "invalid":
        path.write_text('{"p": {}}')
    else:
        path.write_text("{not json")
    with pytest.raises(RuntimeError, match=(
            f'^Feed hd51: die Linie ist unvollstaendig \\({says}\\); mit '
            f'"tuxbox-release feed-rollback" wiederherstellen$')):
        _release(tmp_path, ID2, _spec(a="1.1-r0"))
    assert len(line.uploads) == 1


def test_a_line_that_serves_nothing_is_still_unpublished(tmp_path, line):
    (status, _), _ = _release(tmp_path, ID1, _spec())
    assert status == "released"
    line.pointer.clear()
    shutil.rmtree(_line_config(tmp_path).feed_state_dir)
    assert _release(tmp_path, ID2, _spec())[0][0] == "released"


def test_an_equal_version_with_another_checksum_on_the_line_is_refused(
        tmp_path, line):
    _release(tmp_path, ID1, _spec())
    store = _store(tmp_path)
    table = store.load_highwater()
    table["a"]["sha256"] = "0" * 64
    store.save_highwater(table)
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51: a 1.0-r0 hat lokal und auf dem Server verschiedene "
            "Pruefsummen$")):
        _release(tmp_path, ID2, _spec(a="1.1-r0"))
    assert len(line.uploads) == 1


def test_a_kernel_baseline_that_differs_from_the_line_is_refused(tmp_path,
                                                                 line):
    _release(tmp_path, ID1, _spec())
    _store(tmp_path).set_kernel_baseline("0" * 64)
    with pytest.raises(RuntimeError, match=(
            "^Feed hd51: Kernel-Baseline lokal und auf dem Server "
            "verschieden$")):
        _release(tmp_path, ID2, _spec(a="1.1-r0"))
    assert len(line.uploads) == 1


def test_a_lower_served_version_of_a_locally_gone_package_stays_gone(
        tmp_path, line):
    # The rollback shape: the line serves b at 1.0 while the store has let
    # b go at 2.0; the higher entry, gone mark and all, wins.
    _release(tmp_path, ID1, _spec())
    store = _store(tmp_path)
    table = store.load_highwater()
    table["b"] = {**table["b"], "version": "2.0-r0", "sha256": "1" * 64,
                  "gone": True}
    store.save_highwater(table)
    merged, served = runner_module._reconcile(_line_config(tmp_path), "hd51",
                                              store, ["all", "hd51"])
    assert merged["b"] == table["b"]
    assert served["all"]["b"].version == "1.0-r0"
    assert store.load_highwater() == merged


def test_reconciling_without_architectures_reads_no_index(tmp_path, line,
                                                          monkeypatch):
    _release(tmp_path, ID1, _spec())

    def broken(*a):
        raise AssertionError("indexes were read")
    monkeypatch.setattr("tuxbox_release.runner.published_feed", broken)
    table, served = runner_module._reconcile(_line_config(tmp_path), "hd51",
                                             _store(tmp_path))
    assert served is None and table["a"]["version"] == "1.0-r0"


def test_a_line_with_a_missing_package_is_not_unchanged(tmp_path, line):
    _release(tmp_path, ID1, _spec())
    (line.served("hd51") / "all" / "b_1.0-r0_all.ipk").unlink()
    with pytest.raises(RuntimeError, match="tuxbox-release feed-rollback"):
        _release(tmp_path, ID2, _spec())
    assert len(line.uploads) == 1


# --- a whole run with the feed line ------------------------------------------


class LineRun:
    """Whole runs over several machines with build and outside world faked."""

    def __init__(self, tmp_path: Path, monkeypatch, machines=("hd51", "hd60"),
                 unique_images: bool = False):
        """unique_images names each image after its run, as real runs do."""
        from tuxbox_release.collect import MachineArtifacts
        self.tmp, self.mp = tmp_path, monkeypatch
        self.build_id = ""
        #: What GitHub lists as published, newest first.
        self.releases: list[PublishedRelease] = []
        cfg = _prepared_config(tmp_path, monkeypatch)
        self.cfg = Config(**{**cfg.__dict__,
                             "machines": tuple(Machine(m, m) for m in machines)})
        self.line = FakeLine(tmp_path / "server")
        self.line.install(monkeypatch)
        self.specs = {m: _spec() for m in machines}
        self.build_rc = {m: 0 for m in machines}
        self.log_text = {m: "NOTE: start\nERROR: do_compile failed "
                            "GH_TOKEN=abc\n" for m in machines}
        self.mails, self.issues, self.published, self.events = [], [], [], []
        self.deploy: dict[str, Path] = {}

        def build(cfg, machine, log_path, feed_url=""):
            self.events.append(("build", machine.machine))
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text(self.log_text[machine.machine])
            return self.build_rc[machine.machine]

        def collect(cfg, machine, dest):
            dest.mkdir(parents=True, exist_ok=True)
            name = f"tuxbox-image-{machine.machine}" + (
                f"-4.0.35.501-{self.build_id}" if unique_images else "")
            image = dest / f"{name}_multi.zip"
            image.write_bytes(b"image " + machine.machine.encode())
            # The image's package list follows the feed it was built with.
            package_manifest = dest / f"{name}.tuxbox.manifest"
            package_manifest.write_text("".join(
                f"{entry['name']} {arch} {entry['version']}\n"
                for arch, entries in self.specs[machine.machine].items()
                for entry in entries))
            return MachineArtifacts(machine=machine.machine,
                                    image_version="4.0.35.501", assets=[image],
                                    manifest={"git_hash": "deadbee",
                                              "machine": machine.machine,
                                              "image_name": name,
                                              "image_version": "4.0.35.501"},
                                    package_manifest=package_manifest,
                                    package_sections={"a": "libs",
                                                      "new": "multimedia"},
                                    deploy_ipk=self.deploy[machine.machine])

        def publish(cfg, tag, notes, assets, commit, **kw):
            self.published.append({"notes": notes, "assets": list(assets)})
            return "https://github.invalid/release"

        patches = {
            "SHUTDOWN_MARKER": tmp_path / "shutdown",
            "commit_is_published": lambda c, h: True,
            "build_machine": build,
            "collect_machine": collect,
            "cleanup_tmpdir": lambda *a, **k: None,
            "scan_build_log": lambda c, m, d: (None, 0),
            "fetch_appimage": lambda r, t: None,
            "keep_mirrored_objects": lambda cfg: (0, 0),
            "verify_image_feed": lambda image, url, archs:
                self.events.append(("image-feed", url, sorted(archs))),
            "verify_image_update": lambda image, url, manifest, secret:
                self.events.append(("image-update", url, manifest)),
            "verify_feed_secret": lambda feed, secret: None,
            "local_service_key": lambda cfg: None,
            "publish": publish,
            "published_releases": lambda cfg: (list(self.releases), ""),
            "send_mail": lambda c, s, b: self.mails.append((s, b)),
            "open_issue": lambda c, t, b, f: self.issues.append((t, b, f)),
        }
        for name, value in patches.items():
            monkeypatch.setattr(f"tuxbox_release.runner.{name}", value)

    def run(self, build_id: str, aborts: bool = False, cli=None,
            argv: list[str] | None = None, **kw) -> int:
        """One run as build_id; with cli, through cli.main(argv)."""
        for machine, spec in self.specs.items():
            self.deploy[machine] = make_feed(
                self.tmp / "deploy" / build_id / machine / "ipk", spec)
        self.mp.setattr("tuxbox_release.runner.new_build_id", lambda: build_id)
        self.build_id = build_id
        code = (cli.main(argv) if cli is not None
                else run(self.cfg, date(2026, 11, 1), **kw))
        errors = [e.read_text() for e in self.cfg.runs_dir.glob("*/error.log")]
        assert bool(errors) == aborts, errors
        return code

    def machines(self, build_id: str) -> dict:
        return json.loads((self.cfg.state_dir / f"{build_id}.json")
                          .read_text())["machines"]

    def publish_phase(self, build_id: str) -> dict:
        phases = json.loads((self.cfg.state_dir / f"{build_id}.json")
                            .read_text())["phases"]
        return [entry for entry in phases if entry["phase"] == "publish"][-1]

    def publish_release(self, tag: str, build_id: str) -> None:
        """tg publishes the release of build_id by hand."""
        sums = self.cfg.artifacts_dir / build_id / "images" / "SHA256SUMS"
        images = tuple(name for line in sums.read_text().splitlines()
                       if (name := line.split()[1]).endswith("_multi.zip"))
        self.releases.insert(0, PublishedRelease(
            tag, "2026-10-01", f"https://github.invalid/{tag}", images))

    def store(self, machine: str) -> FeedStore:
        return FeedStore(self.cfg.feed_state_dir / machine)

    def hold(self, machine: str, entry: dict) -> None:
        """Give the machine's table a package the new feed contradicts."""
        self.store(machine).save_highwater(entry)


def _asset_names(published: dict) -> list[str]:
    return sorted(a.name for a in published["assets"])


def test_a_failed_upload_spares_the_other_machine(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.line.fail_upload.add("hd51")
    assert lr.run(ID1) == 2
    assert lr.line.pointer == {"hd60": ID1}
    [release] = lr.published
    assert _asset_names(release) == ["SHA256SUMS", "manifest-hd60.json",
                                     "tuxbox-image-hd60_multi.zip"]
    assert "hd51" not in (release["assets"][-1].read_text())
    [(title, body, _)] = lr.issues
    assert title == "[feed] hd51 fehlgeschlagen"
    assert "Feed-Upload hd51 fehlgeschlagen" in body and ID1 in body
    assert "feed-host" not in body, "the upload host went into a public issue"
    assert str(tmp_path) not in body
    assert ("**Ohne Image:** hd51 – der Paketfeed ließ sich nicht "
            "veröffentlichen.") in release["notes"]
    machines = lr.machines(ID1)
    assert machines["hd51"]["feed"] == "failed"
    assert machines["hd60"]["feed"] == "released"
    assert machines["hd60"]["generation"] == ID1
    assert machines["hd60"]["changes"] == 3


def test_a_held_machine_gets_no_image_release(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.hold("hd51", {"a": {"version": "9.0-r0", "sha256": "0" * 64,
                           "filename": "a_9.0-r0_all.ipk",
                           "architecture": "all"}})
    assert lr.run(ID1) == 2
    [release] = lr.published
    assert _asset_names(release) == ["SHA256SUMS", "manifest-hd60.json",
                                     "tuxbox-image-hd60_multi.zip"]
    assert ("**Ohne Image:** hd51 – der Paketfeed wurde angehalten"
            in release["notes"]), "the held machine is not named"
    assert "Nicht gebaut" not in release["notes"]
    [(title, body, issue_fp)] = lr.issues
    assert title == "[feed] hd51 angehalten"
    assert "backwards" in body and "9.0-r0" in body and "1.0-r0" in body
    assert "nicht freigebbar" in body and "tuxbox-release approve" not in body
    assert (f"    tuxbox-release renumber --machine hd51 --run {ID1}"
            in body.splitlines())
    machines = lr.machines(ID1)
    assert machines["hd51"]["feed"] == "held"
    held_fp = machines["hd51"]["fingerprint"]
    assert f"`{held_fp}`" in body
    assert issue_fp == issue_fingerprint("4.0/hd51", f"angehalten {held_fp}")
    assert machines["hd51"]["findings"][0]["kind"] == "backwards"
    assert machines["hd60"]["feed"] == "released"
    # The held feed stays for diagnosis, the released one is gone.
    feed_dir = lr.cfg.artifacts_dir / ID1 / "feed"
    assert sorted(p.name for p in feed_dir.iterdir()) == ["hd51"]
    # The archive holds what was published, nothing of the held machine.
    archived = sorted(p.name for p in (lr.cfg.archive_root / ID1).iterdir())
    assert "packages-hd51.txt" not in archived
    assert not [name for name in archived if "hd51" in name], archived
    assert {"SHA256SUMS", "tuxbox-image-hd60_multi.zip", "packages-hd60.txt",
            "sections-hd60.txt"} <= set(archived)


def test_the_notes_of_a_held_machine_compare_with_its_last_release(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    assert lr.run(ID1) == 0
    lr.publish_release("v4.0.35.501-2026.09", ID1)
    lr.specs["hd51"] = _spec(b=None)  # b vanished without approval: held
    lr.specs["hd60"] = _spec(a="1.1-r0")
    assert lr.run(ID2) == 2
    assert lr.machines(ID2)["hd51"]["feed"] == "held"
    lr.publish_release("v4.0.35.501-2026.10", ID2)

    lr.specs["hd51"] = _spec(a="1.1-r0")
    assert lr.run(ID3) == 0
    # The release of ID2 has no hd51 image, so hd51 is counted against the
    # build boxes got in ID1: one package changed. Against the held ID2 b
    # would count as added.
    notes = lr.published[-1]["notes"]
    assert "| hd51 | 1 | 0 | 0 |" in notes, notes
    assert "| hd60 | 0 | 0 | 0 |" in notes, notes
    assert lr.publish_phase(ID3)["notes_baseline"] == {
        "hd51": "v4.0.35.501-2026.09", "hd60": "v4.0.35.501-2026.10"}


def test_a_draft_run_is_not_the_baseline_of_the_next_run(tmp_path,
                                                         monkeypatch):
    # 07.12.: a candidate kept as draft went into the archive, and the next
    # run counted against it instead of the release boxes had.
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    assert lr.run(ID1) == 0
    lr.publish_release("v4.0.35.501-2026.10", ID1)
    lr.specs["hd51"] = _spec(a="1.1-r0")
    assert lr.run(ID2, keep_draft=True) == 0
    assert any(p.name.endswith("_multi.zip")
               for p in (lr.cfg.archive_root / ID2).iterdir())
    assert lr.run(ID3) == 0
    notes = lr.published[-1]["notes"]
    assert "| hd51 | 1 | 0 | 0 |" in notes, notes
    assert ("Verglichen mit [`v4.0.35.501-2026.10`]"
            "(https://github.invalid/v4.0.35.501-2026.10)") in notes


def test_a_failed_release_lookup_still_releases(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    monkeypatch.setattr("tuxbox_release.runner.published_releases",
                        lambda cfg: (None, "boom"))
    assert lr.run(ID1) == 0
    assert lr.line.pointer == {"hd51": ID1, "hd60": ID1}
    notes = lr.published[-1]["notes"]
    assert ("Die veröffentlichten Releases ließen sich nicht abfragen; "
            "kein Vergleich.") in notes
    assert "Keine Paketänderungen" not in notes
    phase = lr.publish_phase(ID1)
    assert phase["status"] == "ok"
    assert phase["notes_baseline"] == {"hd51": "lookup", "hd60": "lookup"}
    assert phase["notes_baseline_error"] == "boom"


def test_a_dry_run_does_not_ask_for_releases(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    calls = []
    monkeypatch.setattr("tuxbox_release.runner.published_releases",
                        lambda cfg: calls.append(cfg) or ([], ""))
    assert lr.run(ID1, dry_run=True) == 0
    assert calls == []


def test_a_held_approvable_machine_names_the_approval_command(tmp_path,
                                                             monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    lr.hold("hd51", {"c": {"version": "1.0-r0", "sha256": "0" * 64,
                           "filename": "c_1.0-r0_all.ipk",
                           "architecture": "all"}})
    lr.run(ID1, packages_only=True)
    [(_, body, _)] = lr.issues
    assert "vanished" in body
    held_fp = lr.machines(ID1)["hd51"]["fingerprint"]
    assert (f"    tuxbox-release approve --machine hd51 --run {ID1} "
            f"--fingerprint {held_fp}") in body.splitlines()
    # Package runs prune the kept trees of older package runs.
    assert ("bis auf die drei neuesten, die noch angehaltene oder "
            "fehlgeschlagene Feeds enthalten") in body


def test_the_held_tree_of_an_image_run_is_kept_until_it_is_approved(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    lr.hold("hd51", {"c": {"version": "1.0-r0", "sha256": "0" * 64,
                           "filename": "c_1.0-r0_all.ipk",
                           "architecture": "all"}})
    assert lr.run(ID1) == 1
    [(_, body, _)] = lr.issues
    assert f"--run {ID1} " in body
    assert ("Den Stand eines Monatsbuilds entfernt kein Aufraeumschritt: er "
            "bleibt, bis er freigegeben oder von Hand geloescht wird.") in body


def test_approving_a_kept_tree_checks_its_update_file(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    assert lr.run(ID1, packages_only=True) == 0
    lr.specs["hd51"] = _spec(b=None)
    assert lr.run(ID2, packages_only=True) == 2
    held_fp = lr.machines(ID2)["hd51"]["fingerprint"]
    tree = lr.cfg.artifacts_dir / ID2 / "feed" / "hd51"
    checked = []

    def old_address(feed, url, manifest):
        # A tree kept before the run checked update files.
        checked.append((feed, url, manifest))
        raise RuntimeError("tuxbox-feed-config_1.0-r6_hd51.ipk: "
                           "etc/tuxbox/image-update.conf nennt die "
                           "Update-Adresse http://172.17.0.3:33334/x")
    monkeypatch.setattr("tuxbox_release.runner.verify_feed_update",
                        old_address)
    with pytest.raises(RuntimeError, match="Update-Adresse"):
        runner_module.release_held(lr.cfg, "hd51", ID2, held_fp,
                                   date(2026, 11, 1))
    assert checked == [(tree, lr.cfg.image_update_url, "manifest-hd51.json")]
    assert lr.line.pointer == {"hd51": ID1}


def test_each_night_held_alike_names_its_own_run(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    assert lr.run(ID1, packages_only=True) == 0
    lr.specs["hd51"] = _spec(b=None)
    assert lr.run(ID2, packages_only=True) == 2
    assert lr.run(ID3, packages_only=True) == 2
    [(_, first, key2), (_, second, key3)] = lr.issues
    assert key2 == key3, "the same findings got a second issue"
    assert f"--run {ID2} " in first and ID3 not in first
    assert f"--run {ID3} " in second and ID2 not in second


def test_approving_a_held_run_releases_its_kept_tree(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    assert lr.run(ID1, packages_only=True) == 0
    lr.specs["hd51"] = _spec(b=None)
    assert lr.run(ID2, packages_only=True) == 2
    held_fp = lr.machines(ID2)["hd51"]["fingerprint"]
    feed_dir = lr.cfg.artifacts_dir / ID2 / "feed"
    assert [p.name for p in feed_dir.iterdir()] == ["hd51"]

    runner_module.release_held(lr.cfg, "hd51", ID2, held_fp,
                               date(2026, 11, 1))

    assert lr.line.pointer == {"hd51": ID2}
    entry = lr.machines(ID2)["hd51"]
    assert (entry["feed"], entry["generation"], entry["approved"]) == (
        "released", ID2, True)
    assert entry["fingerprint"] == held_fp
    assert not feed_dir.exists()
    assert lr.store("hd51").load_highwater()["b"]["gone"] is True
    # The next night builds the same: the line serves it already.
    assert lr.run(ID3, packages_only=True) == 0
    assert lr.machines(ID3)["hd51"]["feed"] == "unchanged"


def test_an_image_run_without_any_released_feed_publishes_nothing(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.line.fail_upload.update({"hd51", "hd60"})
    assert lr.run(ID1) == 1
    assert lr.issues[0][2] != lr.issues[1][2], "one issue per machine"
    lr.run(ID2)
    assert lr.issues[0][2] == lr.issues[2][2], "a recurring failure got a new issue"
    lr.issues.clear()
    assert lr.published == []
    assert lr.mails and "Feed-Upload hd51" in lr.mails[-1][1]
    assert not (lr.tmp / "archive" / ID1).exists()


def test_an_image_run_releases_feeds_before_the_image(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    assert lr.run(ID1) == 0
    assert lr.line.pointer == {"hd51": ID1, "hd60": ID1}
    [release] = lr.published
    assert "https://feed.example.org/ipk/4.0/" in release["notes"]
    assert ("image-feed", "https://feed.example.org/ipk/4.0/hd51",
            ["all", "hd51"]) in lr.events
    assert not (lr.cfg.artifacts_dir / ID1 / "feed").exists()
    assert (lr.cfg.archive_root / ID1).is_dir()
    assert last_state(lr.cfg.state_dir, mode="image")["build_id"] == ID1


def test_an_image_run_releases_the_manifests_the_online_flash_reads(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    assert lr.run(ID1) == 0
    for machine in ("hd51", "hd60"):
        assert ("image-update", lr.cfg.image_update_url,
                f"manifest-{machine}.json") in lr.events
    [release] = lr.published
    assets = {a.name: a for a in release["assets"]}
    manifest = json.loads(assets["manifest-hd51.json"].read_text())
    image = assets["tuxbox-image-hd51_multi.zip"]
    assert manifest["machine"] == "hd51"
    assert [f["name"] for f in manifest["files"]] == [image.name]
    assert manifest["files"][0]["size"] == image.stat().st_size
    sums = assets["SHA256SUMS"].read_text()
    assert "manifest-hd51.json" in sums and "manifest-hd60.json" in sums
    assert "**Online-Flash:**" in release["notes"]


def test_an_image_carrying_the_local_key_gets_neither_feed_nor_image(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)

    def leaky(image, url, manifest, secret):
        if "hd51" in image.name:
            raise RuntimeError(f"{image.name}: 1 Datei(en) enthalten den "
                               "Schluessel des lokalen Image-Servers, "
                               "z. B. usr/bin/neutrino")
    monkeypatch.setattr("tuxbox_release.runner.verify_image_update", leaky)
    assert lr.run(ID1) == 2
    assert lr.line.pointer == {"hd60": ID1}
    [release] = lr.published
    assert "tuxbox-image-hd51_multi.zip" not in _asset_names(release)
    [(title, body, _)] = lr.issues
    assert title == "[feed] hd51 fehlgeschlagen"
    assert "usr/bin/neutrino" in body


def test_an_unreadable_local_key_releases_no_machine(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)

    def unreadable(cfg):
        raise RuntimeError("Schluessel des lokalen Image-Servers (x) nicht "
                           "lesbar: PermissionError")
    monkeypatch.setattr("tuxbox_release.runner.local_service_key", unreadable)
    assert lr.run(ID1) == 1
    assert lr.line.pointer == {}
    assert lr.published == []
    assert {m: e["feed"] for m, e in lr.machines(ID1).items()} == {
        "hd51": "failed", "hd60": "failed"}


@pytest.mark.parametrize("found, said", [
    (Release("missing"), True),
    (Release("found", draft=False,
             assets=("tuxbox-image-hd51-4.0.35.501-1_multi.zip",
                     "tuxbox-image-hd60-4.0.35.501-1_multi.zip")),
     False),
])
def test_the_mail_says_prerelease_only_for_one_that_goes_out(
        tmp_path, monkeypatch, found, said):
    lr = LineRun(tmp_path, monkeypatch)
    lr.cfg = Config(**{**lr.cfg.__dict__, "prerelease": True})
    monkeypatch.setattr("tuxbox_release.runner.lookup_release",
                        lambda cfg, tag: found)
    assert lr.run(ID1) == 0
    body = "\n".join(b for _, b in lr.mails)
    assert ("Vorabversion: ja" in body) is said


def test_a_manifest_of_another_machine_stops_that_machine(tmp_path,
                                                         monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    real = runner_module.collect_machine

    def collect(cfg, machine, dest):
        result = real(cfg, machine, dest)
        if machine.machine == "hd51":
            result.manifest["machine"] = "hd60"
        return result
    monkeypatch.setattr("tuxbox_release.runner.collect_machine", collect)
    assert lr.run(ID1) == 2
    assert lr.line.pointer == {"hd60": ID1}
    [(title, body, _)] = lr.issues
    assert title == "[feed] hd51 fehlgeschlagen"
    assert "nennt die Maschine 'hd60'" in body


def test_a_packages_only_run_never_releases_an_image(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    assert lr.run(ID1, packages_only=True) == 0
    assert lr.published == []
    assert lr.line.pointer == {"hd51": ID1, "hd60": ID1}
    [(subject, body)] = lr.mails
    assert subject.endswith(f"Paketlauf {ID1}")
    assert "hd51: released" in body and f"Generation {ID1}" in body
    assert "a (neu) -> 1.0-r0" in body
    assert last_state(lr.cfg.state_dir)["mode"] == "packages"
    assert not (lr.cfg.archive_root / ID1).exists()
    assert not (lr.cfg.artifacts_dir / ID1).exists()

    lr.mails.clear()
    assert lr.run(ID2, packages_only=True) == 0
    assert lr.published == [] and lr.mails == []
    assert {m: e["feed"] for m, e in lr.machines(ID2).items()} == {
        "hd51": "unchanged", "hd60": "unchanged"}
    assert len(lr.line.uploads) == 2


def test_a_line_with_a_missing_package_fails_its_machine(tmp_path,
                                                        monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    assert lr.run(ID1, packages_only=True) == 0
    (lr.line.served("hd51") / "all" / "b_1.0-r0_all.ipk").unlink()
    assert lr.run(ID2, packages_only=True) == 2
    assert lr.machines(ID2)["hd51"]["feed"] == "failed"
    [(title, body, _)] = lr.issues
    assert title == "[feed] hd51 fehlgeschlagen"
    assert "tuxbox-release feed-rollback" in body


def test_a_packages_only_run_lists_the_changes(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    lr.run(ID1, packages_only=True)
    lr.mails.clear()
    lr.specs["hd51"] = _spec(
        a="1.1-r0", extra=[{"name": f"p{n:02d}", "version": "1"}
                           for n in range(45)])
    assert lr.run(ID2, packages_only=True) == 0
    [(_, body)] = lr.mails
    assert "a 1.0-r0 -> 1.1-r0" in body
    assert body.count(" -> ") == 40


def test_a_held_machine_fails_a_packages_only_run(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.hold("hd51", {"a": {"version": "9.0-r0", "sha256": "0" * 64,
                           "filename": "a_9.0-r0_all.ipk",
                           "architecture": "all"}})
    assert lr.run(ID1, packages_only=True) == 2
    assert lr.published == []
    [(_, body)] = lr.mails
    assert "hd51: held" in body and "hd60: released" in body
    # Only the held machine's staged feed survives the run.
    root = lr.cfg.artifacts_dir / ID1
    assert [p.relative_to(root).as_posix() for p in root.iterdir()] == ["feed"]
    assert [p.name for p in (root / "feed").iterdir()] == ["hd51"]


def test_a_packages_only_run_keeps_three_earlier_package_runs(tmp_path,
                                                             monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    cfg = lr.cfg
    old = [f"202610{day:02d}T060000Z" for day in range(1, 6)]
    for build_id in old:
        BuildState(cfg.state_dir, build_id, mode="packages")
        (cfg.artifacts_dir / build_id / "feed" / "hd51").mkdir(parents=True)
    BuildState(cfg.state_dir, "20260901T060000Z")  # an image run
    (cfg.artifacts_dir / "20260901T060000Z" / "images").mkdir(parents=True)
    (cfg.artifacts_dir / "20260801T060000Z").mkdir()  # no state file
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (cfg.artifacts_dir / "20260701T060000Z").symlink_to(outside)
    BuildState(cfg.state_dir, "20260701T060000Z", mode="packages")

    lr.run(ID1, packages_only=True)
    assert sorted(p.name for p in cfg.artifacts_dir.iterdir()) == [
        "20260701T060000Z", "20260801T060000Z", "20260901T060000Z",
        *old[2:]]
    assert outside.is_dir()


def test_an_image_run_does_not_prune_package_runs(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    old = [f"202610{day:02d}T060000Z" for day in range(1, 6)]
    for build_id in old:
        BuildState(lr.cfg.state_dir, build_id, mode="packages")
        (lr.cfg.artifacts_dir / build_id).mkdir(parents=True)
    lr.run(ID1)
    assert set(old) <= {p.name for p in lr.cfg.artifacts_dir.iterdir()}


def test_a_failed_build_issue_carries_the_log_excerpt(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.build_rc["hd51"] = 1
    assert lr.run(ID1) == 2
    [(title, body, _)] = lr.issues
    assert title == "[build] hd51 fehlgeschlagen"
    assert "```\nERROR: do_compile failed GH_TOKEN=***\n```" in body
    assert "abc" not in body
    assert lr.line.pointer == {"hd60": ID1}


def test_the_pr_database_is_saved_after_the_builds(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    backups = []
    monkeypatch.setattr("tuxbox_release.runner.backup_pr_database",
                        lambda cfg, build_id: backups.append(
                            (build_id, list(lr.events))))
    lr.run(ID1, packages_only=True)
    assert [b[0] for b in backups] == [ID1]
    assert ("build", "hd60") in backups[0][1]


def test_no_pr_database_backup_without_an_authority(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    backups = []
    monkeypatch.setattr("tuxbox_release.runner.backup_pr_database",
                        lambda cfg, build_id: backups.append(build_id))
    monkeypatch.setattr("tuxbox_release.runner.preflight",
                        lambda cfg, require_feed=False: [])
    lr.cfg = Config(**{**lr.cfg.__dict__, "pr_authority": ""})
    lr.run(ID1, packages_only=True)
    assert backups == []


def test_sigterm_during_a_feed_release_stops_the_run(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)

    def interrupted(*a):
        raise runner_module.RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr("tuxbox_release.runner.release_feed", interrupted)
    assert lr.run(ID1, aborts=True) == 1
    assert lr.published == [] and lr.issues == []
    assert "SIGTERM" in lr.mails[-1][1]


# --- one machine's failure stays with that machine -----------------------------

@pytest.mark.parametrize("error", [OSError(28, "No space left on device"),
                                   ValueError("kaputt"),
                                   UnicodeDecodeError("utf-8", b"\xff", 0, 1,
                                                      "invalid start byte")])
def test_a_staging_error_of_one_machine_spares_the_other(tmp_path,
                                                        monkeypatch, error):
    lr = LineRun(tmp_path, monkeypatch)
    real = runner_module.collect_feed

    def collect(deploy_ipk, dest):
        if dest.name == "hd51":
            raise error
        return real(deploy_ipk, dest)
    monkeypatch.setattr("tuxbox_release.runner.collect_feed", collect)
    assert lr.run(ID1) == 2
    assert lr.line.pointer == {"hd60": ID1}
    [release] = lr.published
    assert _asset_names(release) == ["SHA256SUMS", "manifest-hd60.json",
                                     "tuxbox-image-hd60_multi.zip"]
    [(title, body, _)] = lr.issues
    assert title == "[feed] hd51 fehlgeschlagen"
    assert "Feed-Staging fuer hd51 fehlgeschlagen" in body
    assert {m: e["feed"] for m, e in lr.machines(ID1).items()} == {
        "hd51": "failed", "hd60": "released"}


def test_sigterm_while_staging_stops_the_run(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)

    def interrupted(*a):
        raise runner_module.RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr("tuxbox_release.runner.collect_feed", interrupted)
    assert lr.run(ID1, aborts=True) == 1
    assert lr.published == [] and lr.line.uploads == []


def test_reading_the_recorded_generation_lets_an_abort_through(tmp_path,
                                                              monkeypatch):
    cfg = _line_config(tmp_path)

    def aborted(self):
        raise runner_module.RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr(FeedStore, "released_generation", aborted)
    with pytest.raises(runner_module.RunAborted):
        runner_module._released_generation(cfg, "hd51")

    def broken(self):
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(FeedStore, "released_generation", broken)
    assert runner_module._released_generation(cfg, "hd51") == ""


def _cleanup_fails(monkeypatch) -> None:
    def broken(path):
        raise OSError(30, "Read-only file system", str(path))
    monkeypatch.setattr("tuxbox_release.runner._remove", broken)


def test_a_cleanup_error_keeps_the_release_and_is_mailed(tmp_path,
                                                         monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    _cleanup_fails(monkeypatch)
    assert lr.run(ID1) == 0
    assert lr.line.pointer == {"hd51": ID1, "hd60": ID1}
    [release] = lr.published
    assert _asset_names(release) == ["SHA256SUMS", "manifest-hd51.json",
                                     "manifest-hd60.json",
                                     "tuxbox-image-hd51_multi.zip",
                                     "tuxbox-image-hd60_multi.zip"]
    assert {m: e["feed"] for m, e in lr.machines(ID1).items()} == {
        "hd51": "released", "hd60": "released"}
    subject, body = lr.mails[-1]
    assert "Monatsbuild" in subject and "Read-only file system" in body
    phases = {p["phase"]: p for p in last_state(lr.cfg.state_dir)["phases"]}
    assert phases["publish"]["status"] == "ok"
    assert any("Read-only file system" in error
               for error in phases["publish"]["cleanup_errors"])
    assert "Read-only file system" in (lr.cfg.runs_dir / ID1 /
                                       "cleanup.log").read_text()


def _archive_fails(monkeypatch) -> None:
    """Every copy into the archive fails, as on a full disk."""
    def full(cfg, build_id, files):
        raise OSError(28, "No space left on device", str(cfg.archive_root))
    monkeypatch.setattr("tuxbox_release.runner.archive_release", full)


def test_an_archive_error_keeps_the_release_and_is_mailed(tmp_path,
                                                          monkeypatch):
    # The release is out by the time it is archived.
    lr = LineRun(tmp_path, monkeypatch)
    _archive_fails(monkeypatch)
    assert lr.run(ID1) == 0
    assert len(lr.published) == 1
    phase = lr.publish_phase(ID1)
    assert (phase["status"], phase["url"]) == ("ok",
                                               "https://github.invalid/release")
    assert "No space left on device" in phase["archive_error"]
    state = last_state(lr.cfg.state_dir, mode="image")
    assert (state["phases"][-1]["phase"], state["phases"][-1]["status"]) == (
        "finish", "ok")
    assert deadman_message(state, date(2026, 11, 20)) is None
    [(subject, body)] = lr.mails
    assert "Monatsbuild v4.0.35.501-2026.11" in subject
    assert "https://github.invalid/release" in body
    assert "Archiv" in body and "No space left on device" in body
    assert f"    tuxbox-release publish --run {ID1}\n" in body


def test_a_run_that_was_archived_names_no_archive_error(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    assert lr.run(ID1) == 0
    assert "archive_error" not in lr.publish_phase(ID1)
    assert "Archiv" not in lr.mails[-1][1]


def test_the_next_notes_compare_with_a_run_that_was_not_archived(tmp_path,
                                                                 monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    with monkeypatch.context() as patch:
        _archive_fails(patch)
        assert lr.run(ID1) == 0
    assert not (lr.cfg.archive_root / ID1).exists()
    lr.publish_release("v4.0.35.501-2026.10", ID1)
    lr.specs["hd51"] = _spec(a="1.1-r0")
    assert lr.run(ID2) == 0
    notes = lr.published[-1]["notes"]
    assert "| hd51 | 1 | 0 | 0 |" in notes, notes
    assert "| hd60 | 0 | 0 | 0 |" in notes, notes
    assert lr.publish_phase(ID2)["notes_baseline"] == {
        "hd51": "v4.0.35.501-2026.10", "hd60": "v4.0.35.501-2026.10"}


def test_a_cleanup_error_of_an_unchanged_package_run_is_mailed(tmp_path,
                                                               monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    assert lr.run(ID1, packages_only=True) == 0
    lr.mails.clear()
    _cleanup_fails(monkeypatch)
    assert lr.run(ID2, packages_only=True) == 0
    assert lr.machines(ID2)["hd51"]["feed"] == "unchanged"
    [(_, body)] = lr.mails
    assert "Read-only file system" in body


def test_housekeeping_comes_before_the_space_check(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    old = [f"202610{day:02d}T060000Z" for day in range(1, 6)]
    for build_id in old:
        BuildState(lr.cfg.state_dir, build_id, mode="packages")
        (lr.cfg.artifacts_dir / build_id / "feed" / "hd51").mkdir(parents=True)
    monkeypatch.setattr("tuxbox_release.runner.free_gb",
                        lambda path: MIN_FREE_GB - 1)
    assert lr.run(ID1, packages_only=True) == 1
    assert sorted(p.name for p in lr.cfg.artifacts_dir.iterdir()) == old[2:]


def test_housekeeping_keeps_three_stages_of_failed_rollbacks(tmp_path,
                                                            monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    stages = [f"202610{day:02d}T120000Z" for day in range(1, 6)]
    for build_id in stages:
        root = lr.cfg.artifacts_dir / build_id
        (root / "feed" / "hd51").mkdir(parents=True)
        (root / runner_module.ROLLBACK_STAGE).write_text(f"hd51 {ID1}\n")
    old = [f"202609{day:02d}T060000Z" for day in range(1, 6)]
    for build_id in old:
        BuildState(lr.cfg.state_dir, build_id, mode="packages")
        (lr.cfg.artifacts_dir / build_id / "feed").mkdir(parents=True)
    unmarked = lr.cfg.artifacts_dir / "20260801T120000Z"
    (unmarked / "feed").mkdir(parents=True)
    lr.run(ID1, packages_only=True)
    assert sorted(p.name for p in lr.cfg.artifacts_dir.iterdir()) == sorted(
        [unmarked.name, *old[2:], *stages[2:]])


def test_a_switch_error_is_settled_by_asking_the_line(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.line.lost_switch_reply.add("hd51")  # switched, reply lost
    lr.line.fail_switch.add("hd60")  # not switched
    assert lr.run(ID1, packages_only=True) == 2
    machines = lr.machines(ID1)
    assert machines["hd51"]["feed"] == "released"
    assert machines["hd60"]["feed"] == "failed"
    assert machines["hd60"]["recorded_generation"] == ID1
    assert lr.store("hd60").released_generation() == ID1
    assert lr.line.pointer == {"hd51": ID1}


def test_a_feed_failed_after_its_record_names_the_recorded_generation(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    lr.line.fail_switch.add("hd51")
    assert lr.run(ID1, packages_only=True) == 2
    entry = lr.machines(ID1)["hd51"]
    assert entry["feed"] == "failed" and entry["recorded_generation"] == ID1
    assert "generation" not in entry
    [(_, body)] = lr.mails
    assert f"aufgezeichnete Generation {ID1}" in body


@pytest.mark.parametrize("failure", ["build", "feed", "held"])
def test_a_failing_issue_does_not_stop_the_other_machines(tmp_path,
                                                          monkeypatch, capsys,
                                                          failure):
    lr = LineRun(tmp_path, monkeypatch)
    if failure == "build":
        lr.build_rc["hd51"] = 1
    elif failure == "feed":
        lr.line.fail_upload.add("hd51")
    else:
        lr.hold("hd51", {"a": {"version": "9.0-r0", "sha256": "0" * 64,
                               "filename": "a_9.0-r0_all.ipk",
                               "architecture": "all"}})

    def broken(cfg, title, body, key):
        if "hd51" in title:
            raise OSError(2, "No such file or directory", "gh")
        lr.issues.append((title, body, key))
    monkeypatch.setattr("tuxbox_release.runner.open_issue", broken)
    assert lr.run(ID1) == 2
    assert lr.line.pointer == {"hd60": ID1}
    [release] = lr.published
    assert _asset_names(release) == ["SHA256SUMS", "manifest-hd60.json",
                                     "tuxbox-image-hd60_multi.zip"]
    [error] = lr.machines(ID1)["hd51"]["notification_errors"]
    assert "hd51" in error and "No such file or directory" in error
    assert error in lr.mails[-1][1]
    assert error in capsys.readouterr().err


def test_a_failing_log_issue_stays_with_its_released_machine(tmp_path,
                                                             monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    monkeypatch.setattr("tuxbox_release.runner.scan_build_log",
                        lambda cfg, machine, dest: (None, 2))

    def broken(cfg, title, body, key):
        raise OSError(2, "No such file or directory", "gh")
    monkeypatch.setattr("tuxbox_release.runner.open_issue", broken)
    # Published, but a notice is missing: not a clean run.
    assert lr.run(ID1) == 2
    assert len(lr.published) == 1
    entry = lr.machines(ID1)["hd51"]
    assert entry["status"] == "ok" and entry["feed"] == "released"
    [error] = entry["notification_errors"]
    assert "[build-log-critical] hd51" in error
    assert error in lr.mails[-1][1]


def test_a_mail_that_cannot_be_sent_is_kept_in_the_run_state(tmp_path,
                                                             monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))

    def broken(cfg, subject, body):
        raise OSError(2, "No such file or directory", "msmtp")
    monkeypatch.setattr("tuxbox_release.runner.send_mail", broken)
    assert lr.run(ID1, packages_only=True) == 2
    state = last_state(lr.cfg.state_dir)
    assert "msmtp" in state["mail_errors"][0]
    assert lr.line.pointer == {"hd51": ID1}


def _mail_server(lr: LineRun, away: int, error=None) -> list[str]:
    """The first away mails of lr end in error; the subjects msmtp saw."""
    seen: list[str] = []

    def send(cfg, subject, body):
        seen.append(subject)
        if len(seen) <= away:
            raise error or RuntimeError("msmtp endete mit 75: cannot connect, "
                                        "password=geheim")
        lr.mails.append((subject, body))
    lr.mp.setattr("tuxbox_release.runner.send_mail", send)
    return seen


def test_a_mail_is_sent_again_until_the_server_takes_it(tmp_path, monkeypatch,
                                                        capsys):
    # The mail names the command for a release GitHub refused, which is the
    # hour in which the way to the mail server is bad as well.
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    _on_github(lr, monkeypatch).fail("upload", times=ATTEMPTS)
    seen = _mail_server(lr, away=ATTEMPTS - 1)
    assert lr.run(ID1, aborts=True) == 1
    assert len(seen) == ATTEMPTS
    [(_, body)] = lr.mails
    assert f"tuxbox-release publish --run {ID1}" in body
    assert "mail_errors" not in _state(lr)
    said = capsys.readouterr().err
    assert "cannot connect" in said and "geheim" not in said


def test_a_mail_is_sent_again_when_msmtp_did_not_start(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    seen = _mail_server(lr, away=1, error=BlockingIOError(
        11, "Resource temporarily unavailable"))
    assert lr.run(ID1, packages_only=True) == 0
    assert len(seen) == 2 and len(lr.mails) == 1


def test_a_signal_while_a_mail_goes_out_stops_the_run(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    seen = _mail_server(lr, away=1, error=RunAborted(
        "SIGTERM erhalten, Lauf abgebrochen"))
    assert lr.run(ID1, packages_only=True, aborts=True) == 1
    assert seen[1:] == [mail_subject("Paketlauf abgebrochen")]


def test_a_mail_the_server_never_takes_is_one_error(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    seen = _mail_server(lr, away=10 ** 6)
    assert lr.run(ID1, packages_only=True) == 2
    assert len(seen) == ATTEMPTS
    [error] = _state(lr)["mail_errors"]
    assert "cannot connect" in error and "geheim" not in error
    assert _state(lr)["phases"][-1]["status"] == "ok"


def test_a_stopped_run_does_not_wait_for_the_mail_server(tmp_path,
                                                         monkeypatch):
    # systemd kills it soon, and a killed run leaves its lock file behind.
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    seen = _mail_server(lr, away=10 ** 6)

    def stopped(*args, **kw):
        raise RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr("tuxbox_release.runner.build_machine", stopped)
    assert lr.run(ID1, aborts=True) == 1
    assert len(seen) == 1 and "abgebrochen" in seen[0]
    [error] = _state(lr)["mail_errors"]
    assert "cannot connect" in error
    assert not (lr.cfg.state_dir / "run.lock").exists()


@pytest.mark.parametrize("packages_only, kind", [(False, "Monatsbuild"),
                                                 (True, "Paketlauf")])
def test_a_run_that_finds_the_lock_taken_says_so_by_mail(
        tmp_path, monkeypatch, capsys, packages_only, kind):
    # Its timer starts it once: without a word the month would have no
    # release and nobody would know until the dead man's switch.
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    seen = _mail_server(lr, away=2)
    with acquire_lock(lr.cfg.state_dir) as lock:
        holder = lock.read_text()
        assert lr.run(ID1, packages_only=packages_only) == 1
        assert lock.read_text() == holder
    assert len(seen) == 3
    [(subject, body)] = lr.mails
    assert subject == mail_subject(f"{kind} nicht gestartet")
    assert "läuft bereits" in body and "neu starten" in body
    assert "läuft bereits" in capsys.readouterr().err
    assert lr.events == [] and not list(lr.cfg.state_dir.glob("*.json"))


def test_a_dry_run_that_finds_the_lock_taken_sends_no_mail(
        tmp_path, monkeypatch, capsys):
    # The mail would say that the build of the month did not start.
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    seen = _mail_server(lr, away=0)
    with acquire_lock(lr.cfg.state_dir):
        assert lr.run(ID1, dry_run=True) == 1
    assert seen == []
    assert "läuft bereits" in capsys.readouterr().err


def test_a_lock_that_cannot_be_taken_and_no_mail_is_still_said(
        tmp_path, monkeypatch, capsys):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    _mail_server(lr, away=10 ** 6)
    with acquire_lock(lr.cfg.state_dir):
        assert lr.run(ID1) == 1
    said = capsys.readouterr().err
    assert "läuft bereits" in said and "liess sich nicht senden" in said


def _notify_answers(monkeypatch, answers: dict) -> None:
    """gh and msmtp as notify runs them; the first words pick the answer."""
    from tuxbox_release import notify
    real = subprocess.run

    def fake(cmd, **kw):
        if cmd[0] not in ("gh", "msmtp"):
            return real(cmd, **kw)
        returncode, out, err = answers.get(" ".join(cmd[:3]), (0, "", ""))
        return subprocess.CompletedProcess(cmd, returncode, out, err)
    monkeypatch.setattr(notify.subprocess, "run", fake)
    monkeypatch.setattr("tuxbox_release.runner.send_mail", notify.send_mail)
    monkeypatch.setattr("tuxbox_release.runner.open_issue", notify.open_issue)


@pytest.mark.parametrize("packages_only", [True, False])
def test_a_mail_msmtp_refuses_makes_a_good_run_exit_2(tmp_path, monkeypatch,
                                                      packages_only):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    _notify_answers(monkeypatch, {"msmtp ops@example.org": (
        75, "", "msmtp: cannot connect to mail host")})
    assert lr.run(ID1, packages_only=packages_only) == 2
    assert lr.line.pointer == {"hd51": ID1}
    assert len(lr.published) == (0 if packages_only else 1)
    [error] = last_state(lr.cfg.state_dir)["mail_errors"]
    assert "msmtp endete mit 75: msmtp: cannot connect to mail host" in error


def test_an_issue_gh_refuses_makes_a_good_run_exit_2(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))
    monkeypatch.setattr("tuxbox_release.runner.scan_build_log",
                        lambda cfg, machine, dest: (None, 2))
    _notify_answers(monkeypatch, {"gh issue create": (
        1, "", "HTTP 401: Bad credentials")})
    assert lr.run(ID1) == 2
    assert len(lr.published) == 1
    [error] = lr.machines(ID1)["hd51"]["notification_errors"]
    assert "gh issue create endete mit 1: HTTP 401: Bad credentials" in error


def test_sigterm_while_reporting_still_ends_the_run(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.build_rc["hd51"] = 1

    def interrupted(cfg, title, body, key):
        raise runner_module.RunAborted("SIGTERM erhalten, Lauf abgebrochen")
    monkeypatch.setattr("tuxbox_release.runner.open_issue", interrupted)
    assert lr.run(ID1, aborts=True) == 1
    assert lr.line.pointer == {}


def test_leftover_containers_go_before_any_space_check(tmp_path,
                                                      monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    events = []
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        lambda cfg, machine: events.append(
                            ("remove", machine.machine)) or True)
    monkeypatch.setattr("tuxbox_release.runner.free_gb",
                        lambda path: events.append(("space", path)) or 500)
    assert lr.run(ID1) == 0
    assert events[:2] == [("remove", "hd51"), ("remove", "hd60")]
    assert {kind for kind, _ in events[2:]} == {"space"}


def test_a_leftover_container_that_fills_the_disk_is_removed_first(
        tmp_path, monkeypatch):
    # The orphan's TMPDIR is what leaves too little space at the start.
    lr = LineRun(tmp_path, monkeypatch)
    removed = []
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        lambda cfg, machine: removed.append(machine.machine)
                        or True)
    monkeypatch.setattr("tuxbox_release.runner.free_gb",
                        lambda path: 500 if len(removed) == 2
                        else MIN_FREE_GB - 1)
    assert lr.run(ID1) == 0
    assert removed == ["hd51", "hd60"]
    assert lr.line.pointer == {"hd51": ID1, "hd60": ID1}


def test_a_killed_run_s_build_directory_goes_before_the_space_check(
        tmp_path, monkeypatch):
    # The directory itself is shown gone; free space is not made to rise.
    from tuxbox_release import build
    lr = LineRun(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.cleanup_tmpdir",
                        build.cleanup_tmpdir)
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        lambda cfg, machine: machine.machine != "hd60")
    left = {}
    for machine in lr.cfg.machines:
        directory = build.tmp_dir(lr.cfg, machine)
        (directory / "work").mkdir(parents=True)
        (directory / "work" / "stamp").write_text("left by a killed run")
        left[machine.machine] = directory
    seen = []

    def space(path):
        seen.append({name: directory.exists()
                     for name, directory in left.items()})
        return 500
    monkeypatch.setattr("tuxbox_release.runner.free_gb", space)
    lr.run(ID1)
    # hd51's container is gone, hd60's may still build in its directory.
    assert seen[0] == {"hd51": False, "hd60": True}
    assert (left["hd60"] / "work" / "stamp").is_file()


def test_a_container_that_stays_is_reported_when_space_stops_the_run(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        lambda cfg, machine: machine.machine != "hd51")
    monkeypatch.setattr("tuxbox_release.runner.free_gb",
                        lambda path: MIN_FREE_GB - 1)

    def broken(cfg, title, body, key):
        raise OSError(2, "No such file or directory", "gh")
    monkeypatch.setattr("tuxbox_release.runner.open_issue", broken)
    assert lr.run(ID1) == 1
    assert lr.machines(ID1)["hd51"]["status"] == "failed"
    subject, body = lr.mails[-1]
    assert "nicht gestartet" in subject and "zu wenig Platz" in body
    assert "[build] hd51 fehlgeschlagen" in body


def test_a_dry_run_leaves_containers_alone(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        lambda cfg, machine: pytest.fail("container removed"))
    assert lr.run(ID1, dry_run=True) == 0


def test_a_container_that_stays_fails_its_machine_and_keeps_its_tmpdir(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    cleaned = []
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        lambda cfg, machine: machine.machine != "hd51")
    monkeypatch.setattr("tuxbox_release.runner.cleanup_tmpdir",
                        lambda cfg, machine: cleaned.append(machine.machine))
    assert lr.run(ID1) == 2
    entry = lr.machines(ID1)["hd51"]
    assert entry["status"] == "failed"
    name = container_name(lr.cfg, Machine("hd51", "hd51"))
    assert name.startswith("tuxbox-build-hd51-")
    assert entry["reason"] == (f"Container {name} laeuft noch und liess sich "
                               f"nicht entfernen")
    # hd60's leftover goes before the space check, its own after its build.
    assert cleaned == ["hd60", "hd60"]
    assert ("build", "hd51") not in lr.events
    assert lr.line.pointer == {"hd60": ID1}
    [(title, body, _)] = lr.issues
    assert title == "[build] hd51 fehlgeschlagen" and ID1 in body


def test_the_docker_calls_of_a_run_name_the_container_of_its_work_root(
        tmp_path, monkeypatch):
    from tuxbox_release import build
    lr = LineRun(tmp_path, monkeypatch)
    calls = []

    def docker(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    monkeypatch.setattr("tuxbox_release.build.subprocess.run", docker)
    monkeypatch.setattr("tuxbox_release.runner.remove_container",
                        build.remove_container)
    monkeypatch.setattr("tuxbox_release.runner.build_machine",
                        build.build_machine)
    assert lr.run(ID1) == 0
    for machine in lr.cfg.machines:
        name = container_name(lr.cfg, machine)
        assert name.startswith(f"tuxbox-build-{machine.machine}-")
        mine = [cmd for cmd in calls if name in cmd
                or f"name=^/{name}$" in cmd]
        assert [cmd[:2] for cmd in mine] == [["docker", "rm"],
                                             ["docker", "ps"],
                                             ["docker", "run"]]
        assert mine[0] == ["docker", "rm", "-f", name]
        assert mine[1] == ["docker", "ps", "-aq", "--filter",
                           f"name=^/{name}$"]
        assert mine[2][mine[2].index("--name") + 1] == name
    assert len(calls) == 6


# --- published releases stay whole ---------------------------------------------

def _gh_answers(monkeypatch, *answers) -> list:
    """gh as the release lookup sees it: one answer per call, then the last."""
    seen = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        returncode, out, err = answers[min(len(seen), len(answers)) - 1]
        return subprocess.CompletedProcess(cmd, returncode, out, err)
    monkeypatch.setattr(publish_mod.subprocess, "run", fake_run)
    monkeypatch.setattr("tuxbox_release.runner.lookup_release",
                        publish_mod.lookup_release)
    return seen


RELEASE_LISTING = json.dumps({"isDraft": False, "assets": [
    {"name": "tuxbox-image-hd51-4.0.35.500-20261001_multi.zip"},
    {"name": "tuxbox-image-hd60-4.0.35.500-20261001_multi.zip"},
    {"name": "SHA256SUMS"}]})


def test_a_partial_rerun_leaves_a_complete_published_release_untouched(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.build_rc["hd60"] = 1
    _gh_answers(monkeypatch, (0, RELEASE_LISTING, ""))
    assert lr.run(ID1) == 2
    assert lr.published == [], "the release was touched"
    assert lr.line.pointer == {"hd51": ID1}, "the feed was not released"
    assert not (lr.cfg.archive_root / ID1).exists()
    phases = {p["phase"]: p for p in last_state(lr.cfg.state_dir)["phases"]}
    assert phases["publish"]["status"] == "kept"
    assert phases["publish"]["release_kept_for"] == ["hd60"]
    assert phases["finish"]["status"] == "ok"
    # The month has its release; the dead man's switch stays quiet.
    assert deadman_message(last_state(lr.cfg.state_dir, mode="image"),
                           date(2026, 11, 20)) is None
    subject, body = lr.mails[-1]
    assert "v4.0.35.501-2026.11" in subject
    assert "hd60" in body and "unveraendert" in body
    assert "noch offen" not in body


def test_a_failed_release_lookup_leaves_the_release_alone(tmp_path,
                                                          monkeypatch):
    # GitHub answers no attempt, so nothing is uploaded, edited or pruned.
    lr = LineRun(tmp_path, monkeypatch)
    lr.build_rc["hd60"] = 1
    seen = _gh_answers(monkeypatch, (1, "", "HTTP 502: Bad Gateway"))
    assert lr.run(ID1) == 2
    assert {tuple(cmd[:3]) for cmd in seen} == {("gh", "release", "view")}
    assert lr.published == []
    assert lr.line.pointer == {"hd51": ID1}
    phases = {p["phase"]: p for p in last_state(lr.cfg.state_dir)["phases"]}
    assert phases["publish"]["status"] == "kept"
    assert "HTTP 502" in phases["publish"]["release_lookup_failed"]
    # Whether the month has its image release is unknown: not a finished
    # month for the dead man's switch.
    assert phases["finish"]["status"] == "release-open"
    assert deadman_message(last_state(lr.cfg.state_dir, mode="image"),
                           date(2026, 11, 20)) is not None
    subject, body = lr.mails[-1]
    assert "nicht aktualisiert" in subject
    assert "liess sich nicht abfragen" in body and "unveraendert" in body
    assert ("Das Image-Release des Monats ist damit noch offen. Sobald "
            "GitHub antwortet, ohne neuen Bau fertigstellen:\n\n"
            f"    tuxbox-release publish --run {ID1}\n") in body


def test_a_release_lookup_that_fails_once_is_repeated(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.build_rc["hd60"] = 1
    _gh_answers(monkeypatch, (1, "", "HTTP 502: Bad Gateway"),
                (0, RELEASE_LISTING, ""))
    assert lr.run(ID1) == 2
    assert lr.published == [], "the release was touched"
    assert lr.publish_phase(ID1)["release_kept_for"] == ["hd60"]
    assert last_state(lr.cfg.state_dir)["phases"][-1]["status"] == "ok"


def test_a_release_not_found_is_created_as_before(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    _gh_answers(monkeypatch, (1, "", "release not found"))
    assert lr.run(ID1) == 0
    [release] = lr.published
    assert _asset_names(release) == ["SHA256SUMS", "manifest-hd51.json",
                                     "manifest-hd60.json",
                                     "tuxbox-image-hd51_multi.zip",
                                     "tuxbox-image-hd60_multi.zip"]


# --- an image release is finished without a build ------------------------------

def _on_github(lr: LineRun, monkeypatch) -> FakeGitHub:
    """Let lr publish into a fake GitHub instead of recording the call."""
    github = FakeGitHub(lr.cfg.publish_repo)
    github.install(monkeypatch)
    for name in ("publish", "lookup_release", "published_releases"):
        monkeypatch.setattr(f"tuxbox_release.runner.{name}",
                            getattr(publish_mod, name))
    return github


def _refused_run(tmp_path: Path, monkeypatch, *words: str,
                 **kw) -> tuple[LineRun, FakeGitHub]:
    """Run ID1, which GitHub fails for good in the call that carries words;
    after that it answers again."""
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    github.fail(*(words or ("upload", "image-hd60")), times=ATTEMPTS)
    assert lr.run(ID1, aborts=True, **kw) == 1
    return lr, github


def _state(lr: LineRun, build_id: str = ID1) -> dict:
    return json.loads((lr.cfg.state_dir / f"{build_id}.json").read_text())


def _archived(lr: LineRun, build_id: str = ID1) -> dict[str, bytes]:
    root = lr.cfg.archive_root / build_id
    return ({path.name: path.read_bytes() for path in root.iterdir()}
            if root.is_dir() else {})


def _nothing_done(lr: LineRun, github: FakeGitHub, match: str,
                  build_id: str = ID1) -> None:
    """finish_release refuses with match; GitHub was not even asked."""
    files = {path: path.read_bytes()
             for path in sorted(lr.cfg.state_dir.glob("*.json"))}
    calls = len(github.calls)
    with pytest.raises(RuntimeError, match=match):
        finish_release(lr.cfg, build_id)
    assert github.calls[calls:] == []
    assert files == {path: path.read_bytes()
                     for path in sorted(lr.cfg.state_dir.glob("*.json"))}


def test_a_release_finished_later_equals_an_undisturbed_one(tmp_path,
                                                            monkeypatch):
    # One box of every kind: with a change, without one, not built, held.
    outcomes = []
    for refused in (False, True):
        lr = LineRun(tmp_path / str(refused), monkeypatch, unique_images=True,
                     machines=("hd51", "hd60", "h7", "multiboxse"))
        github = _on_github(lr, monkeypatch)
        assert lr.run(ID1) == 0
        github.only_release().tag = "v4.0.35.501-2026.10"
        lr.specs["hd51"] = _spec(a="1.1-r0", extra=[
            {"name": "new", "version": "1.0-r0"}])
        lr.specs["multiboxse"] = _spec(b=None)
        lr.build_rc["h7"] = 1
        if refused:
            github.fail("upload", "image-hd60", times=ATTEMPTS)
            assert lr.run(ID2, aborts=True) == 1
            assert github.releases[-1].draft
            before = list(lr.events), dict(lr.line.pointer), len(lr.mails)
            assert (f"https://github.com/{lr.cfg.publish_repo}/releases/tag/"
                    f"v4.0.35.501-2026.11") in finish_release(lr.cfg, ID2)
            assert before == (lr.events, lr.line.pointer, len(lr.mails)), \
                "something was built, sent to the line or mailed"
        else:
            assert lr.run(ID2) == 2
        phase = lr.publish_phase(ID2)
        outcomes.append((github.releases, _archived(lr, ID2), {
            key: phase[key] for key in ("status", "tag", "url",
                                        "notes_baseline")}))
    assert outcomes[0] == outcomes[1]
    (_, release), archived, phase = outcomes[1]
    assert not release.draft and phase["status"] == "ok"
    assert "| hd51 | 1 | 1 | 0 | libs 1 · multimedia 1 |" in release.notes, \
        release.notes
    assert "**Nicht gebaut:** h7" in release.notes
    assert "**Ohne Image:** multiboxse" in release.notes
    assert archived.keys() >= release.assets.keys()


def test_finishing_a_release_says_what_it_uploads_before_it_does(
        tmp_path, monkeypatch, capsys):
    # The upload takes minutes, and somebody waits for the command.
    lr, _ = _refused_run(tmp_path, monkeypatch)
    said = []
    monkeypatch.setattr("tuxbox_release.runner.lookup_release",
                        lambda *args: said.append(capsys.readouterr().out) or
                        publish_mod.lookup_release(*args))
    finish_release(lr.cfg, ID1)
    assert "v4.0.35.501-2026.11" in said[0] and "5 Dateien" in said[0]


def test_a_finished_release_closes_the_month(tmp_path, monkeypatch):
    lr, github = _refused_run(tmp_path, monkeypatch)
    assert deadman_message(_state(lr), date(2026, 11, 20)) is not None
    finish_release(lr.cfg, ID1)
    state = _state(lr)
    assert [(p["phase"], p["status"]) for p in state["phases"]][-3:] == [
        ("publish", "failed"), ("publish", "ok"), ("finish", "ok")]
    assert release_gap(state) == ""
    assert deadman_message(state, date(2026, 11, 20)) is None
    assert not lr.tmp.joinpath("shutdown").exists(), \
        "a command given by hand powers the host off"
    # A second time there is nothing left to do, and nothing is asked.
    calls = len(github.calls)
    assert "nichts offen" in finish_release(lr.cfg, ID1)
    assert len(github.calls) == calls and _state(lr) == state


def test_finishing_an_earlier_run_leaves_last_json_alone(tmp_path,
                                                         monkeypatch):
    # It shows the newest run, which may have ended weeks after this one.
    lr, _ = _refused_run(tmp_path, monkeypatch)
    lr.run(ID2, packages_only=True, aborts=True)
    last = lr.cfg.state_dir / "last.json"
    newest = last.read_bytes()
    assert json.loads(newest)["build_id"] == ID2
    finish_release(lr.cfg, ID1)
    assert last.read_bytes() == newest


def test_a_run_killed_while_publishing_is_finished(tmp_path, monkeypatch):
    # Nothing closes the phase of a run that was killed.
    lr = LineRun(tmp_path, monkeypatch)

    class Killed(BaseException):
        pass

    def killed(*args, **kw):
        raise Killed
    github = _on_github(lr, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner.publish", killed)
    with pytest.raises(Killed):
        lr.run(ID1)
    assert lr.publish_phase(ID1)["status"] == "running"
    monkeypatch.setattr("tuxbox_release.runner.publish", publish_mod.publish)
    finish_release(lr.cfg, ID1)
    assert not github.only_release().draft
    assert {p["status"] for p in _state(lr)["phases"]} == {"ok"}


def test_the_mail_of_a_run_without_its_release_names_the_command(
        tmp_path, monkeypatch):
    lr, _ = _refused_run(tmp_path, monkeypatch)
    [(subject, body)] = lr.mails
    assert "abgebrochen" in subject and "HTTP 502" in body
    assert "v4.0.35.501-2026.11" in body
    assert f"    tuxbox-release publish --run {ID1}\n" in body


def test_a_run_that_prepared_no_release_names_no_command(tmp_path,
                                                         monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)

    def full(*args):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("tuxbox_release.runner.write_sha256sums", full)
    assert lr.run(ID1, aborts=True) == 1
    assert "publish --run" not in lr.mails[-1][1]


def test_a_release_left_open_is_finished_when_github_answers(tmp_path,
                                                             monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    github = _on_github(lr, monkeypatch)
    github.fail("view", times=ATTEMPTS)
    assert lr.run(ID1) == 2
    assert github.releases == [] and lr.publish_phase(ID1)["status"] == "kept"
    finish_release(lr.cfg, ID1)
    assert not github.only_release().draft
    assert github.only_release().assets.keys() <= _archived(lr).keys()
    assert deadman_message(_state(lr), date(2026, 11, 20)) is None


def test_a_release_left_for_another_machine_is_not_open(tmp_path,
                                                        monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    assert lr.run(ID1) == 0
    lr.build_rc["hd60"] = 1
    assert lr.run(ID2) == 2
    assert lr.publish_phase(ID2)["release_kept_for"] == ["hd60"]
    calls = len(github.calls)
    assert "nichts offen" in finish_release(lr.cfg, ID2)
    assert len(github.calls) == calls


def test_a_release_that_got_other_machines_meanwhile_is_left(tmp_path,
                                                             monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    lr.build_rc["hd60"] = 1
    github = _on_github(lr, monkeypatch)
    github.fail("view", times=ATTEMPTS)
    assert lr.run(ID1) == 2
    tag = _state(lr)["release"]["tag"]
    github.releases.append(FakeRelease(tag, draft=False, assets={
        "tuxbox-image-hd60-4.0.35.501-1_multi.zip": b"image hd60"}))
    with pytest.raises(RuntimeError, match="Nichts geaendert: .*enthaelt "
                                           "Images von hd60"):
        finish_release(lr.cfg, ID1)
    assert list(github.only_release().assets) == [
        "tuxbox-image-hd60-4.0.35.501-1_multi.zip"]
    # The month has its release, as when the run itself leaves it.
    phase = lr.publish_phase(ID1)
    assert (phase["status"], phase["tag"], phase["release_kept_for"]) == (
        "kept", tag, ["hd60"])
    assert _state(lr)["phases"][-1]["status"] == "ok"
    assert deadman_message(_state(lr), date(2026, 11, 20)) is None
    calls = len(github.calls)
    assert "nichts offen" in finish_release(lr.cfg, ID1)
    assert len(github.calls) == calls


def test_a_command_that_github_does_not_answer_leaves_the_release_open(
        tmp_path, monkeypatch):
    lr, github = _refused_run(tmp_path, monkeypatch)
    state = _state(lr)
    github.fail("view", times=ATTEMPTS)
    with pytest.raises(RuntimeError, match="Nichts geaendert: .*HTTP 502"):
        finish_release(lr.cfg, ID1)
    assert _state(lr) == state
    finish_release(lr.cfg, ID1)
    assert not github.only_release().draft


def test_a_command_that_fails_leaves_the_release_open(tmp_path, monkeypatch):
    lr, github = _refused_run(tmp_path, monkeypatch)
    state = _state(lr)
    github.fail("upload", "SHA256SUMS", times=ATTEMPTS)
    with pytest.raises(GhError, match="HTTP 502"):
        finish_release(lr.cfg, ID1)
    assert _state(lr) == state and github.only_release().draft
    finish_release(lr.cfg, ID1)
    assert not github.only_release().draft


@pytest.mark.parametrize("prerelease", [False, True])
def test_a_draft_run_is_finished_as_a_draft(tmp_path, monkeypatch,
                                            prerelease):
    lr, github = _refused_run(tmp_path, monkeypatch, keep_draft=True)
    lr.cfg = Config(**{**lr.cfg.__dict__, "prerelease": prerelease})
    done = finish_release(lr.cfg, ID1)
    assert "not published" in done and "Vorabversion" not in done
    assert github.only_release().draft
    assert len(github.only_release().assets) == 5
    assert release_gap(_state(lr)) == ""


def test_a_draft_run_leaves_a_release_that_is_out_alone(tmp_path,
                                                        monkeypatch):
    # Its images are the ones people download; a candidate with the same
    # number is only meant to be looked at.
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    assert lr.run(ID1) == 0
    out = copy.deepcopy(github.only_release())
    lr.specs["hd51"] = _spec(a="1.1-r0")
    assert lr.run(ID2, keep_draft=True) == 2
    assert github.releases == [out]
    assert lr.line.pointer["hd51"] == ID2, "the feed was not released"
    subject, body = lr.mails[-1]
    assert "nicht aktualisiert" in subject
    assert "ist schon veroeffentlicht" in body and "--keep-draft" in body
    assert "unveraendert" in body and "noch offen" not in body
    calls = len(github.calls)
    assert "nichts offen" in finish_release(lr.cfg, ID2)
    assert len(github.calls) == calls


def test_a_draft_run_is_not_finished_into_a_release_that_is_out(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    assert lr.run(ID1) == 0
    out = copy.deepcopy(github.only_release())
    github.fail("view", times=ATTEMPTS)
    assert lr.run(ID2, keep_draft=True) == 2
    assert release_gap(_state(lr, ID2)) == "release"
    with pytest.raises(RuntimeError, match="Nichts geaendert: .*ist schon "
                                           "veroeffentlicht"):
        finish_release(lr.cfg, ID2)
    assert github.releases == [out]
    assert release_gap(_state(lr, ID2)) == ""


def test_a_second_candidate_replaces_the_draft_of_the_first(tmp_path,
                                                            monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    for build_id in (ID1, ID2):
        assert lr.run(build_id, keep_draft=True) == 0
        release = github.only_release()
        assert release.draft and len(release.assets) == 5
        assert sum(build_id in name for name in release.assets) == 2


def test_a_draft_published_by_hand_is_completed(tmp_path, monkeypatch):
    # The files in it are the run's own, so nothing of others is replaced.
    lr, github = _refused_run(tmp_path, monkeypatch, keep_draft=True)
    github.only_release().draft = False
    done = finish_release(lr.cfg, ID1)
    assert not github.only_release().draft
    assert len(github.only_release().assets) == 5
    assert "/releases/tag/v4.0.35.501-2026.11" in done
    assert "not published" not in done
    assert release_gap(_state(lr)) == ""


def test_a_prerelease_is_finished_as_one_and_said_so(tmp_path, monkeypatch):
    lr, github = _refused_run(tmp_path, monkeypatch)
    lr.cfg = Config(**{**lr.cfg.__dict__, "prerelease": True})
    assert "Vorabversion" in finish_release(lr.cfg, ID1)
    assert github.only_release().prerelease


@pytest.mark.parametrize("name, damage", [
    (f"tuxbox-image-hd51-4.0.35.501-{ID1}_multi.zip",
     lambda path: path.write_bytes(b"image")),
    (f"tuxbox-image-hd60-4.0.35.501-{ID1}_multi.zip",
     lambda path: path.unlink()),
    ("manifest-hd51.json", lambda path: path.write_text("{}")),
    ("manifest-hd60.json", lambda path: path.unlink()),
    ("SHA256SUMS", lambda path: path.unlink()),
    ("SHA256SUMS", lambda path: path.write_text("")),
    ("SHA256SUMS", lambda path: path.write_text("kaputt\n")),
    ("SHA256SUMS", lambda path: path.write_text(
        path.read_text().split("\n", 1)[1])),
], ids=["changed image", "missing image", "changed manifest",
        "missing manifest", "no list", "empty list", "unreadable list",
        "short list"])
def test_only_the_files_the_run_prepared_are_published(tmp_path, monkeypatch,
                                                       name, damage):
    lr, github = _refused_run(tmp_path, monkeypatch)
    damage(lr.cfg.artifacts_dir / ID1 / "images" / name)
    _nothing_done(lr, github, "die SHA256SUMS nennt")


def test_a_later_release_is_not_replaced_by_an_earlier_run(tmp_path,
                                                           monkeypatch):
    lr, github = _refused_run(tmp_path, monkeypatch)
    # Neither of these prepared a release.
    lr.run(ID2, packages_only=True, aborts=True)
    lr.run(ID3, dry_run=True, aborts=True)
    later = BuildState(lr.cfg.state_dir, ID4)
    later.finish("update", "failed")
    github.fail("upload", "image-hd60", times=ATTEMPTS)
    assert lr.run(ID5, aborts=True) == 1
    _nothing_done(lr, github, ID5)
    finish_release(lr.cfg, ID5)
    _nothing_done(lr, github, ID5)
    (lr.cfg.state_dir / f"{ID5}.json").unlink()
    finish_release(lr.cfg, ID1)


@pytest.mark.parametrize("candidate", [True, False])
def test_a_later_run_that_put_nothing_out_is_not_in_the_way(
        tmp_path, monkeypatch, candidate):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    assert lr.run(ID1) == 0
    github.fail("upload", "image-hd60", times=ATTEMPTS)
    assert lr.run(ID2, aborts=True) == 1
    # Both leave the published release as it is.
    if not candidate:
        lr.build_rc["hd60"] = 1
    assert lr.run(ID3, keep_draft=candidate, aborts=True) == 2
    assert lr.publish_phase(ID3)["release_kept_for"]
    finish_release(lr.cfg, ID2)
    assert len(github.only_release().assets) == 5
    assert sum(ID2 in name for name in github.only_release().assets) == 2


def _stays_in_the_way(lr: LineRun, github: FakeGitHub) -> None:
    """Somebody publishes the draft ID2 began to fill: that run leaves it
    alone from then on, and ID1 is refused."""
    release = github.only_release()
    assert any(ID2 in name for name in release.assets)
    release.draft = False
    before = copy.deepcopy(release)
    with pytest.raises(RuntimeError, match="Nichts geaendert"):
        finish_release(lr.cfg, ID2)
    with pytest.raises(RuntimeError, match=f"Der spaetere Lauf {ID2}"):
        finish_release(lr.cfg, ID1)
    assert github.only_release() == before


def test_a_later_run_that_began_the_release_stays_in_the_way(tmp_path,
                                                             monkeypatch):
    lr, github = _refused_run(tmp_path, monkeypatch)
    github.fail("upload", "image-hd60", times=ATTEMPTS)
    assert lr.run(ID2, keep_draft=True, aborts=True) == 1
    _stays_in_the_way(lr, github)


def test_a_later_run_killed_in_its_upload_stays_in_the_way(tmp_path,
                                                           monkeypatch):
    # Nothing closed the phase of that run; finish_release finds it open.
    lr, github = _refused_run(tmp_path, monkeypatch)

    class Killed(BaseException):
        pass

    def killed(cmd, **kwargs):
        if "upload" in cmd and any("image-hd60" in arg for arg in cmd):
            raise Killed
        return github.run(cmd, **kwargs)
    monkeypatch.setattr(publish_mod.subprocess, "run", killed)
    with pytest.raises(Killed):
        lr.run(ID2, keep_draft=True)
    github.install(monkeypatch)
    assert lr.publish_phase(ID2)["status"] == "running"
    _stays_in_the_way(lr, github)


@pytest.mark.parametrize("text", [
    "{", '{"release": {}, "phases": [1]}', '{"release": {}, "phases": null}'])
def test_a_later_run_with_an_unreadable_state_may_have_a_release(
        tmp_path, monkeypatch, text):
    lr, github = _refused_run(tmp_path, monkeypatch)
    (lr.cfg.state_dir / f"{ID2}.json").write_text(text)
    _nothing_done(lr, github, f"{ID2}.json ist nicht lesbar")


def test_an_image_of_a_feed_that_was_rolled_back_is_not_published(
        tmp_path, monkeypatch):
    # The image has the packages that were taken back from the boxes.
    lr, github = _refused_run(tmp_path, monkeypatch)
    lr.store("hd51").set_rollback("20261015T060000Z")
    _nothing_done(lr, github, "hd51.*zurueckgedreht")


def _rolled_back(lr: LineRun, build_id: str, generation: str) -> list[str]:
    """Take hd51 back to generation, as build_id; returns the warnings."""
    warnings: list[str] = []
    lr.mp.setattr("tuxbox_release.runner.new_build_id", lambda: build_id)
    assert runner_module.rollback_feed(
        lr.cfg, "hd51", generation, date(2026, 11, 5),
        warn=warnings.append) == build_id
    assert lr.line.pointer["hd51"] == build_id
    return warnings


def _open_release(tmp_path: Path, monkeypatch,
                  version: str = "1.1-r0") -> tuple[LineRun, FakeGitHub]:
    """ID1 releases the packages of hd51. ID2, an image run, builds a in
    version, releases it to the line, and GitHub refuses its images."""
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    assert lr.run(ID1, packages_only=True) == 0
    lr.specs["hd51"] = _spec(a=version)
    github.fail("upload", "image-hd51", times=ATTEMPTS)
    assert lr.run(ID2, aborts=True) == 1
    return lr, github


def test_an_image_stays_refused_when_the_line_goes_on_after_a_rollback(
        tmp_path, monkeypatch):
    # The next approved feed ends the hold; the image still has what the
    # rollback took back.
    lr, github = _open_release(tmp_path, monkeypatch)
    [withdrawn] = _rolled_back(lr, ID3, ID1)
    assert ID2 in withdrawn and _state(lr, ID2)["release"]["tag"] in withdrawn
    _nothing_done(lr, github, f"hd51.*{ID1} zurueckgedreht", ID2)
    lr.specs["hd51"] = _spec(a="1.2-r0")
    lr.run(ID4, packages_only=True, aborts=True)
    runner_module.release_held(lr.cfg, "hd51", ID4,
                               lr.machines(ID4)["hd51"]["fingerprint"],
                               date(2026, 11, 5))
    assert lr.store("hd51").rollback() == ""
    _nothing_done(lr, github, f"(?s)hd51.*{ID1} zurueckgedreht.*neuen Lauf",
                  ID2)


@pytest.mark.parametrize("version, generation", [("1.1-r0", ID2),
                                                 ("1.0-r0", ID1)],
                         ids=["its own", "the one it left unchanged"])
def test_an_image_goes_out_after_a_rollback_to_its_own_packages(
        tmp_path, monkeypatch, version, generation):
    lr, github = _open_release(tmp_path, monkeypatch, version)
    assert lr.machines(ID2)["hd51"]["generation"] == generation
    lr.specs["hd51"] = _spec(a="1.2-r0")
    assert lr.run(ID3, packages_only=True, aborts=True) == 0
    assert _rolled_back(lr, ID4, generation) == []
    finish_release(lr.cfg, ID2)
    assert not github.only_release().draft


def test_a_withdrawn_release_is_named_once(tmp_path, monkeypatch):
    lr, _ = _open_release(tmp_path, monkeypatch)
    assert len(_rolled_back(lr, ID3, ID1)) == 1
    assert _rolled_back(lr, ID4, ID1) == []


def test_a_rollback_of_a_machine_without_an_image_refuses_nothing(
        tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, unique_images=True)
    github = _on_github(lr, monkeypatch)
    assert lr.run(ID1, packages_only=True) == 0
    lr.line.fail_upload.add("hd51")
    lr.specs["hd51"] = _spec(a="1.1-r0")
    github.fail("upload", "image-hd60", times=ATTEMPTS)
    assert lr.run(ID2, aborts=True) == 1
    lr.line.fail_upload.clear()
    assert _rolled_back(lr, ID3, ID1) == []
    finish_release(lr.cfg, ID2)
    assert not github.only_release().draft


def test_a_rollback_that_fails_withdraws_the_image_with_the_hold(
        tmp_path, monkeypatch):
    # The line may serve the old packages all the same.
    lr, github = _open_release(tmp_path, monkeypatch)
    lr.line.fail_upload.add("hd51")
    with pytest.raises(RuntimeError, match="Feed-Upload hd51"):
        _rolled_back(lr, ID3, ID1)
    lr.store("hd51").clear_rollback()
    _nothing_done(lr, github, f"hd51.*{ID1} zurueckgedreht", ID2)


def test_a_rollback_goes_on_when_a_run_cannot_be_marked(tmp_path,
                                                        monkeypatch):
    lr, github = _open_release(tmp_path, monkeypatch)

    def full(*args, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr("tuxbox_release.runner.update_run", full)
    [warning] = _rolled_back(lr, ID3, ID1)
    assert ID2 in warning and "No space left on device" in warning
    assert release_gap(_state(lr, ID2)) == "release"
    # The hold is there all the same.
    _nothing_done(lr, github, f"hd51.*{ID1} zurueckgedreht", ID2)


@pytest.mark.parametrize("text", [
    "{", "[]", '{"release": null}', '{"release": {"released": ["hd51"]}}',
    '{"release": {"released": ["hd51"]}, "phases": [1]}',
    '{"release": {"released": ["hd51"]}, "machines": {"hd51": 1}}'])
def test_a_rollback_goes_on_beside_a_damaged_state(tmp_path, monkeypatch,
                                                   text):
    lr, _ = _open_release(tmp_path, monkeypatch)
    path = lr.cfg.state_dir / f"{ID2}.json"
    path.write_text(text)
    [warning] = _rolled_back(lr, ID3, ID1)
    assert ID2 in warning
    assert path.read_text() == text


def test_a_rollback_leaves_the_state_of_a_finished_release_alone(tmp_path,
                                                                 monkeypatch):
    lr, _ = _open_release(tmp_path, monkeypatch)
    finish_release(lr.cfg, ID2)
    state = _state(lr, ID2)
    assert _rolled_back(lr, ID3, ID1) == []
    assert _state(lr, ID2) == state


@pytest.mark.parametrize("kw", [{"packages_only": True}, {"dry_run": True}],
                         ids=["packages", "dry run"])
def test_a_run_without_a_release_has_nothing_to_finish(tmp_path, monkeypatch,
                                                       kw):
    lr = LineRun(tmp_path, monkeypatch)
    github = _on_github(lr, monkeypatch)
    assert lr.run(ID1, **kw) == 0
    _nothing_done(lr, github, "kein Image-Release vorbereitet")


@pytest.mark.parametrize("change", [
    lambda release: release.pop("held"),
    lambda release: release.update(platform="wrynose")],
    ids=["less", "more"])
def test_a_release_prepared_by_another_version_is_refused(tmp_path,
                                                          monkeypatch, change):
    lr, github = _refused_run(tmp_path, monkeypatch)
    release = _state(lr)["release"]
    change(release)
    BuildState(lr.cfg.state_dir, ID1).set("release", release)
    _nothing_done(lr, github, "anderen Fassung der Automatik")


def test_an_unknown_run_has_nothing_to_finish(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    _nothing_done(lr, _on_github(lr, monkeypatch), "unbekannt")
    assert not (lr.cfg.state_dir / f"{ID1}.json").exists()


def test_a_missing_archive_copy_is_made_later(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    github = _on_github(lr, monkeypatch)
    with monkeypatch.context() as patch:
        _archive_fails(patch)
        assert lr.run(ID1) == 0
        assert _archived(lr) == {}
        _nothing_done(lr, github, "No space left on device")
    calls = len(github.calls)
    assert "archiviert" in finish_release(lr.cfg, ID1)
    assert len(github.calls) == calls, "GitHub was asked for a local copy"
    assert _archived(lr).keys() >= {
        *github.only_release().assets, "packages-hd51.txt",
        "sections-hd51.txt", "tuxbox-image-hd51.tuxbox.manifest"}
    # The entry of the release itself says so, not one beside it.
    [phase] = [p for p in _state(lr)["phases"] if p["phase"] == "publish"]
    assert phase["tag"] in phase["url"] and phase["archive_error"] == ""
    assert release_gap(_state(lr)) == ""
    assert "nichts offen" in finish_release(lr.cfg, ID1)


def test_a_release_finished_without_its_archive_copy_says_so(tmp_path,
                                                             monkeypatch):
    lr, github = _refused_run(tmp_path, monkeypatch)
    with monkeypatch.context() as patch:
        _archive_fails(patch)
        with pytest.raises(RuntimeError, match=r"(?s)releases/tag/v4\.0\.35"
                                               r"\.501-2026\.11.*No space"):
            finish_release(lr.cfg, ID1)
    assert not github.only_release().draft
    state = _state(lr)
    assert release_gap(state) == "archive"
    assert deadman_message(state, date(2026, 11, 20)) is None
    finish_release(lr.cfg, ID1)
    assert _archived(lr) and release_gap(_state(lr)) == ""


# --- text that becomes public ---------------------------------------------------

def test_public_issues_carry_no_private_names_or_secrets(tmp_path,
                                                        monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    mirror = lr.cfg.work_root / "mirror" / "sstate"
    lr.cfg = Config(**{**lr.cfg.__dict__,
                       "feed_dest": "builder@feed-host:/srv/feed/",
                       "mirrors": (str(mirror),)})
    lr.build_rc["hd51"] = 1
    lr.log_text["hd51"] = (
        f"ERROR: fetching {mirror}/ab/sstate.tgz failed\n"
        "ERROR: ssh: connect to host feed-host port 22: Connection refused\n"
        "ERROR: rsync to builder@feed-host:/srv/feed/4.0/ failed\n"
        'ERROR: export PASSWORD="two words secret" failed\n'
        "ERROR: tool --token abc123 failed\n"
        "ERROR: clone https://user:s3cr3t@git.example.org/x failed\n")
    lr.line.fail_upload.add("hd60")
    assert lr.run(ID1) == 1
    titles = sorted(title for title, _, _ in lr.issues)
    assert titles == ["[build] hd51 fehlgeschlagen",
                      "[feed] hd60 fehlgeschlagen"]
    bodies = "\n".join(body for _, body, _ in lr.issues)
    for private in ("feed-host", "builder@", "/srv/feed", str(tmp_path),
                    "two words", "abc123", "s3cr3t"):
        assert private not in bodies, private
    assert f"<work_root>/runs/{ID1}/hd51.log" in bodies
    assert "<feed-dest>" in bodies


def test_a_feed_failure_is_masked_before_issue_and_mail(tmp_path,
                                                        monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))

    def upload(cfg, machine, build_id, source, previous):
        raise RuntimeError(
            f"Feed-Upload {machine} fehlgeschlagen (10): rsync: failed to "
            f"connect to https://user:s3cr3t@feed.example.org/4.0/ "
            f"(password=\"a b\")")
    monkeypatch.setattr("tuxbox_release.runner.upload_generation", upload)
    assert lr.run(ID1, packages_only=True) == 2
    [(_, body, _)] = lr.issues
    [(_, mail)] = lr.mails
    error = lr.machines(ID1)["hd51"]["error"]
    for text in (body, mail, error):
        assert "s3cr3t" not in text and "a b" not in text
        assert "https://***@feed.example.org" in text


def test_two_machines_held_alike_get_an_issue_each(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch)
    entry = {"a": {"version": "9.0-r0", "sha256": "0" * 64,
                   "filename": "a_9.0-r0_all.ipk", "architecture": "all"}}
    lr.hold("hd51", entry)
    lr.hold("hd60", entry)
    assert lr.run(ID1) == 1
    machines = lr.machines(ID1)
    assert machines["hd51"]["fingerprint"] == machines["hd60"]["fingerprint"]
    [(_, _, first), (_, _, second)] = lr.issues
    assert first != second


def test_a_critical_log_issue_says_where_the_report_is(tmp_path, monkeypatch):
    lr = LineRun(tmp_path, monkeypatch, machines=("hd51",))

    def scan(cfg, machine, dest):
        report = dest / f"build-log-scan-{machine.machine}.md"
        report.write_text("# Build Log Scan\n")
        return report, 2
    monkeypatch.setattr("tuxbox_release.runner.scan_build_log", scan)
    lr.run(ID1, packages_only=True)
    [(title, body, _)] = lr.issues
    assert title == "[build-log-critical] hd51"
    assert "im Archiv des Laufs" not in body
    assert f"<artifacts>/{ID1}/images/build-log-scan-hd51.md" in body
    assert str(tmp_path) not in body


# --- the checkout must be what the run claims to build -------------------------

def _git_answers(monkeypatch, failing: str = "", submodules: str = "",
                 automation: tuple = (TREE_A, TREE_A), times: int = 99):
    """A fake checkout. The call failing fails the first times it is made.
    automation holds the tree of the directory automation before and after
    git pull; None where git cannot read it."""
    calls = []

    def fake(cmd, **kw):
        calls.append(cmd)
        joined = " ".join(cmd)
        rc = 1 if (failing and joined.startswith(failing) and
                   calls.count(cmd) <= times) else 0
        out = submodules if joined.startswith("git submodule status") else ""
        if joined == "git rev-parse HEAD":
            out = "deadbeef\n"
        if joined == "git rev-parse HEAD:automation":
            pulled = any(c[:2] == ["git", "pull"] for c in calls)
            tree = automation[pulled]
            # git rev-parse repeats an argument it cannot resolve.
            rc, out = ((128, "HEAD:automation\n") if tree is None
                       else (0, f"{tree}\n"))
        return subprocess.CompletedProcess(cmd, rc, out, "")
    monkeypatch.setattr("tuxbox_release.runner.subprocess.run", fake)
    return calls


@pytest.mark.parametrize("failing", ["git pull", "git submodule update"])
def test_a_failed_update_stops_the_run_before_any_build(tmp_path, monkeypatch,
                                                        failing):
    lr = LineRun(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner._update", _REAL_UPDATE)
    calls = _git_answers(monkeypatch, failing=failing)
    assert lr.run(ID1, aborts=True) == 1
    assert not [e for e in lr.events if e[0] == "build"]
    assert f"{failing} fehlgeschlagen (1), siehe " in lr.mails[-1][1]
    assert len([cmd for cmd in calls
                if " ".join(cmd).startswith(failing)]) == ATTEMPTS


@pytest.mark.parametrize("failing", ["git pull", "git submodule update"])
def test_an_update_that_fails_is_repeated(tmp_path, monkeypatch, failing):
    calls = _git_answers(monkeypatch, failing=failing, times=2,
                         submodules=" 1111111 poky (heads/kirkstone)\n")
    assert _REAL_UPDATE(make_config(tmp_path), tmp_path) == "deadbeef"
    assert len([cmd for cmd in calls
                if " ".join(cmd).startswith(failing)]) == 3


@pytest.mark.parametrize("line_start", ["+", "-", "U"])
def test_submodules_off_their_pin_stop_the_run(tmp_path, monkeypatch,
                                               line_start):
    lr = LineRun(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner._update", _REAL_UPDATE)
    _git_answers(monkeypatch, submodules=(
        " 1111111 poky (heads/kirkstone)\n"
        f"{line_start}2222222 meta-tuxbox (heads/master)\n"))
    assert lr.run(ID1, aborts=True) == 1
    assert not [e for e in lr.events if e[0] == "build"]
    assert "Submodule passen nicht zum Stand" in lr.mails[-1][1]


def test_a_clean_checkout_reports_its_commit(tmp_path, monkeypatch):
    calls = _git_answers(monkeypatch,
                         submodules=" 1111111 poky (heads/kirkstone)\n")
    cfg = make_config(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    assert _REAL_UPDATE(cfg, run_dir) == "deadbeef"
    assert [c[:3] for c in calls] == [
        ["git", "pull", "--rebase"], ["git", "submodule", "update"],
        ["git", "submodule", "status"], ["git", "rev-parse", "HEAD"]]


# --- a run whose update changed the automation starts over with it -------------

class Replaced(Exception):
    """Where the entry script would replace its process."""


def _automation_run(tmp_path: Path, monkeypatch, automation: tuple,
                    restarted: bool = False):
    """A LineRun over the fake checkout with the automation trees given,
    to be driven through the entry script's main.

    restarted sets the variable of a run that replaced itself. Returns
    the run, the entry script and the replacing calls it made. The stand-in
    for that call takes and gives back the run lock, as another run could
    at that moment, and raises Replaced: nothing after the real call runs
    in the old process.
    """
    lr = LineRun(tmp_path, monkeypatch)
    monkeypatch.setattr("tuxbox_release.runner._update", _REAL_UPDATE)
    monkeypatch.setattr("tuxbox_release.runner._automation_tree", _REAL_TREE)
    _git_answers(monkeypatch, automation=automation)
    if restarted:
        monkeypatch.setenv(RESTARTED_ENV, "1")
    else:
        monkeypatch.delenv(RESTARTED_ENV, raising=False)
    cli = _load_cli()
    monkeypatch.setattr(cli, "load_config",
                        lambda path, require_secrets: lr.cfg)
    monkeypatch.setattr(cli, "install_signal_handlers", lambda: None)
    replaced = []

    def replace(executable, args, env):
        with acquire_lock(lr.cfg.state_dir):
            pass
        replaced.append((executable, args, env))
        raise Replaced
    monkeypatch.setattr(cli, "_replace_process", replace)
    return lr, cli, replaced


def _phases(lr: LineRun) -> list[tuple[str, str]]:
    return [(p["phase"], p["status"])
            for p in last_state(lr.cfg.state_dir)["phases"]]


@pytest.mark.parametrize("argv", [
    ["run", "--env", "release.env"],
    ["--env", "release.env", "run", "--packages-only"],
    ["--dry-run", "run", "--env", "release.env"],
    ["run", "--keep-draft", "--env", "release.env"],
], ids=" ".join)
def test_a_run_whose_update_changed_the_automation_starts_over(
        tmp_path, monkeypatch, argv):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (TREE_A, TREE_B))
    with pytest.raises(Replaced):
        lr.run(ID1, cli=cli, argv=list(argv))
    assert replaced == [(sys.executable, [sys.executable, str(SCRIPT), *argv],
                         {**os.environ, RESTARTED_ENV: "1"})]
    state = last_state(lr.cfg.state_dir)
    assert state["build_id"] == ID1
    assert _phases(lr) == [("preflight", "ok"), ("update", "restart")]
    assert state["phases"][1]["commit"] == "deadbeef"
    assert state["machines"] == {}
    assert lr.events == [] and lr.mails == [] and lr.issues == []
    assert not (tmp_path / "shutdown").exists()
    assert not list(lr.cfg.runs_dir.glob("*/error.log"))


def test_the_output_is_flushed_before_the_process_is_replaced(tmp_path,
                                                              monkeypatch):
    lr, cli, _ = _automation_run(tmp_path, monkeypatch, (TREE_A, TREE_B))
    order = []

    class Stream(io.StringIO):
        def flush(self):
            order.append(self)
    out, err = Stream(), Stream()
    monkeypatch.setattr(cli, "sys", SimpleNamespace(
        executable=sys.executable, argv=sys.argv, stdout=out, stderr=err))

    def replace(executable, args, env):
        order.append("replace")
        raise Replaced
    monkeypatch.setattr(cli, "_replace_process", replace)
    with pytest.raises(Replaced):
        lr.run(ID1, cli=cli, argv=["run"])
    assert order[-1] == "replace"
    assert out in order and err in order


#: What the replacing call raises when the process cannot be replaced, and
#: the update's problem it becomes, with the credential masked.
EXEC_ERROR = OSError(8, "Exec format error: https://bot:geheim@example.org/x")
RESTART_FAILED = ("Neustart mit dem neuen Stand der Automatik fehlgeschlagen: "
                  "[Errno 8] Exec format error: https://***@example.org/x")


def _refused(executable, args, env):
    raise EXEC_ERROR


@pytest.mark.parametrize("argv, kind", [
    (["run"], "Monatsbuild"), (["run", "--packages-only"], "Paketlauf")],
    ids=["image", "packages"])
def test_a_restart_that_cannot_replace_the_process_fails_the_update(
        tmp_path, monkeypatch, capsys, argv, kind):
    lr, cli, _ = _automation_run(tmp_path, monkeypatch, (TREE_A, TREE_B))
    monkeypatch.setattr(cli, "_replace_process", _refused)
    assert lr.run(ID1, cli=cli, argv=argv) == 1
    _update_failed(lr, kind, RESTART_FAILED)
    assert capsys.readouterr().err == f"{RESTART_FAILED}\n"
    assert not (lr.cfg.state_dir / "run.lock").exists()
    with acquire_lock(lr.cfg.state_dir):
        pass


def test_a_failed_restart_whose_mail_fails_still_ends_with_status_1(
        tmp_path, monkeypatch, capsys):
    lr, cli, _ = _automation_run(tmp_path, monkeypatch, (TREE_A, TREE_B))
    monkeypatch.setattr(cli, "_replace_process", _refused)

    def refused_mail(cfg, subject, body):
        raise RuntimeError("msmtp endete mit 75: cannot connect")
    monkeypatch.setattr("tuxbox_release.runner.send_mail", refused_mail)
    assert lr.run(ID1, cli=cli, argv=["run", "--packages-only"]) == 1
    unsent = (f'Mail "{mail_subject("Paketlauf nicht gestartet")}" liess '
              f'sich nicht senden: msmtp endete mit 75: cannot connect')
    state = last_state(lr.cfg.state_dir)
    assert _phases(lr) == [("preflight", "ok"), ("update", "failed")]
    assert state["phases"][1]["problem"] == RESTART_FAILED
    assert state["mail_errors"] == [unsent]
    said = capsys.readouterr().err.splitlines()
    assert (said[0], said[-1]) == (RESTART_FAILED, unsent)
    assert len(said) == ATTEMPTS + 1
    assert lr.events == [] and lr.issues == []


def test_a_replacing_call_that_returns_fails_the_update(tmp_path,
                                                        monkeypatch, capsys):
    lr, cli, _ = _automation_run(tmp_path, monkeypatch, (TREE_A, TREE_B))
    monkeypatch.setattr(cli, "_replace_process",
                        lambda executable, args, env: None)
    other = []
    monkeypatch.setattr(cli, "_deadman", lambda cfg: other.append(cfg) or 0)
    assert lr.run(ID1, cli=cli, argv=["run", "--packages-only"]) == 1
    problem = ("Neustart mit dem neuen Stand der Automatik fehlgeschlagen: "
               "der Prozess wurde nicht ersetzt")
    _update_failed(lr, "Paketlauf", problem)
    assert capsys.readouterr().err == f"{problem}\n"
    assert other == [], "the run went on into another command"


@pytest.mark.parametrize("mail", ["delivered", "refused"])
def test_a_failed_restart_leaves_last_json_to_the_newest_writer(
        tmp_path, monkeypatch, mail):
    lr, cli, _ = _automation_run(tmp_path, monkeypatch, (TREE_A, TREE_B))
    last = lr.cfg.state_dir / "last.json"
    newer = b'{"build_id": "20261101T060001Z"}\n'

    def refused(executable, args, env):
        last.write_bytes(newer)  # another run, once the lock was free
        raise EXEC_ERROR
    monkeypatch.setattr(cli, "_replace_process", refused)
    if mail == "refused":
        monkeypatch.setattr("tuxbox_release.runner.send_mail",
                            lambda cfg, subject, body: 1 / 0)
    assert lr.run(ID1, cli=cli, argv=["run", "--packages-only"]) == 1
    assert last.read_bytes() == newer
    own = json.loads((lr.cfg.state_dir / f"{ID1}.json").read_text())
    assert [(p["phase"], p["status"]) for p in own["phases"]] == [
        ("preflight", "ok"), ("update", "failed")]
    assert own["phases"][1]["problem"] == RESTART_FAILED
    assert len(own.get("mail_errors", [])) == (mail == "refused")


def test_an_automation_unreadable_before_the_update_counts_as_changed(
        tmp_path, monkeypatch):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (None, TREE_B))
    with pytest.raises(Replaced):
        lr.run(ID1, cli=cli, argv=["run", "--packages-only"])
    assert len(replaced) == 1
    assert _phases(lr) == [("preflight", "ok"), ("update", "restart")]
    assert lr.events == [] and lr.mails == []


def test_a_signal_during_the_wait_for_a_new_build_id_fails_the_update(
        tmp_path, monkeypatch):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (TREE_A, TREE_B))
    aborted = "SIGTERM erhalten, Lauf abgebrochen"

    def interrupted(build_id):
        raise runner_module.RunAborted(aborted)
    monkeypatch.setattr("tuxbox_release.runner._await_next_build_id",
                        interrupted)
    assert lr.run(ID1, aborts=True, cli=cli,
                  argv=["run", "--packages-only"]) == 1
    assert replaced == []
    state = last_state(lr.cfg.state_dir)
    assert _phases(lr) == [("preflight", "ok"), ("update", "failed")]
    assert state["phases"][1]["error"] == aborted
    [(subject, body)] = lr.mails
    assert subject == mail_subject("Paketlauf abgebrochen")
    assert body.startswith(f"Lauf {ID1} brach ab:\n\n{aborted}\n\n")
    assert lr.events == [] and lr.issues == []


def test_main_without_arguments_restarts_with_those_of_the_command(
        tmp_path, monkeypatch):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (TREE_A, TREE_B))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "run", "--packages-only"])
    with pytest.raises(Replaced):
        lr.run(ID1, cli=cli, argv=None)
    [(_, args, _)] = replaced
    assert args == [sys.executable, str(SCRIPT), "run", "--packages-only"]


def test_the_restart_comes_before_the_check_for_an_unpublished_commit(
        tmp_path, monkeypatch):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (TREE_A, TREE_B))
    monkeypatch.setattr("tuxbox_release.runner.commit_is_published",
                        lambda checkout, commit: False)
    with pytest.raises(Replaced):
        lr.run(ID1, cli=cli, argv=["run"])
    assert len(replaced) == 1
    assert _phases(lr) == [("preflight", "ok"), ("update", "restart")]
    assert lr.mails == []


def test_an_update_outside_the_automation_lets_the_run_go_on(tmp_path,
                                                             monkeypatch):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (TREE_A, TREE_A))
    assert lr.run(ID1, cli=cli, argv=["run", "--packages-only"]) == 0
    assert replaced == []
    assert _phases(lr) == [("preflight", "ok"), ("update", "ok"),
                           ("build", "ok"), ("collect", "ok"),
                           ("publish", "ok"), ("finish", "ok")]
    assert [e for e in lr.events if e[0] == "build"] == [
        ("build", "hd51"), ("build", "hd60")]
    assert lr.line.pointer == {"hd51": ID1, "hd60": ID1}


def test_the_restarted_run_is_a_normal_run(tmp_path, monkeypatch):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (TREE_B, TREE_B), restarted=True)
    assert lr.run(ID1, cli=cli, argv=["run"]) == 0
    assert replaced == []
    assert _phases(lr) == [("preflight", "ok"), ("update", "ok"),
                           ("build", "ok"), ("collect", "ok"),
                           ("publish", "ok"), ("finish", "ok")]
    [release] = lr.published
    assert _asset_names(release) == ["SHA256SUMS", "manifest-hd51.json",
                                     "manifest-hd60.json",
                                     "tuxbox-image-hd51_multi.zip",
                                     "tuxbox-image-hd60_multi.zip"]
    assert (tmp_path / "shutdown").exists()


def _update_failed(lr: LineRun, kind: str, problem: str) -> None:
    """The run stopped in its update with problem, reported as such."""
    state = last_state(lr.cfg.state_dir)
    assert _phases(lr) == [("preflight", "ok"), ("update", "failed")]
    assert state["phases"][1]["problem"] == problem
    assert state["phases"][1]["commit"] == "deadbeef"
    assert lr.mails == [(mail_subject(f"{kind} nicht gestartet"), problem)]
    assert lr.events == [] and lr.issues == []
    assert not (lr.tmp / "shutdown").exists()


@pytest.mark.parametrize("before, problem", [
    (TREE_A, "Die Automatik hat sich waehrend des Laufs erneut geaendert; "
             "den Lauf neu starten"),
    (None, "Der Stand der Automatik war vor der Aktualisierung nicht "
           "lesbar; den Lauf neu starten")],
    ids=["changed-again", "unreadable-before"])
@pytest.mark.parametrize("argv, kind", [
    (["run"], "Monatsbuild"), (["run", "--packages-only"], "Paketlauf")],
    ids=["image", "packages"])
def test_a_restarted_run_does_not_restart_again(
        tmp_path, monkeypatch, argv, kind, before, problem):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (before, TREE_B), restarted=True)
    assert lr.run(ID1, cli=cli, argv=argv) == 1
    assert replaced == []
    _update_failed(lr, kind, problem)


@pytest.mark.parametrize("before", [TREE_A, None],
                         ids=["readable-before", "unreadable-before"])
def test_an_automation_unreadable_after_the_update_stops_the_run(
        tmp_path, monkeypatch, before):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (before, None))
    assert lr.run(ID1, cli=cli, argv=["run", "--packages-only"]) == 1
    assert replaced == []
    _update_failed(lr, "Paketlauf", "Der Stand der Automatik ist nach der "
                                    "Aktualisierung nicht lesbar")


class _Clock:
    """The runner's time source, standing at now; sleeping moves it on."""

    def __init__(self, monkeypatch, now: float):
        self.now, self.slept = now, []
        monkeypatch.setattr(runner_module.time, "time", lambda: self.now)
        monkeypatch.setattr(runner_module.time, "sleep", self.sleep)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def build_id(self) -> str:
        """The build id new_build_id gives at this clock's time."""
        return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(self.now))


#: A quarter into the second 2026-11-18T19:33:20Z.
QUARTER_PAST = 1795030400.25


def test_the_run_that_takes_over_gets_a_build_id_of_its_own(tmp_path,
                                                            monkeypatch):
    lr, cli, replaced = _automation_run(tmp_path, monkeypatch,
                                        (TREE_A, TREE_B))
    clock = _Clock(monkeypatch, QUARTER_PAST)
    monkeypatch.setattr("tuxbox_release.runner.new_build_id", clock.build_id)
    with pytest.raises(Replaced):
        cli.main(["run", "--dry-run"])
    assert len(replaced) == 1
    assert last_state(lr.cfg.state_dir)["build_id"] == "20261118T193320Z"
    assert clock.slept == [0.75]
    assert clock.build_id() == "20261118T193321Z"


def test_the_wait_for_a_new_build_id_takes_at_most_a_second(monkeypatch):
    clock = _Clock(monkeypatch, QUARTER_PAST)
    runner_module._await_next_build_id(ID1)
    assert clock.slept == [], "a build id of an earlier second needs no wait"
    runner_module._await_next_build_id("20261118T193320Z")
    assert clock.slept == [0.75]
    # A clock set back during the run: the build id lies an hour ahead.
    runner_module._await_next_build_id("20261118T203321Z")
    assert clock.slept == [0.75, 1.0]


def test_the_automation_tree_changes_only_with_the_automation(tmp_path):
    repo = tmp_path / "checkout"
    subprocess.run(["git", "init", "-b", "master", str(repo)], check=True,
                   capture_output=True)
    assert _REAL_TREE(repo) is None, "a checkout without a commit"
    for name in ("automation/tuxbox-release", "cli.py",
                 "meta-layer/conf/layer.conf"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("1")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "erster")
    first = _REAL_TREE(repo)
    assert re.fullmatch(r"[0-9a-f]{40}", first)

    (repo / "cli.py").write_text("2")
    (repo / "meta-layer" / "conf" / "layer.conf").write_text("2")
    _git(repo, "commit", "-am", "Layer und cli.py")
    assert _REAL_TREE(repo) == first

    (repo / "automation" / "tuxbox-release").write_text("2")
    _git(repo, "commit", "-am", "Automatik")
    assert _REAL_TREE(repo) not in (None, first)
    assert _REAL_TREE(tmp_path / "missing") is None
