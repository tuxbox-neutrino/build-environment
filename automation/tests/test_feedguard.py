import dataclasses
import gzip
import hashlib
import shutil
from pathlib import Path

import pytest
from feedhelpers import make_feed, make_ipk, write_indexes

from tuxbox_release.feedguard import (APPROVABLE, META_PACKAGE, REMOVAL_LIST,
                                      REMOVAL_COMPANION_SUFFIXES, Change,
                                      Finding, evaluate, fingerprint,
                                      is_approvable, is_fingerprint,
                                      is_kernel_image, is_removed,
                                      kernel_image_digest, merge_highwater,
                                      removal_list)
from tuxbox_release.feedindex import flatten, read_feed

ARCH = "cortexa15hf-neon-vfpv4"
MACHINE = "hd51"
ZIMAGE = "kernel-image-zimage-4.10.12"
SHA_A, SHA_B, SHA_C = "a" * 64, "b" * 64, "c" * 64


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


COMPANIONS = ["foo-dbg", "foo-dev", "foo-doc", "foo-staticdev", "foo-src",
              "foo-ptest", "foo-lic", "foo-locale-de"]


def _dropping(tmp_path: Path, before: list[str], after: list[str],
              listed: bytes, recipes: dict[str, str], served: bool = True,
              local: dict[str, str] | None = None):
    """Evaluate a feed of after against the table of before; the meta
    package of the new feed lists listed. recipes names the recipe of each
    package of before (none when absent) as the index the line serves
    names it; without served the line serves no index. local, when given,
    names the recipes of the store's local copy of the released state;
    without it the store has no such copy."""
    def packages(names: list[str], recipe_of: dict[str, str]) -> list[dict]:
        return [{"name": name, "version": "1.0-r0",
                 "oe": recipe_of.get(name, "")} for name in names]
    old = make_feed(tmp_path / "old", {ARCH: packages(before, recipes)})
    released = (make_feed(tmp_path / "local", {ARCH: packages(before, local)})
                if local is not None else None)
    new = make_feed(tmp_path / "new", {
        ARCH: packages(after, recipes),
        MACHINE: [{"name": META_PACKAGE, "version": "1.0-r0",
                   "files": {REMOVAL_LIST: listed}}]})
    return evaluate(new, read_feed(new), _table(old), released, "", 0,
                    previous=flatten(read_feed(old)) if served else None)


#: The recipe foo splits into foo and its companions.
FOO = {name: "foo" for name in ["foo", *COMPANIONS]}


def test_the_companion_suffixes_are_the_package_splits_of_a_recipe():
    assert REMOVAL_COMPANION_SUFFIXES == ("-dbg", "-dev", "-doc",
                                          "-staticdev", "-src", "-ptest",
                                          "-lic")


def test_the_companions_of_a_listed_package_count_as_removed(tmp_path):
    result = _dropping(tmp_path, ["libc6", "foo", *COMPANIONS], ["libc6"],
                       b"foo\n", {**FOO, "libc6": "glibc"})
    assert result.findings == ()
    assert result.removed == frozenset({"foo", *COMPANIONS})


def test_a_companion_of_an_unlisted_package_vanishes(tmp_path):
    result = _dropping(tmp_path, ["libc6", "foo", "foo-dbg"], ["libc6", "foo"],
                       b"bar\n", {**FOO, "libc6": "glibc"})
    assert result.findings == (Finding("vanished", "foo-dbg", "1.0-r0"),)
    assert result.removed == frozenset()


def test_a_name_that_only_starts_like_a_listed_one_vanishes(tmp_path):
    result = _dropping(tmp_path, ["foo", "foobar", "foo-tools"], [], b"foo\n",
                       {"foo": "foo", "foobar": "foo", "foo-tools": "foo"})
    assert _kinds(result) == [("vanished", "foo-tools"),
                              ("vanished", "foobar")]
    assert result.removed == frozenset({"foo"})


def test_a_companion_of_a_listed_package_still_in_the_feed_is_removed(
        tmp_path):
    result = _dropping(tmp_path, ["foo", "foo-dbg"], ["foo"], b"foo\n", FOO)
    assert result.findings == ()
    assert result.removed == frozenset({"foo-dbg"})


def test_a_companion_of_another_recipe_vanishes(tmp_path):
    # foo-dev of the recipe libfoo vanished on its own, not with foo.
    result = _dropping(tmp_path, ["foo", "foo-dbg", "foo-dev"], [], b"foo\n",
                       {**FOO, "foo-dev": "libfoo"})
    assert result.findings == (Finding("vanished", "foo-dev", "1.0-r0"),)
    assert result.removed == frozenset({"foo", "foo-dbg"})


