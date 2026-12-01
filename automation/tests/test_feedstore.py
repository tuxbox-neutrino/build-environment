import json
import shutil
from datetime import date, timedelta
from pathlib import Path

import pytest
from feedhelpers import make_feed

from tuxbox_release import feedstore
from tuxbox_release.feedindex import read_feed
from tuxbox_release.feedstore import FeedStore

ARCH = "cortexa15hf-neon-vfpv4"
ALL = "all"
DAY0 = date(2026, 1, 1)
KEEP = 60


def _ipk(name: str, version: str, arch: str = ARCH) -> str:
    return f"{name}_{version}_{arch}.ipk"


def _staged(base: Path, label: str, packages: dict[str, list[dict]]):
    """A staged tree under base/label with its feed as read_feed sees it."""
    root = make_feed(base / label, packages)
    return root, read_feed(root)


def _pkgs(*pairs: tuple[str, str]) -> list[dict]:
    return [{"name": name, "version": version} for name, version in pairs]


def _tree(root: Path) -> dict[str, bytes]:
    """Every regular file below root by relative path, with its content."""
    return {str(path.relative_to(root)): path.read_bytes()
            for path in sorted(root.rglob("*")) if path.is_file()}


def _retired(store_root: Path) -> dict[str, str]:
    return json.loads((store_root / "released.json").read_text())["retired"]


def _release(store: FeedStore, base: Path, label: str,
             packages: dict[str, list[dict]], today: date,
             keep_days: int = KEEP) -> tuple[Path, list[str]]:
    """Stage and record one generation, as a release run does."""
    staged, feed = _staged(base, label, packages)
    kept = store.stage(staged, feed, today, keep_days)
    store.record(label, staged, feed, today)
    return staged, kept


def test_fresh_store_is_empty_and_reads_do_not_create_it(tmp_path):
    store = FeedStore(tmp_path / "hd51")
    assert store.load_highwater() == {}
    assert store.kernel_baseline() == ""
    assert store.released_generation() == ""
    assert store.approval() == ""
    assert store.generation_indexes("20260101T000000Z") is None
    assert store.released_dir == tmp_path / "hd51" / "released"
    assert not (tmp_path / "hd51").exists()


def test_values_survive_a_new_store_on_the_same_root(tmp_path):
    root = tmp_path / "state" / "hd51"
    table = {"neutrino": {"version": "1:2.0-r1", "sha256": "ab" * 32,
                          "filename": _ipk("neutrino", "2.0-r1"),
                          "architecture": ARCH}}
    store = FeedStore(root)
    store.save_highwater(table)
    store.set_kernel_baseline("cd" * 32)
    store.set_approval("ef" * 32)

    again = FeedStore(root)
    assert again.load_highwater() == table
    assert again.kernel_baseline() == "cd" * 32
    assert again.approval() == "ef" * 32
    again.clear_approval()
    assert FeedStore(root).approval() == ""
    again.clear_approval()  # clearing twice is fine
    assert sorted(p.name for p in root.iterdir()) == [
        "highwater.json", "kernel.sha256"]


def test_a_rollback_marker_is_kept_like_an_approval(tmp_path):
    root = tmp_path / "state" / "hd51"
    store = FeedStore(root)
    assert store.rollback() == ""
    store.set_rollback("20261101T060000Z")
    assert FeedStore(root).rollback() == "20261101T060000Z"
    assert (root / "rollback").read_text() == "20261101T060000Z\n"
    store.clear_rollback()
    assert FeedStore(root).rollback() == ""
    store.clear_rollback()  # clearing twice is fine
    assert not (root / "rollback").exists()


def test_unreadable_state_fails_closed(tmp_path):
    root = tmp_path / "hd51"
    root.mkdir()
    (root / "highwater.json").write_text("{not json")
    with pytest.raises(RuntimeError, match="highwater.json"):
        FeedStore(root).load_highwater()


def test_stage_keeps_the_replaced_ipk_of_the_previous_generation(tmp_path):
    store = FeedStore(tmp_path / "store")
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"),
                                                 ("bar", "1.0"))}, DAY0)
    assert store.released_generation() == "A"

    staged, feed = _staged(tmp_path, "B", {ARCH: _pkgs(("foo", "2.0"),
                                                       ("bar", "1.0"))})
    kept = store.stage(staged, feed, DAY0 + timedelta(days=1), KEEP)

    assert kept == [f"{ARCH}/{_ipk('foo', '1.0')}"]
    assert (staged / ARCH / _ipk("foo", "1.0")).is_file()
    # the index of the new generation is left as the build wrote it
    assert _ipk("foo", "1.0") not in (staged / ARCH / "Packages").read_text()


