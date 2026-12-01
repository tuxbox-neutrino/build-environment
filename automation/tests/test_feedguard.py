import dataclasses
import hashlib
import shutil
from pathlib import Path

import pytest
from feedhelpers import make_feed

from tuxbox_release.feedguard import (APPROVABLE, META_PACKAGE, REMOVAL_LIST,
                                      Change, Finding, evaluate, fingerprint,
                                      is_approvable, kernel_image_digest,
                                      merge_highwater, removal_list)
from tuxbox_release.feedindex import read_feed

ARCH = "cortexa15hf-neon-vfpv4"
MACHINE = "hd51"
ZIMAGE = "kernel-image-zimage-4.10.12"


def _table(feed_dir: Path) -> dict[str, dict]:
    """High-water table of a feed, built without the code under test."""
    table = {}
    for arch, packages in read_feed(feed_dir).items():
        for name, package in packages.items():
            table[name] = {"version": package.version,
                           "sha256": package.sha256,
                           "filename": package.filename,
                           "architecture": arch}
    return table


def _feed(root: Path, packages: dict[str, list[dict]]):
    make_feed(root, packages)
    return read_feed(root)


def _evaluate(feed_dir, highwater, released_dir=None, kernel_baseline="",
              change_limit=0):
    return evaluate(feed_dir, read_feed(feed_dir), highwater, released_dir,
                    kernel_baseline, change_limit)


def _kinds(result) -> list[tuple[str, str]]:
    return [(f.kind, f.package) for f in result.findings]


BASE = {ARCH: [{"name": "libc6", "version": "2.35-r0"},
               {"name": "neutrino", "version": "1:2026.11.1036-r35",
                "files": {"usr/bin/neutrino": b"old"}}]}


def test_a_clean_update_gives_changes_and_no_finding(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "libc6", "version": "2.35-r0"},
        {"name": "neutrino", "version": "1:2026.12.5-r35.0",
         "files": {"usr/bin/neutrino": b"new"}},
        {"name": "plugin-x", "version": "1.0-r0"}]})
    result = _evaluate(new, _table(old), released_dir=old, change_limit=10)
    assert result.findings == ()
    assert result.changes == (
        Change("neutrino", "1:2026.11.1036-r35", "1:2026.12.5-r35.0"),
        Change("plugin-x", "", "1.0-r0"))
    assert result.kernel_digest == ""
    assert result.removed == frozenset()


def test_a_version_going_backwards_is_found(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "libc6", "version": "2.35-r0"},
        {"name": "neutrino", "version": "1:2026.11.1035-r35",
         "files": {"usr/bin/neutrino": b"older"}}]})
    result = _evaluate(new, _table(old))
    assert result.findings == (Finding("backwards", "neutrino",
                                       "1:2026.11.1036-r35",
                                       "1:2026.11.1035-r35"),)
    assert result.changes == ()
    assert not is_approvable(result.findings)


def test_the_same_version_with_other_content_is_found(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "libc6", "version": "2.35-r0"},
        {"name": "neutrino", "version": "1:2026.11.1036-r35",
         "files": {"usr/bin/neutrino": b"rebuilt"}}]})
    result = _evaluate(new, _table(old))
    assert _kinds(result) == [("same-version-changed", "neutrino")]
    assert result.changes == ()
    assert not is_approvable(result.findings)


def test_an_epoch_only_bump_with_the_same_file_name_is_found(tmp_path):
    old = make_feed(tmp_path / "old", {ARCH: [
        {"name": "pkg", "version": "1.0-r0", "files": {"a": b"1"}}]})
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "pkg", "version": "1:1.0-r0", "files": {"a": b"2"}}]})
    result = _evaluate(new, _table(old), released_dir=old)
    assert result.changes == (Change("pkg", "1.0-r0", "1:1.0-r0"),)
    assert result.findings == (Finding("same-file-changed", "pkg", "1.0-r0",
                                       "1:1.0-r0",
                                       detail="pkg_1.0-r0_" + ARCH + ".ipk"),)
    assert not is_approvable(result.findings)