def test_without_a_served_index_a_companion_vanishes(tmp_path):
    # The store's local copy names the same recipe, but it may belong to a
    # generation that was recorded and never served.
    result = _dropping(tmp_path, ["foo", "foo-dbg"], [], b"foo\n", FOO,
                       served=False, local=FOO)
    assert result.findings == (Finding("vanished", "foo-dbg", "1.0-r0"),)
    assert result.removed == frozenset({"foo"})


def test_a_companion_is_judged_by_the_served_index_not_the_local_copy(
        tmp_path):
    result = _dropping(tmp_path, ["foo", "foo-dev"], [], b"foo\n",
                       {**FOO, "foo-dev": "libfoo"}, local=FOO)
    assert result.findings == (Finding("vanished", "foo-dev", "1.0-r0"),)
    assert result.removed == frozenset({"foo"})


def test_a_companion_named_by_the_served_index_needs_no_local_copy(tmp_path):
    result = _dropping(tmp_path, ["foo", "foo-dev"], [], b"foo\n", FOO,
                       local=None)
    assert result.findings == ()
    assert result.removed == frozenset({"foo", "foo-dev"})


def test_a_companion_of_a_package_the_served_index_lacks_vanishes(
        tmp_path):
    result = _dropping(tmp_path, ["foo-dbg"], [], b"foo\n", FOO)
    assert result.findings == (Finding("vanished", "foo-dbg", "1.0-r0"),)
    assert result.removed == frozenset()


@pytest.mark.parametrize("without", ["foo", "foo-dbg"])
def test_a_companion_whose_recipe_is_not_named_vanishes(tmp_path, without):
    recipes = {name: recipe for name, recipe in FOO.items()
               if name != without}
    result = _dropping(tmp_path, ["foo", "foo-dbg"], [], b"foo\n", recipes)
    assert result.findings == (Finding("vanished", "foo-dbg", "1.0-r0"),)
    assert result.removed == frozenset({"foo"})


@pytest.mark.parametrize("name, removed", [
    ("foo", True), ("foo-dbg", True), ("foo-lic", True),
    ("foo-locale-de", True), ("foo-locale-pt-br", True),
    ("foo-dbg-dbg", False), ("foo-locale", False), ("foobar", False),
    ("foo-tools", False), ("bar-dbg", False), ("-dbg", False),
    ("xfoo-dev", False), ("libfoo-locale-de", False)])
def test_is_removed_takes_the_list_and_its_companions(name, removed):
    assert is_removed(name, frozenset({"foo"})) is removed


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
    ({"name": "gfutures-tntfs-3798mv200", "version": "2.0-r0",
      "pre_depends": "kernel-4.10.12"},
     "Pre-Depends kernel-4.10.12"),
    ({"name": "airdigital-dvb-modules-h7", "version": "2.0-r0",
      "files": {"usr/lib/modules/4.10.12/extra/x.ko": b"ko"}},
     "usr/lib/modules/4.10.12/extra/x.ko"),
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
         "pre_depends": depends,
         "files": {"usr/lib/modules-load.d/tool.conf": b"not a module",
                   "usr/share/modules/readme": b"not a module"}}]})
    assert _evaluate(new, _table(old)).findings == ()


@pytest.mark.parametrize("member", ["./lib/modules/4.10.12/x.ko",
                                    "usr/lib/../lib/modules/4.10.12/x.ko"])
def test_a_module_path_counts_however_it_is_spelled(tmp_path, member):
    old = make_feed(tmp_path / "old", {MACHINE: [
        {"name": "tool", "version": "1.0-r0"}]})
    new = make_feed(tmp_path / "new", {MACHINE: [
        {"name": "tool", "version": "2.0-r0", "files": {member: b"ko"}}]})
    assert [f.kind for f in _evaluate(new, _table(old)).findings] == [
        "kernel-bound-changed"]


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


@pytest.mark.parametrize("name, kernel", [
    ("kernel-image", True), (ZIMAGE, True), ("kernel-image-uimage", True),
    ("kernel-module-dvb-core", False), ("kernel", False),
    ("linux-kernel-image", False), ("kernelimage", False)])
def test_the_kernel_image_packages_are_those_the_digest_covers(name, kernel):
    assert is_kernel_image(name) is kernel