def test_kept_files_and_released_tree_share_inodes(tmp_path):
    store = FeedStore(tmp_path / "store")
    staged_a, _ = _release(store, tmp_path, "A",
                           {ARCH: _pkgs(("foo", "1.0"))}, DAY0)
    name = _ipk("foo", "1.0")
    released = store.released_dir / ARCH / name
    assert released.stat().st_ino == (staged_a / ARCH / name).stat().st_ino

    staged_b, feed_b = _staged(tmp_path, "B", {ARCH: _pkgs(("foo", "2.0"))})
    store.stage(staged_b, feed_b, DAY0, KEEP)
    assert (staged_b / ARCH / name).stat().st_ino == released.stat().st_ino


def test_link_falls_back_to_a_copy(tmp_path, monkeypatch):
    def no_links(src, dst):
        raise OSError("cross-device link")

    monkeypatch.setattr(feedstore.os, "link", no_links)
    store = FeedStore(tmp_path / "store")
    staged, _ = _release(store, tmp_path, "A",
                         {ARCH: _pkgs(("foo", "1.0"))}, DAY0)
    assert _tree(store.released_dir) == _tree(staged)


def test_retire_date_is_the_first_unreferenced_day(tmp_path):
    store = FeedStore(tmp_path / "store")
    old = f"{ARCH}/{_ipk('foo', '1.0')}"
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"),
                                                 ("bar", "1.0"))}, DAY0)
    day1 = DAY0 + timedelta(days=1)
    _, kept = _release(store, tmp_path, "B",
                       {ARCH: _pkgs(("foo", "2.0"), ("bar", "1.0"))}, day1)
    assert kept == [old]
    assert _retired(store.root) == {old: day1.isoformat()}

    _, kept = _release(store, tmp_path, "C",
                       {ARCH: _pkgs(("foo", "2.0"), ("bar", "1.1"))},
                       day1 + timedelta(days=30))
    assert kept == [f"{ARCH}/{_ipk('bar', '1.0')}", old]
    assert _retired(store.root)[old] == day1.isoformat()

    later = {ARCH: _pkgs(("foo", "2.0"), ("bar", "1.1"))}
    staged, feed = _staged(tmp_path, "D59", later)
    assert old in store.stage(staged, feed, day1 + timedelta(days=59), KEEP)
    assert (staged / ARCH / _ipk("foo", "1.0")).is_file()

    staged, feed = _staged(tmp_path, "D60", later)
    assert old not in store.stage(staged, feed, day1 + timedelta(days=60),
                                  KEEP)
    assert not (staged / ARCH / _ipk("foo", "1.0")).exists()


def test_stage_returns_sorted_names(tmp_path):
    store = FeedStore(tmp_path / "store")
    _release(store, tmp_path, "A", {ARCH: _pkgs(("zed", "1.0"),
                                                 ("abc", "1.0"))}, DAY0)
    staged, feed = _staged(tmp_path, "B", {ARCH: _pkgs(("zed", "2.0"),
                                                       ("abc", "2.0"))})
    assert store.stage(staged, feed, DAY0, KEEP) == [
        f"{ARCH}/{_ipk('abc', '1.0')}", f"{ARCH}/{_ipk('zed', '1.0')}"]


def test_a_file_referenced_again_loses_its_retire_date(tmp_path):
    store = FeedStore(tmp_path / "store")
    old = f"{ARCH}/{_ipk('foo', '1.0')}"
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))}, DAY0)
    _release(store, tmp_path, "B", {ARCH: _pkgs(("foo", "2.0"))},
             DAY0 + timedelta(days=1))
    assert old in _retired(store.root)

    _release(store, tmp_path, "C", {ARCH: _pkgs(("foo", "1.0"))},
             DAY0 + timedelta(days=2))
    assert old not in _retired(store.root)
    assert f"{ARCH}/{_ipk('foo', '2.0')}" in _retired(store.root)