def test_an_identical_released_file_is_no_finding(tmp_path):
    old = make_feed(tmp_path / "old", {ARCH: [
        {"name": "pkg", "version": "1.0-r0", "files": {"a": b"1"}}]})
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "pkg", "version": "1:1.0-r0", "files": {"a": b"1"}}]})
    shutil.copy(new / ARCH / "pkg_1.0-r0_cortexa15hf-neon-vfpv4.ipk",
                old / ARCH)
    result = _evaluate(new, _table(old), released_dir=old)
    assert result.findings == ()


def test_a_vanished_package_is_found(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "neutrino", "version": "1:2026.11.1036-r35",
         "files": {"usr/bin/neutrino": b"old"}}]})
    result = _evaluate(new, _table(old))
    assert result.findings == (Finding("vanished", "libc6", "2.35-r0"),)
    assert result.removed == frozenset()
    assert is_approvable(result.findings)


def test_a_vanished_package_on_the_removal_list_is_removed(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    removed = b"# dropped on purpose\nlibc6  # replaced\n\n  other\n"
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "neutrino", "version": "1:2026.11.1036-r35",
         "files": {"usr/bin/neutrino": b"old"}}],
        MACHINE: [{"name": META_PACKAGE, "version": "1.0-r0",
                   "files": {REMOVAL_LIST: removed}}]})
    result = _evaluate(new, _table(old))
    assert result.findings == ()
    assert result.removed == frozenset({"libc6"})
    assert result.changes == (Change(META_PACKAGE, "", "1.0-r0"),)


def test_an_entry_marked_gone_is_not_reported(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    table = _table(old)
    table["libc6"]["gone"] = True
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "neutrino", "version": "1:2026.11.1036-r35",
         "files": {"usr/bin/neutrino": b"old"}}]})
    result = _evaluate(new, table)
    assert result.findings == ()
    assert result.removed == frozenset()


def test_a_package_moving_to_the_machine_architecture_is_a_change(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {
        ARCH: [{"name": "libc6", "version": "2.35-r0"}],
        MACHINE: [{"name": "neutrino", "version": "1:2026.12.5-r35.0",
                   "files": {"usr/bin/neutrino": b"new"}}]})
    result = _evaluate(new, _table(old), released_dir=old)
    assert result.findings == ()
    assert result.changes == (
        Change("neutrino", "1:2026.11.1036-r35", "1:2026.12.5-r35.0"),)


@pytest.mark.parametrize("entry, detail", [
    ({"name": "airdigital-dvb-modules-h7", "version": "2.0-r0",
      "files": {"usr/share/doc/x": b"doc",
                "lib/modules/4.10.12/extra/x.ko": b"ko"}},
     "lib/modules/4.10.12/extra/x.ko"),
    ({"name": "gfutures-tntfs-3798mv200", "version": "2.0-r0",
      "depends": "libc6 (>= 2.35), kernel-4.10.12"},
     "Depends kernel-4.10.12"),
    ({"name": "gfutures-tntfs-3798mv200", "version": "2.0-r0",
      "depends": "libc6 | kernel-4.10.12"},
     "Depends kernel-4.10.12"),
    ({"name": "kernel-module-dvb-core", "version": "2.0-r0"}, "Name"),
    ({"name": "kernel", "version": "2.0-r0"}, "Name"),
])
def test_a_changed_kernel_bound_package_is_found(tmp_path, entry, detail):
    old = make_feed(tmp_path / "old", {MACHINE: [
        {"name": entry["name"], "version": "1.0-r0"}]})
    new = make_feed(tmp_path / "new", {MACHINE: [entry]})
    result = _evaluate(new, _table(old))
    assert result.findings == (Finding("kernel-bound-changed", entry["name"],
                                       "1.0-r0", "2.0-r0", detail=detail),)
    assert is_approvable(result.findings)


@pytest.mark.parametrize("depends", ["kernel-image", "kernelshark",
                                     "libkernel-4"])
