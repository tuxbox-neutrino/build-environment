"""Guard a new feed against changes that would strand boxes on opkg upgrade.

opkg installs a package only when its version is higher than the installed
one and trusts a file name to stand for one content. Before a new feed
replaces the published one it is compared with the high-water table (every
version ever published for the machine) and with the files of the last
released state. Pure apart from reading files under the two directories.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .feedindex import (Package, compare_versions, epoch_in_range, flatten,
                        ipk_links, ipk_manifest, ipk_members, ipk_read,
                        read_feed)

#: Finding kinds the operator may approve for one run.
APPROVABLE = frozenset({"vanished", "kernel-bound-changed", "too-many-changes",
                        "rolled-back"})
#: Package that carries the list of packages dropped on purpose.
META_PACKAGE = "tuxbox-image-content"
#: Member of META_PACKAGE with one package name per line.
REMOVAL_LIST = "usr/share/tuxbox/removed-packages"
#: Packages a recipe splits off beside its main package. They leave the
#: feed together with it, so a listed name stands for them as well.
REMOVAL_COMPANION_SUFFIXES = ("-dbg", "-dev", "-doc", "-staticdev", "-src",
                              "-ptest", "-lic")
_LOCALE = "-locale-"

_KERNEL_IMAGE = "kernel-image"
#: Where kernel modules live, with and without a merged /usr.
_MODULES = ("lib/modules/", "usr/lib/modules/")
_KERNEL_DEPENDENCY = re.compile(r"kernel-\d")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_FINGERPRINT = re.compile(r"[0-9a-f]{12}")
_CHUNK = 1 << 20


@dataclass(frozen=True)
class Finding:
    """One reason not to publish a feed.

    kind is one of backwards, same-version-changed, same-file-changed,
    vanished, kernel-bound-changed, kernel-image-changed, too-many-changes,
    or rolled-back, which the release adds while a rollback holds the line.
    """
    kind: str
    package: str
    old: str = ""
    new: str = ""
    detail: str = ""


@dataclass(frozen=True)
class Change:
    package: str
    old: str  # "" for a package the table does not know
    new: str


@dataclass(frozen=True)
class GuardResult:
    findings: tuple[Finding, ...]
    changes: tuple[Change, ...]
    kernel_digest: str  # "" when the feed has no kernel-image package
    #: Left the feed and are on the removal list, or companions of a name
    #: on it that the released index names with the same recipe.
    removed: frozenset[str]
    #: Set by the release: what an approval of these findings must name.
    fingerprint: str = ""


def _located(feed: dict[str, dict[str, Package]]
             ) -> dict[str, tuple[str, Package]]:
    """Packages by name with the architecture directory that holds them."""
    flatten(feed)  # refuses a name in two architectures
    return {name: (arch, package)
            for arch, packages in feed.items()
            for name, package in packages.items()}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _mismatch(arch: str, package: Package) -> RuntimeError:
    return RuntimeError(
        f"Feed {arch}/{package.filename}: Datei passt nicht zum Index")


def _staged_file(feed_dir: Path, arch: str, package: Package) -> Path:
    """The ipk the index names; it must exist with the indexed size."""
    name = package.filename
    if not name or "/" in name or name in (".", ".."):
        raise _mismatch(arch, package)
    path = feed_dir / arch / name
    if not path.is_file() or path.stat().st_size != package.size:
        raise _mismatch(arch, package)
    return path


def _control(path: Path, arch: str, package: Package, with_members: bool
             ) -> tuple[dict[str, str], list[str]]:
    """The control fields of path and, with_members, its member names.

    path must be the ipk of package: its control data must name the
    package, version and architecture of the index entry.
    """
    control, members = ipk_manifest(path, with_members=with_members)
    if (control.get("Package"), control.get("Version"),
            control.get("Architecture")) != (
                package.name, package.version, package.architecture):
        raise RuntimeError(f"Feed {arch}/{package.filename}: Paketdaten "
                           f"passen nicht zum Index")
    return control, members


def indexed_control(feed_dir: Path, arch: str, package: Package
                    ) -> dict[str, str]:
    """The control fields of the ipk the index entry package names.

    The file is checked as evaluate checks it: it must be there with the
    indexed size and SHA-256, and its control data must name the package,
    version and architecture of the entry. Raises RuntimeError otherwise.
    """
    path = _staged_file(feed_dir, arch, package)
    if _sha256(path) != package.sha256:
        raise _mismatch(arch, package)
    return _control(path, arch, package, with_members=False)[0]


def is_kernel_image(name: str) -> bool:
    """True for a package that carries the kernel image (kernel-image*).

    These are the packages kernel_image_digest covers.
    """
    return name.startswith(_KERNEL_IMAGE)


def kernel_image_digest(feed_dir: Path, feed) -> str:
    """SHA-256 over the files and links of every kernel-image* package.

    Hashes member names with the contents of regular files and the
    targets of links, not versions, so a rebuilt package with the same
    kernel keeps the digest. A symbolic link is "<member> -> <target>" and
    a hard link "<member> => <target>": the same target string names
    another file for each. "" when no such package exists.
    """
    lines = []
    found = False
    for name, (arch, package) in sorted(_located(feed).items()):
        if not is_kernel_image(name):
            continue
        found = True
        path = feed_dir / arch / package.filename
        links = ipk_links(path)
        for member in ipk_members(path):
            if member in links:
                kind, target = links[member]
                arrow = "->" if kind == "symbolic" else "=>"
                lines.append(f"{member} {arrow} {target}\n")
                continue
            content = ipk_read(path, member)
            if content is not None:
                lines.append(f"{member} {hashlib.sha256(content).hexdigest()}\n")
    if not found:
        return ""
    return hashlib.sha256("".join(sorted(lines)).encode()).hexdigest()


def removal_list(feed_dir: Path, feed) -> frozenset[str]:
    """Names listed in REMOVAL_LIST of META_PACKAGE; empty when absent."""
    located = _located(feed).get(META_PACKAGE)
    if located is None:
        return frozenset()
    arch, package = located
    content = ipk_read(feed_dir / arch / package.filename, REMOVAL_LIST)
    if content is None:
        return frozenset()
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise RuntimeError(
            f"{package.filename}: {REMOVAL_LIST} ist kein UTF-8") from None
    names = (line.split("#", 1)[0].strip() for line in text.splitlines())
    return frozenset(name for name in names if name)


def _companion_of(name: str, listed: frozenset[str]) -> list[str]:
    """The listed names that name is a companion of, by name alone.

    A companion is a listed name followed by one of
    REMOVAL_COMPANION_SUFFIXES, or a name that starts with a listed name
    followed by "-locale-".
    """
    bases = [name[:-len(suffix)] for suffix in REMOVAL_COMPANION_SUFFIXES
             if name.endswith(suffix) and name[:-len(suffix)] in listed]
    return bases + sorted(base for base in listed
                          if name.startswith(base + _LOCALE))


def is_removed(name: str, listed: frozenset[str]) -> bool:
    """True when name is on the removal list or a companion of a listed name.

    The test by name alone (see _companion_of); evaluate counts a
    companion only when the released index names one recipe for both.
    """
    return name in listed or bool(_companion_of(name, listed))


def _released_recipes(released_dir: Path | None) -> dict[str, str]:
    """The recipe the released index names for each package; {} without one.

    A package whose index entry has no OE field maps to "".
    """
    if released_dir is None:
        return {}
    return {name: package.recipe
            for name, package in flatten(read_feed(released_dir)).items()}


def _valid_entry(entry) -> bool:
    """A table entry: a version opkg can compare, a SHA-256, a real mark."""
    return (isinstance(entry, dict) and
            isinstance(entry.get("version"), str) and
            bool(entry["version"]) and epoch_in_range(entry["version"]) and
            isinstance(entry.get("sha256"), str) and
            bool(_SHA256.fullmatch(entry["sha256"])) and
            isinstance(entry.get("gone", False), bool))


def _checked_table(highwater: dict[str, dict]) -> dict[str, dict]:
    for name, entry in highwater.items():
        if not _valid_entry(entry):
            raise RuntimeError(
                f"Hochwassertabelle: {name} hat keinen gueltigen Eintrag")
    return highwater


def _kernel_bound(name: str, package: Package, members: list[str]) -> str:
    """Why a package is bound to the running kernel, "" when it is not."""
    if name == "kernel" or name.startswith("kernel-"):
        return "Name"
    for field, dependencies in (("Depends", package.depends),
                                ("Pre-Depends", package.pre_depends)):
        for dependency in dependencies:
            if _KERNEL_DEPENDENCY.match(dependency):
                return f"{field} {dependency}"
    for member in members:
        if member.startswith(_MODULES):
            return member
    return ""


def _unindexed(feed_dir: Path, feed) -> None:
    """Refuse an ipk in an architecture directory that no index names.

    The whole tree is uploaded, so a file outside the index would reach
    the server unchecked.
    """
    for arch_dir in sorted(p for p in feed_dir.iterdir() if p.is_dir()):
        named = {package.filename
                 for package in feed.get(arch_dir.name, {}).values()}
        for path in sorted(arch_dir.glob("*.ipk")):
            if path.name not in named:
                raise RuntimeError(
                    f"Feed {arch_dir.name}/{path.name}: steht nicht im Index")


def evaluate(feed_dir: Path, feed, highwater: dict[str, dict],
             released_dir: Path | None, kernel_baseline: str,
             change_limit: int) -> GuardResult:
    """Compare a staged feed with the high-water table and the released files.

    A package that left the feed is removed when the removal list names
    it, or when it is a companion of a listed name (is_removed) and the
    index of released_dir names the same, non-empty recipe for both;
    otherwise it vanished. Raises RuntimeError when a file does not
    match its index entry in size or SHA-256, a changed package's
    control data names another package, version or architecture than
    its stanza, an ipk is not in the index, an archive cannot be read or
    the released index, needed for a companion, cannot be read;
    everything else is reported as a Finding.
    """
    table = _checked_table(highwater)
    first_release = not table
    located = _located(feed)
    findings: list[Finding] = []
    changes: list[Change] = []
    digests: dict[Path, str] = {}

    def digest(path: Path) -> str:
        if path not in digests:
            digests[path] = _sha256(path)
        return digests[path]

    for name, (arch, package) in sorted(located.items()):
        path = _staged_file(feed_dir, arch, package)
        # Every file, changed or not: an unchanged entry still decides
        # what boxes download, and the meta package's removal list is
        # read from the file.
        if digest(path) != package.sha256:
            raise _mismatch(arch, package)
        entry = table.get(name)
        old = entry["version"] if entry else ""
        if entry:
            order = compare_versions(package.version, old)
            if order < 0:
                findings.append(Finding("backwards", name, old,
                                        package.version))
                continue
            if order == 0:
                if entry["sha256"] != package.sha256:
                    findings.append(Finding("same-version-changed", name, old,
                                            package.version))
                continue
        changes.append(Change(name, old, package.version))
        # What the guard judges is the stanza; the ipk must be that
        # package. Its member list comes with the same read.
        _, members = _control(path, arch, package,
                              with_members=not first_release)
        if released_dir is not None:
            released = released_dir / arch / package.filename
            if released.is_file() and digest(released) != package.sha256:
                findings.append(Finding("same-file-changed", name, old,
                                        package.version,
                                        detail=package.filename))
        if not first_release:
            reason = _kernel_bound(name, package, members)
            if reason:
                findings.append(Finding("kernel-bound-changed", name, old,
                                        package.version, detail=reason))
    _unindexed(feed_dir, feed)

    listed = removal_list(feed_dir, feed)
    removed = set()
    recipes: dict[str, str] | None = None  # read once, when needed
    for name, entry in sorted(table.items()):
        if entry.get("gone") or name in located:
            continue
        if name in listed:
            removed.add(name)
            continue
        # A companion by name leaves with the listed package only when the
        # released index names the same recipe for both; a package of
        # another recipe with a matching name vanished on its own.
        bases = _companion_of(name, listed)
        if bases:
            if recipes is None:
                recipes = _released_recipes(released_dir)
            recipe = recipes.get(name, "")
            if recipe and any(recipes.get(base) == recipe for base in bases):
                removed.add(name)
                continue
        findings.append(Finding("vanished", name, entry["version"]))

    digest = kernel_image_digest(feed_dir, feed)
    if not first_release:
        if kernel_baseline and digest != kernel_baseline:
            findings.append(Finding("kernel-image-changed", _KERNEL_IMAGE,
                                    kernel_baseline[:12], digest[:12]))
        if change_limit > 0 and len(changes) > change_limit:
            findings.append(Finding("too-many-changes", "*",
                                    new=str(len(changes)),
                                    detail=f"limit {change_limit}"))

    return GuardResult(findings=tuple(findings), changes=tuple(changes),
                       kernel_digest=digest, removed=frozenset(removed))


def fingerprint(findings: Iterable[Finding], base: str = "") -> str:
    """Short digest that names one set of findings for an approval.

    base is the newest generation the findings were judged against: an
    approval holds only for the state it was given against.
    """
    lines = sorted(f"{f.kind}|{f.package}|{f.old}|{f.new}\n" for f in findings)
    lines.append(f"base|{base}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()[:12]


def is_fingerprint(value: str) -> bool:
    """True for what fingerprint() writes: 12 lowercase hex digits."""
    return bool(_FINGERPRINT.fullmatch(value))


def is_approvable(findings: Iterable[Finding]) -> bool:
    """True only if every finding is of a kind the operator may approve."""
    return all(f.kind in APPROVABLE for f in findings)


def merge_highwater(highwater: dict[str, dict], feed,
                    gone: frozenset[str] = frozenset()) -> dict[str, dict]:
    """New table holding the higher version of the table and the feed.

    A package present in the feed is no longer gone; names in `gone` that
    the table knows are marked gone. The input table is not changed.
    """
    merged = {name: dict(entry)
              for name, entry in _checked_table(highwater).items()}
    for name, (arch, package) in _located(feed).items():
        entry = merged.get(name)
        if entry is None or compare_versions(package.version,
                                             entry["version"]) >= 0:
            merged[name] = {"version": package.version,
                            "sha256": package.sha256,
                            "filename": package.filename,
                            "architecture": arch}
        else:
            entry.pop("gone", None)
    for name in gone:
        if name in merged:
            merged[name]["gone"] = True
    return merged