def test_files_of_a_dropped_architecture_are_not_kept(tmp_path):
    store = FeedStore(tmp_path / "store")
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0")),
                                    ALL: _pkgs(("data", "1.0"))}, DAY0)
    staged, feed = _staged(tmp_path, "B", {ARCH: _pkgs(("foo", "1.0"))})
    assert store.stage(staged, feed, DAY0, KEEP) == []
    assert not (staged / ALL).exists()


def test_extra_top_level_files_are_ignored(tmp_path):
    store = FeedStore(tmp_path / "store")
    staged, feed = _staged(tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))})
    (staged / "highwater.json").write_text("{}")
    (staged / ARCH / "notes.txt").write_text("not part of the feed")
    store.stage(staged, feed, DAY0, KEEP)
    store.record("A", staged, feed, DAY0)

    assert sorted(_tree(store.released_dir)) == [
        f"{ARCH}/Packages", f"{ARCH}/Packages.gz",
        f"{ARCH}/{_ipk('foo', '1.0')}"]
    assert sorted(_tree(store.generation_indexes("A"))) == [
        f"{ARCH}/Packages", f"{ARCH}/Packages.gz"]

    staged_b, feed_b = _staged(tmp_path, "B", {ARCH: _pkgs(("foo", "2.0"))})
    (staged_b / "highwater.json").write_text("{}")
    assert store.stage(staged_b, feed_b, DAY0, KEEP) == [
        f"{ARCH}/{_ipk('foo', '1.0')}"]


def test_failed_record_leaves_the_previous_state_complete(tmp_path,
                                                          monkeypatch):
    store = FeedStore(tmp_path / "store")
    staged_a, _ = _release(store, tmp_path, "A",
                           {ARCH: _pkgs(("foo", "1.0"), ("bar", "1.0"))},
                           DAY0)
    before = _tree(store.released_dir)
    retired = _retired(store.root)

    staged_b, feed_b = _staged(tmp_path, "B", {ARCH: _pkgs(("foo", "2.0"),
                                                           ("bar", "2.0"))})
    real_link = feedstore._link_or_copy
    calls = []

    def flaky(src, dst):
        calls.append(src)
        if len(calls) == 2:
            raise OSError("disk full")
        real_link(src, dst)

    monkeypatch.setattr(feedstore, "_link_or_copy", flaky)
    with pytest.raises(OSError):
        store.record("B", staged_b, feed_b, DAY0)

    assert store.released_generation() == "A"
    assert _tree(store.released_dir) == before
    assert _retired(store.root) == retired
    assert store.generation_indexes("B") is None


def test_failed_switch_removes_the_new_index_copy(tmp_path, monkeypatch):
    store = FeedStore(tmp_path / "store")
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))}, DAY0)
    before = _tree(store.released_dir)
    staged_b, feed_b = _staged(tmp_path, "B", {ARCH: _pkgs(("foo", "2.0"))})

    def broken(link, target):
        raise OSError("rename failed")

    monkeypatch.setattr(feedstore, "_swap_symlink", broken)
    with pytest.raises(OSError):
        store.record("B", staged_b, feed_b, DAY0)
    assert store.released_generation() == "A"
    assert _tree(store.released_dir) == before
    assert store.generation_indexes("B") is None
    assert store.generation_indexes("A") is not None
    assert [p.name for p in (store.root / "released.d").iterdir()
            if p.name != "current"] == [
        (store.root / "released.d" / "current").readlink().name]


def test_repeated_record_keeps_the_index_copy(tmp_path):
    store = FeedStore(tmp_path / "store")
    staged, feed = _staged(tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))})
    store.record("A", staged, feed, DAY0)
    store.record("A", staged, feed, DAY0)
    assert store.released_generation() == "A"

    other, other_feed = _staged(tmp_path, "other",
                                {ARCH: _pkgs(("foo", "2.0"))})
    with pytest.raises(RuntimeError, match="^Generation A ist bereits"):
        store.record("A", other, other_feed, DAY0)
    assert _tree(store.released_dir) == _tree(staged)