def test_a_dependency_must_name_a_kernel_version_to_bind(tmp_path, depends):
    old = make_feed(tmp_path / "old", {MACHINE: [
        {"name": "tool", "version": "1.0-r0"}]})
    new = make_feed(tmp_path / "new", {MACHINE: [
        {"name": "tool", "version": "2.0-r0", "depends": depends,
         "files": {"usr/lib/modules/readme": b"not a module"}}]})
    assert _evaluate(new, _table(old)).findings == ()


KERNEL_OLD = {MACHINE: [
    {"name": "kernel-image", "version": "4.10.12-3r0",
     "depends": ZIMAGE},
    {"name": ZIMAGE, "version": "4.10.12-3r0",
     "files": {"tmp/zImage-4.10.12": b"zimage one"}}]}


def test_a_changed_kernel_image_is_found_and_not_approvable(tmp_path):
    old = make_feed(tmp_path / "old", KERNEL_OLD)
    baseline = kernel_image_digest(old, read_feed(old))
    new = make_feed(tmp_path / "new", {MACHINE: [
        {"name": "kernel-image", "version": "4.10.12-3r0",
         "depends": ZIMAGE},
        {"name": ZIMAGE, "version": "4.10.12-3r1",
         "files": {"tmp/zImage-4.10.12": b"zimage two"}}]})
    result = _evaluate(new, _table(old), kernel_baseline=baseline)
    digest = kernel_image_digest(new, read_feed(new))
    assert result.kernel_digest == digest
    assert digest != baseline
    assert result.findings == (
        Finding("kernel-bound-changed", ZIMAGE, "4.10.12-3r0", "4.10.12-3r1",
                detail="Name"),
        Finding("kernel-image-changed", "kernel-image", baseline[:12],
                digest[:12]))
    assert not is_approvable(result.findings)


def test_the_kernel_digest_follows_content_not_version(tmp_path):
    first = make_feed(tmp_path / "first", KERNEL_OLD)
    rebuilt = make_feed(tmp_path / "rebuilt", {MACHINE: [
        {"name": "kernel-image", "version": "4.10.12-3r5"},
        {"name": ZIMAGE, "version": "4.10.12-3r5",
         "files": {"tmp/zImage-4.10.12": b"zimage one"}},
        {"name": "other", "version": "1", "files": {"x": b"y"}}]})
    digest = kernel_image_digest(first, read_feed(first))
    line = (f"tmp/zImage-4.10.12 "
            f"{hashlib.sha256(b'zimage one').hexdigest()}\n").encode()
    assert digest == hashlib.sha256(line).hexdigest()
    assert kernel_image_digest(rebuilt, read_feed(rebuilt)) == digest
    old = make_feed(tmp_path / "old", KERNEL_OLD)
    result = _evaluate(old, _table(first), kernel_baseline=digest)
    assert result.findings == ()


def test_a_feed_without_a_kernel_image_has_no_digest(tmp_path):
    feed = make_feed(tmp_path / "feed", BASE)
    assert kernel_image_digest(feed, read_feed(feed)) == ""


def test_the_first_release_skips_the_kernel_and_limit_rules(tmp_path):
    new = make_feed(tmp_path / "new", {
        **KERNEL_OLD,
        ARCH: [{"name": "airdigital-dvb-modules-h7", "version": "1.0-r0",
                "files": {"lib/modules/4.10.12/extra/x.ko": b"ko"}},
               {"name": "libc6", "version": "2.35-r0"}]})
    result = _evaluate(new, {}, kernel_baseline="0" * 64, change_limit=1)
    assert result.findings == ()
    assert len(result.changes) == 4
    assert len(result.kernel_digest) == 64


def test_more_changes_than_the_limit_are_found(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: BASE[ARCH] + [
        {"name": f"plugin-{n}", "version": "1.0-r0"} for n in range(4)]})
    table = _table(old)
    result = _evaluate(new, table, change_limit=3)
    assert result.findings == (Finding("too-many-changes", "*", new="4",
                                       detail="limit 3"),)
    assert is_approvable(result.findings)
    assert _evaluate(new, table, change_limit=4).findings == ()
    assert _evaluate(new, table, change_limit=0).findings == ()