def test_a_feed_without_a_kernel_image_has_no_digest(tmp_path):
    feed = make_feed(tmp_path / "feed", BASE)
    assert kernel_image_digest(feed, read_feed(feed)) == ""


def _kernel_with_link(root: Path, target: str) -> Path:
    return make_feed(root, {MACHINE: [
        {"name": ZIMAGE, "version": "4.10.12-3r0",
         "files": {"boot/zImage-4.10.12": b"zimage one"},
         "links": {"boot/zImage": target}}]})


def test_a_changed_link_target_changes_the_kernel_digest(tmp_path):
    first = _kernel_with_link(tmp_path / "first", "zImage-4.10.12")
    same = _kernel_with_link(tmp_path / "same", "zImage-4.10.12")
    moved = _kernel_with_link(tmp_path / "moved", "zImage-other")
    digest = kernel_image_digest(first, read_feed(first))
    assert kernel_image_digest(same, read_feed(same)) == digest
    assert kernel_image_digest(moved, read_feed(moved)) != digest
    lines = (f"boot/zImage -> zImage-4.10.12\n"
             f"boot/zImage-4.10.12 "
             f"{hashlib.sha256(b'zimage one').hexdigest()}\n")
    assert digest == hashlib.sha256(lines.encode()).hexdigest()


def test_a_link_that_changes_its_kind_changes_the_kernel_digest(tmp_path):
    # A symbolic link resolves its target beside itself, a hard link names
    # a member of the archive: the same target string, other payloads.
    files = {"boot/kernel": b"zimage", "kernel": b"other"}
    symbolic = make_feed(tmp_path / "symbolic", {MACHINE: [
        {"name": ZIMAGE, "version": "4.10.12-3r0", "files": files,
         "links": {"boot/zImage": "kernel"}}]})
    hard = make_feed(tmp_path / "hard", {MACHINE: [
        {"name": ZIMAGE, "version": "4.10.12-3r0", "files": files,
         "hardlinks": {"boot/zImage": "kernel"}}]})
    assert (kernel_image_digest(symbolic, read_feed(symbolic)) !=
            kernel_image_digest(hard, read_feed(hard)))
    lines = (f"boot/kernel {hashlib.sha256(b'zimage').hexdigest()}\n"
             f"boot/zImage => kernel\n"
             f"kernel {hashlib.sha256(b'other').hexdigest()}\n")
    assert kernel_image_digest(hard, read_feed(hard)) == hashlib.sha256(
        lines.encode()).hexdigest()


def test_a_baseline_with_no_kernel_image_left_is_a_kernel_change(tmp_path):
    old = make_feed(tmp_path / "old", {**KERNEL_OLD, **BASE})
    baseline = kernel_image_digest(old, read_feed(old))
    new = make_feed(tmp_path / "new", BASE)
    result = _evaluate(new, _table(old), kernel_baseline=baseline)
    assert result.kernel_digest == ""
    assert Finding("kernel-image-changed", "kernel-image", baseline[:12],
                   "") in result.findings
    assert not is_approvable(result.findings)


def test_a_version_below_a_gone_entry_is_still_backwards(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    table = _table(old)
    table["libc6"]["gone"] = True
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "libc6", "version": "2.30-r0"},
        {"name": "neutrino", "version": "1:2026.11.1036-r35",
         "files": {"usr/bin/neutrino": b"old"}}]})
    result = _evaluate(new, table)
    assert result.findings == (Finding("backwards", "libc6", "2.35-r0",
                                       "2.30-r0"),)


# --- every file of the staged feed is checked ----------------------------------

def _rewrite_index(arch_dir: Path, old: str, new: str) -> None:
    """Replace text in both indexes of arch_dir, keeping them in step."""
    text = (arch_dir / "Packages").read_text().replace(old, new)
    (arch_dir / "Packages").write_text(text)
    (arch_dir / "Packages.gz").write_bytes(gzip.compress(text.encode(),
                                                         mtime=0))