def test_restage_rebuilds_a_generation_and_fails_once_a_file_is_gone(
        tmp_path):
    store = FeedStore(tmp_path / "store")
    staged_a, _ = _release(store, tmp_path, "A",
                           {ARCH: _pkgs(("foo", "1.0"), ("bar", "1.0")),
                            ALL: _pkgs(("data", "1.0"))}, DAY0)
    expected = _tree(staged_a)
    day1 = DAY0 + timedelta(days=1)
    _release(store, tmp_path, "B", {ARCH: _pkgs(("foo", "2.0"),
                                                 ("bar", "1.0")),
                                    ALL: _pkgs(("data", "1.0"))}, day1)

    rollback = tmp_path / "rollback"
    rollback.mkdir()
    store.restage("A", rollback)
    assert _tree(rollback) == expected
    released = store.released_dir / ARCH / _ipk("bar", "1.0")
    assert (rollback / ARCH / _ipk("bar", "1.0")).stat().st_ino == \
        released.stat().st_ino

    _release(store, tmp_path, "C", {ARCH: _pkgs(("foo", "2.0"),
                                                 ("bar", "1.0")),
                                    ALL: _pkgs(("data", "1.0"))},
             day1 + timedelta(days=KEEP))
    assert not (store.released_dir / ARCH / _ipk("foo", "1.0")).exists()
    with pytest.raises(RuntimeError, match=(
            f"^Generation A: {ARCH}/{_ipk('foo', '1.0')} "
            "ist nicht mehr vorhanden$")):
        store.restage("A", tmp_path / "rollback2")


def test_restage_of_an_unknown_generation(tmp_path):
    store = FeedStore(tmp_path / "store")
    with pytest.raises(RuntimeError,
                       match="^Generation 20990101T000000Z ist unbekannt$"):
        store.restage("20990101T000000Z", tmp_path / "rollback")


def test_restage_refuses_a_non_empty_directory(tmp_path):
    store = FeedStore(tmp_path / "store")
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))}, DAY0)
    target = tmp_path / "rollback"
    target.mkdir()
    (target / "leftover").write_text("x")
    with pytest.raises(RuntimeError, match="nicht leer"):
        store.restage("A", target)


def test_restage_refuses_saved_indexes_that_disagree(tmp_path):
    store = FeedStore(tmp_path / "store")
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))}, DAY0)
    _, other = _staged(tmp_path, "other", {ARCH: _pkgs(("bar", "1.0"))})
    saved = store.generation_indexes("A") / ARCH
    shutil.copy(tmp_path / "other" / ARCH / "Packages.gz",
                saved / "Packages.gz")
    with pytest.raises(RuntimeError, match="weichen voneinander ab"):
        store.restage("A", tmp_path / "rollback")


def test_restage_refuses_a_released_file_that_changed(tmp_path):
    store = FeedStore(tmp_path / "store")
    _release(store, tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))}, DAY0)
    shutil.copy(store.released_dir / ARCH / "Packages",
                store.released_dir / ARCH / _ipk("foo", "1.0"))
    with pytest.raises(RuntimeError, match="passt nicht"):
        store.restage("A", tmp_path / "rollback")


def test_prune_keeps_the_newest_and_the_released_generation(tmp_path):
    store = FeedStore(tmp_path / "store")
    for day, label in enumerate(("20260101T000000Z", "20260102T000000Z",
                                 "20260103T000000Z")):
        _release(store, tmp_path, label,
                 {ARCH: _pkgs(("foo", f"1.{day}"))},
                 DAY0 + timedelta(days=day))
    released = _tree(store.released_dir)

    store.prune_generations(keep=2)
    generations = store.root / "generations"
    assert sorted(p.name for p in generations.iterdir()) == [
        "20260102T000000Z", "20260103T000000Z"]
    assert _tree(store.released_dir) == released

    # newer index copies than the released one never push it out
    for label in ("20260104T000000Z", "20260105T000000Z"):
        shutil.copytree(generations / "20260103T000000Z", generations / label)
    store.prune_generations(keep=2)
    assert sorted(p.name for p in generations.iterdir()) == [
        "20260103T000000Z", "20260104T000000Z", "20260105T000000Z"]
    assert store.released_generation() == "20260103T000000Z"
    assert _tree(store.released_dir) == released


@pytest.mark.parametrize("bad", ["", "..", "a/b", ".hidden"])
def test_generation_ids_must_be_plain_names(tmp_path, bad):
    store = FeedStore(tmp_path / "store")
    staged, feed = _staged(tmp_path, "A", {ARCH: _pkgs(("foo", "1.0"))})
    with pytest.raises(RuntimeError, match="Generation"):
        store.record(bad, staged, feed, DAY0)
    with pytest.raises(RuntimeError, match="Generation"):
        store.restage(bad, tmp_path / "rollback")