def test_approval_needs_every_kind_to_be_approvable():
    assert APPROVABLE == frozenset({"vanished", "kernel-bound-changed",
                                    "too-many-changes", "rolled-back"})
    findings = [Finding("vanished", "a"), Finding("too-many-changes", "*")]
    assert is_approvable(findings)
    assert not is_approvable(findings + [Finding("backwards", "b")])


def test_a_file_that_does_not_match_its_index_size_is_refused(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", BASE)
    with (new / ARCH / "libc6_2.35-r0_cortexa15hf-neon-vfpv4.ipk").open(
            "ab") as handle:
        handle.write(b"x")
    with pytest.raises(RuntimeError, match=(
            "Feed cortexa15hf-neon-vfpv4/libc6_2.35-r0_cortexa15hf-neon-"
            "vfpv4.ipk: Datei passt nicht zum Index")):
        _evaluate(new, _table(old))


def test_a_file_named_by_the_index_must_exist(tmp_path):
    new = make_feed(tmp_path / "new", BASE)
    (new / ARCH / "libc6_2.35-r0_cortexa15hf-neon-vfpv4.ipk").unlink()
    with pytest.raises(RuntimeError, match="Datei passt nicht zum Index"):
        _evaluate(new, {})


@pytest.mark.parametrize("filename", ["../escape.ipk", "sub/x.ipk"])
def test_a_file_name_outside_the_architecture_is_refused(tmp_path, filename):
    new = make_feed(tmp_path / "new", BASE)
    feed = read_feed(new)
    target = new / ARCH / filename
    target.parent.mkdir(exist_ok=True)
    shutil.copy(new / ARCH / feed[ARCH]["libc6"].filename, target)
    feed[ARCH]["libc6"] = dataclasses.replace(feed[ARCH]["libc6"],
                                              filename=filename)
    with pytest.raises(RuntimeError, match="Datei passt nicht zum Index"):
        evaluate(new, feed, {}, None, "", 0)


def test_a_changed_file_with_another_checksum_is_refused(tmp_path):
    new = make_feed(tmp_path / "new", BASE)
    feed = read_feed(new)
    feed[ARCH]["libc6"] = dataclasses.replace(feed[ARCH]["libc6"],
                                              sha256="0" * 64)
    with pytest.raises(RuntimeError, match=(
            "Feed cortexa15hf-neon-vfpv4/libc6_2.35-r0_cortexa15hf-neon-"
            "vfpv4.ipk: Datei passt nicht zum Index")):
        evaluate(new, feed, {}, None, "", 0)


def test_a_module_package_packed_with_zstd_is_refused(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: BASE[ARCH] + [
        {"name": "airdigital-dvb-modules-h7", "version": "1.0-r0",
         "files": {"lib/modules/4.10.12/extra/x.ko": b"ko"},
         "compression": "zst"}]})
    with pytest.raises(RuntimeError, match="unbekannte Kompression zst"):
        _evaluate(new, _table(old))


@pytest.mark.parametrize("entry", [
    {"version": "1.0"}, {"sha256": "x"}, "not a mapping",
    {"version": 1, "sha256": "x"}])
def test_a_malformed_table_entry_is_refused(tmp_path, entry):
    new = make_feed(tmp_path / "new", BASE)
    with pytest.raises(RuntimeError, match="Hochwassertabelle: libc6"):
        _evaluate(new, {"libc6": entry})
    with pytest.raises(RuntimeError, match="Hochwassertabelle: libc6"):
        merge_highwater({"libc6": entry}, read_feed(new))


def test_the_removal_list_is_read_from_the_meta_package(tmp_path):
    feed_dir = make_feed(tmp_path / "feed", {MACHINE: [
        {"name": META_PACKAGE, "version": "1",
         "files": {REMOVAL_LIST: b"a\n# b\n c # d\n\n#\ne#f\n"}}]})
    assert removal_list(feed_dir, read_feed(feed_dir)) == {"a", "c", "e"}