def test_an_unchanged_package_whose_bytes_changed_is_refused(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", BASE)
    ipk = new / ARCH / "libc6_2.35-r0_cortexa15hf-neon-vfpv4.ipk"
    blob = bytearray(ipk.read_bytes())
    blob[-1] ^= 0xFF  # same length, other bytes, index untouched
    ipk.write_bytes(bytes(blob))
    with pytest.raises(RuntimeError, match=(
            "^Feed cortexa15hf-neon-vfpv4/libc6_2.35-r0_cortexa15hf-neon-"
            "vfpv4.ipk: Datei passt nicht zum Index$")):
        _evaluate(new, _table(old))


def test_an_ipk_the_index_does_not_name_is_refused(tmp_path):
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", BASE)
    make_ipk(new / ARCH, "stray", "1.0", ARCH)
    with pytest.raises(RuntimeError, match=(
            "^Feed cortexa15hf-neon-vfpv4/stray_1.0_cortexa15hf-neon-vfpv4"
            ".ipk: steht nicht im Index$")):
        _evaluate(new, _table(old))


def test_an_ipk_in_an_architecture_without_index_entries_is_refused(tmp_path):
    new = make_feed(tmp_path / "new", BASE)
    (new / MACHINE).mkdir()
    write_indexes(new / MACHINE)  # an empty index
    make_ipk(new / MACHINE, "stray", "1.0", MACHINE)
    with pytest.raises(RuntimeError, match="hd51/stray_1.0_hd51.ipk: steht "
                                           "nicht im Index"):
        _evaluate(new, {})


def test_a_meta_package_with_a_new_removal_list_at_its_version_is_refused(
        tmp_path):
    # Same version, same length, the index still names the old checksum:
    # without a byte check the new list would let libc6 go unasked.
    meta = {"name": META_PACKAGE, "version": "1.0-r0", "compression": "gz"}
    old = make_feed(tmp_path / "old", {
        ARCH: BASE[ARCH],
        MACHINE: [{**meta, "files": {REMOVAL_LIST: b"libc5\n"}}]})
    new = make_feed(tmp_path / "new", {
        ARCH: BASE[ARCH][1:],
        MACHINE: [{**meta, "files": {REMOVAL_LIST: b"libc6\n"}}]})
    old_meta = read_feed(old)[MACHINE][META_PACKAGE]
    new_meta = read_feed(new)[MACHINE][META_PACKAGE]
    assert new_meta.size == old_meta.size != 0
    assert new_meta.sha256 != old_meta.sha256
    _rewrite_index(new / MACHINE, new_meta.sha256, old_meta.sha256)
    with pytest.raises(RuntimeError, match=(
            f"^Feed {MACHINE}/{new_meta.filename}: Datei passt nicht zum "
            f"Index$")):
        _evaluate(new, _table(old))


@pytest.mark.parametrize("field, value", [("Version", "2.1-r0"),
                                          ("Package", "plugin-y"),
                                          ("Architecture", MACHINE)])
def test_a_package_that_is_not_what_its_stanza_says_is_refused(
        tmp_path, field, value):
    # The file and its checksum are right; the stanza names another
    # package, version or architecture than the ipk's control data.
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: BASE[ARCH] + [
        {"name": "plugin-x", "version": "2.0-r0"}]})
    stanza = {"Package": "plugin-x", "Version": "2.0-r0",
              "Architecture": ARCH}[field]
    _rewrite_index(new / ARCH, f"{field}: {stanza}\n", f"{field}: {value}\n")
    with pytest.raises(RuntimeError, match=(
            f"^Feed {ARCH}/plugin-x_2.0-r0_{ARCH}.ipk: Paketdaten passen "
            f"nicht zum Index$")):
        _evaluate(new, _table(old))


def test_the_first_release_checks_every_package_against_its_stanza(tmp_path):
    new = make_feed(tmp_path / "new", BASE)
    _rewrite_index(new / ARCH, "Version: 2.35-r0\n", "Version: 2.36-r0\n")
    with pytest.raises(RuntimeError, match="Paketdaten passen nicht"):
        _evaluate(new, {})


def test_only_changed_packages_are_opened_for_their_control_data(
        tmp_path, monkeypatch):
    from tuxbox_release import feedguard
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: [
        {"name": "libc6", "version": "2.35-r0"},
        {"name": "neutrino", "version": "1:2026.12.5-r35.0",
         "files": {"usr/bin/neutrino": b"new"}}]})
    opened = []
    real = feedguard.ipk_manifest

    def counting(path, *args, **kwargs):
        opened.append(path.name)
        return real(path, *args, **kwargs)
    monkeypatch.setattr(feedguard, "ipk_manifest", counting)
    _evaluate(new, _table(old))
    assert opened == [f"neutrino_2026.12.5-r35.0_{ARCH}.ipk"]