def test_no_meta_package_or_member_means_an_empty_removal_list(tmp_path):
    without = make_feed(tmp_path / "without", BASE)
    assert removal_list(without, read_feed(without)) == frozenset()
    empty = make_feed(tmp_path / "empty", {MACHINE: [
        {"name": META_PACKAGE, "version": "1", "files": {"etc/x": b"x"}}]})
    assert removal_list(empty, read_feed(empty)) == frozenset()


def test_an_unreadable_removal_list_is_refused(tmp_path):
    feed_dir = make_feed(tmp_path / "feed", {MACHINE: [
        {"name": META_PACKAGE, "version": "1",
         "files": {REMOVAL_LIST: b"\xff\xfe"}}]})
    with pytest.raises(RuntimeError, match="removed-packages"):
        removal_list(feed_dir, read_feed(feed_dir))


def test_the_fingerprint_ignores_order_and_follows_versions():
    a = Finding("vanished", "libc6", "2.35-r0")
    b = Finding("kernel-bound-changed", "x", "1", "2", detail="lib/modules/")
    first = fingerprint([a, b])
    assert len(first) == 12
    assert all(c in "0123456789abcdef" for c in first)
    assert fingerprint([b, a]) == first
    assert fingerprint([a, dataclasses.replace(b, detail="other")]) == first
    assert fingerprint([a, dataclasses.replace(b, new="3")]) != first


def test_merging_never_lowers_a_version(tmp_path):
    feed = _feed(tmp_path / "feed", {
        ARCH: [{"name": "libc6", "version": "2.30-r0"},
               {"name": "neutrino", "version": "1:2026.12.5-r35.0"}],
        MACHINE: [{"name": "new-pkg", "version": "1.0-r0"}]})
    table = {"libc6": {"version": "2.35-r0", "sha256": "s",
                       "filename": "libc6_2.35-r0_x.ipk",
                       "architecture": ARCH},
             "neutrino": {"version": "1:2026.11.1036-r35", "sha256": "t",
                          "filename": "n.ipk", "architecture": ARCH},
             "old-pkg": {"version": "1", "sha256": "u", "filename": "o.ipk",
                         "architecture": ARCH}}
    before = {name: dict(entry) for name, entry in table.items()}
    merged = merge_highwater(table, feed)
    assert table == before
    assert merged["libc6"] == before["libc6"]
    assert merged["old-pkg"] == before["old-pkg"]
    neutrino = feed[ARCH]["neutrino"]
    assert merged["neutrino"] == {"version": "1:2026.12.5-r35.0",
                                  "sha256": neutrino.sha256,
                                  "filename": neutrino.filename,
                                  "architecture": ARCH}
    assert merged["new-pkg"]["version"] == "1.0-r0"
    assert merged["new-pkg"]["architecture"] == MACHINE


def test_merging_sets_and_clears_gone(tmp_path):
    feed = _feed(tmp_path / "feed", {ARCH: [
        {"name": "back", "version": "1.0-r0"},
        {"name": "same", "version": "1.0-r0"}]})
    table = {"back": {"version": "2.0-r0", "sha256": "s", "filename": "b",
                      "architecture": ARCH, "gone": True},
             "same": {"version": "1.0-r0", "sha256": "x", "filename": "s",
                      "architecture": ARCH, "gone": True},
             "left": {"version": "1", "sha256": "t", "filename": "l",
                      "architecture": ARCH}}
    merged = merge_highwater(table, feed, gone=frozenset({"left"}))
    assert merged["back"] == {"version": "2.0-r0", "sha256": "s",
                              "filename": "b", "architecture": ARCH}
    assert merged["same"]["sha256"] == feed[ARCH]["same"].sha256
    assert "gone" not in merged["same"]
    assert merged["left"]["gone"] is True
    assert "gone" not in table["left"]
    again = merge_highwater(merged, {})
    assert again["left"]["gone"] is True