def test_each_staged_file_is_hashed_once(tmp_path, monkeypatch):
    from tuxbox_release import feedguard
    old = make_feed(tmp_path / "old", BASE)
    new = make_feed(tmp_path / "new", {ARCH: BASE[ARCH] + [
        {"name": "plugin-x", "version": "1.0-r0"}]})
    hashed = []
    real = feedguard._sha256

    def counting(path):
        hashed.append(path)
        return real(path)
    monkeypatch.setattr(feedguard, "_sha256", counting)
    _evaluate(new, _table(old), released_dir=old)
    staged = [path for path in hashed if path.is_relative_to(new)]
    assert sorted(staged) == sorted(set(staged))
    assert len(staged) == 3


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
    {"version": "1.0"}, {"sha256": SHA_A}, "not a mapping",
    {"version": 1, "sha256": SHA_A},
    {"version": "", "sha256": SHA_A},
    {"version": "2147483648:1.0", "sha256": SHA_A},
    {"version": "9" * 5000 + ":1.0", "sha256": SHA_A},
    {"version": "1.0", "sha256": "x"},
    {"version": "1.0", "sha256": SHA_A.upper()},
    {"version": "1.0", "sha256": SHA_A[:-1]},
    {"version": "1.0", "sha256": SHA_A, "gone": "false"},
    {"version": "1.0", "sha256": SHA_A, "gone": 1},
    {"version": "1.0", "sha256": SHA_A, "gone": None}])
def test_a_malformed_table_entry_is_refused(tmp_path, entry):
    new = make_feed(tmp_path / "new", BASE)
    message = "^Hochwassertabelle: libc6 hat keinen gueltigen Eintrag$"
    with pytest.raises(RuntimeError, match=message):
        _evaluate(new, {"libc6": entry})
    with pytest.raises(RuntimeError, match=message):
        merge_highwater({"libc6": entry}, read_feed(new))


@pytest.mark.parametrize("gone", [True, False])
def test_a_real_boolean_gone_mark_is_accepted(tmp_path, gone):
    table = {"libc6": {"version": "2.35-r0", "sha256": SHA_A, "gone": gone}}
    assert merge_highwater(table, {})["libc6"]["version"] == "2.35-r0"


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


def test_the_fingerprint_covers_the_generation_it_was_found_against():
    findings = [Finding("vanished", "libc6", "2.35-r0")]
    lines = "vanished|libc6|2.35-r0|\nbase|20261101T060000Z\n"
    assert fingerprint(findings, "20261101T060000Z") == hashlib.sha256(
        lines.encode()).hexdigest()[:12]
    assert fingerprint(findings, "20261101T060000Z") != fingerprint(
        findings, "20261102T060000Z")
    assert fingerprint(findings) == fingerprint(findings, "")
    assert is_fingerprint(fingerprint(findings, "20261101T060000Z"))


@pytest.mark.parametrize("value", ["", "0123456789a", "0123456789abc",
                                   "0123456789AB", "0123456789ag",
                                   " 0123456789a", "0123456789ab\n"])
def test_only_twelve_lowercase_hex_digits_are_a_fingerprint(value):
    assert not is_fingerprint(value)


def test_merging_never_lowers_a_version(tmp_path):
    feed = _feed(tmp_path / "feed", {
        ARCH: [{"name": "libc6", "version": "2.30-r0"},
               {"name": "neutrino", "version": "1:2026.12.5-r35.0"}],
        MACHINE: [{"name": "new-pkg", "version": "1.0-r0"}]})
    table = {"libc6": {"version": "2.35-r0", "sha256": SHA_A,
                       "filename": "libc6_2.35-r0_x.ipk",
                       "architecture": ARCH},
             "neutrino": {"version": "1:2026.11.1036-r35", "sha256": SHA_B,
                          "filename": "n.ipk", "architecture": ARCH},
             "old-pkg": {"version": "1", "sha256": SHA_C,
                         "filename": "o.ipk", "architecture": ARCH}}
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
    table = {"back": {"version": "2.0-r0", "sha256": SHA_A, "filename": "b",
                      "architecture": ARCH, "gone": True},
             "same": {"version": "1.0-r0", "sha256": SHA_B, "filename": "s",
                      "architecture": ARCH, "gone": True},
             "left": {"version": "1", "sha256": SHA_C, "filename": "l",
                      "architecture": ARCH}}
    merged = merge_highwater(table, feed, gone=frozenset({"left"}))
    assert merged["back"] == {"version": "2.0-r0", "sha256": SHA_A,
                              "filename": "b", "architecture": ARCH}
    assert merged["same"]["sha256"] == feed[ARCH]["same"].sha256
    assert "gone" not in merged["same"]
    assert merged["left"]["gone"] is True
    assert "gone" not in table["left"]
    again = merge_highwater(merged, {})
    assert again["left"]["gone"] is True
