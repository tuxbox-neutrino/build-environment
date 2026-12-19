"""Read an opkg feed: Packages indexes, version order and ipk contents.

Pure functions over files already on disk; nothing here touches the network.
"""
from __future__ import annotations

import gzip
import io
import lzma
import posixpath
import re
import tarfile
import zlib
from dataclasses import dataclass
from pathlib import Path

_MANDATORY = ("Package", "Version", "Architecture", "Filename", "Size",
              "SHA256sum")
#: What the fields that name, locate and verify a package may hold. A
#: file name is used as it stands in the URL opkg builds, so it is limited
#: to characters that need no escaping there; a size has at most 20 digits.
_PACKAGE_NAME = re.compile(r"[a-z0-9][a-z0-9+.-]*")
_FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+~-]*\.ipk")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SIZE = re.compile(r"[0-9]{1,20}")
#: An architecture directory of a feed: a plain name, no dot first.
_ARCH_DIR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_AR_MAGIC = b"!<arch>\n"
_AR_HEADER = 60
_AR_END = b"`\n"
_COMPRESSIONS = ("gz", "xz", "bz2")
#: What reading a damaged compressed tar can raise.
_TAR_ERRORS = (tarfile.TarError, OSError, EOFError, lzma.LZMAError,
               zlib.error)
#: Separates the dependencies and the alternatives of one dependency.
_DEPENDS_SPLIT = re.compile(r"[,|]")


@dataclass(frozen=True)
class Package:
    name: str
    version: str
    architecture: str
    filename: str
    size: int
    sha256: str
    depends: tuple[str, ...] = ()  # package names only, constraints stripped
    pre_depends: tuple[str, ...] = ()  # the same for Pre-Depends
    recipe: str = ""  # the recipe the field OE names; "" without one


def _depends_names(value: str) -> tuple[str, ...]:
    """Names in a Depends field; every alternative of "a | b" is listed."""
    names = (entry.split(None, 1)[0].split("(", 1)[0]
             for entry in _DEPENDS_SPLIT.split(value) if entry.strip())
    return tuple(name for name in names if name)


def _shown(value: str) -> str:
    """A value that failed a check, short and on one line."""
    return repr(value[:40])


def _stanza_to_package(fields: dict[str, str], doubled: set[str]) -> Package:
    """The package one stanza describes; ValueError names package and field.

    Messages never repeat the stanza: they end up in public issues.
    """
    if "Package" in doubled:
        raise ValueError("Stanza: Feld Package steht doppelt")
    name = fields.get("Package")
    if name is None:
        raise ValueError("Stanza ohne Feld Package")
    if not name:
        raise ValueError("Stanza: Feld Package ist leer")
    if not _PACKAGE_NAME.fullmatch(name):
        raise ValueError(f"Paket {_shown(name)}: Feld Package ist kein "
                         f"gueltiger Paketname")
    if doubled:
        raise ValueError(f"{name}: Feld {min(doubled)} steht doppelt")
    for key in _MANDATORY:
        if key not in fields:
            raise ValueError(f"{name}: Feld {key} fehlt")
        if not fields[key]:
            raise ValueError(f"{name}: Feld {key} ist leer")
    version = fields["Version"]
    if any(char.isspace() for char in version):
        raise ValueError(f"{name}: Version enthaelt Leerraum")
    if not epoch_in_range(version):
        raise ValueError(
            f"{name}: Epoch ausserhalb des Bereichs, den opkg vergleicht")
    if not _SIZE.fullmatch(fields["Size"]):
        raise ValueError(f"{name}: Size ist keine Zahl")
    if not _SHA256.fullmatch(fields["SHA256sum"]):
        raise ValueError(f"{name}: SHA256sum ist keine SHA-256-Pruefsumme")
    if not _FILENAME.fullmatch(fields["Filename"]):
        raise ValueError(f"{name}: Filename ist kein einfacher ipk-Name")
    return Package(name=name, version=version,
                   architecture=fields["Architecture"],
                   filename=fields["Filename"], size=int(fields["Size"]),
                   sha256=fields["SHA256sum"],
                   depends=_depends_names(fields.get("Depends", "")),
                   pre_depends=_depends_names(fields.get("Pre-Depends", "")),
                   recipe=fields.get("OE", ""))


def parse_index(text: str) -> dict[str, Package]:
    """Parse the text of a Packages file into packages by name.

    Lines end at a line feed only, as opkg reads them, so no other line
    separator inside a value can start a field of its own.
    """
    packages: dict[str, Package] = {}
    fields: dict[str, str] = {}
    doubled: set[str] = set()
    last = ""

    def close() -> None:
        nonlocal fields, doubled, last
        if fields:
            package = _stanza_to_package(fields, doubled)
            if package.name in packages:
                raise ValueError(f"Paket {package.name} steht doppelt im Index")
            packages[package.name] = package
        fields, doubled, last = {}, set(), ""

    for line in text.split("\n"):
        if not line.strip():
            close()
        elif line[0] in " \t":
            if not last:
                raise ValueError(
                    f"Fortsetzungszeile ohne Feld: {_shown(line)}")
            fields[last] += "\n" + line.strip()
        else:
            key, sep, value = line.partition(":")
            if not sep or not key:
                raise ValueError(f"Zeile ohne Feldnamen: {_shown(line)}")
            if key in fields:
                doubled.add(key)
            fields[key] = value.strip()
            last = key
    close()
    return packages


def read_feed(feed_dir: Path) -> dict[str, dict[str, Package]]:
    """Read every architecture directory of a feed into packages by name.

    Boxes fetch Packages.gz, so that is the index read. A plain Packages
    beside it must hold the very same bytes. Any directory whose name is
    not a plain architecture name is refused, not skipped.
    """
    feed: dict[str, dict[str, Package]] = {}
    for arch_dir in sorted(p for p in feed_dir.iterdir() if p.is_dir()):
        arch = arch_dir.name
        if not _ARCH_DIR.fullmatch(arch):
            raise RuntimeError(f"Feed: unerwartetes Verzeichnis {arch}")
        compressed = arch_dir / "Packages.gz"
        if not compressed.is_file():
            raise RuntimeError(f"Feed {arch}: Packages.gz fehlt")
        try:
            data = gzip.decompress(compressed.read_bytes())
        except (OSError, EOFError, zlib.error) as error:
            raise RuntimeError(f"Feed {arch}: Index unlesbar: {error}") \
                from None
        plain = arch_dir / "Packages"
        if plain.is_file() and plain.read_bytes() != data:
            raise RuntimeError(
                f"Feed {arch}: Packages und Packages.gz weichen voneinander ab")
        try:
            feed[arch] = parse_index(data.decode("utf-8"))
        except ValueError as error:  # includes UnicodeDecodeError
            raise RuntimeError(f"Feed {arch}: Index unlesbar: {error}") \
                from None
    return feed


def flatten(feed: dict[str, dict[str, Package]]) -> dict[str, Package]:
    """Merge the architectures; a name may live in one architecture only."""
    merged: dict[str, Package] = {}
    for packages in feed.values():
        for name, package in packages.items():
            if name in merged:
                raise RuntimeError(f"Paket {name} liegt in zwei Architekturen")
            merged[name] = package
    return merged


def _is_digit(char: str) -> bool:
    return "0" <= char <= "9"


def _order(char: str) -> int:
    """Sort weight of one non-digit character, as dpkg's order()."""
    if not char or _is_digit(char):
        return 0
    if char == "~":
        return -1
    if char.isascii() and char.isalpha():
        return ord(char)
    return ord(char) + 256


def _verrevcmp(a: str, b: str) -> int:
    i = j = 0
    while i < len(a) or j < len(b):
        while ((i < len(a) and not _is_digit(a[i])) or
               (j < len(b) and not _is_digit(b[j]))):
            diff = (_order(a[i] if i < len(a) else "") -
                    _order(b[j] if j < len(b) else ""))
            if diff:
                return diff
            i += 1
            j += 1
        while i < len(a) and a[i] == "0":
            i += 1
        while j < len(b) and b[j] == "0":
            j += 1
        first_diff = 0
        while i < len(a) and _is_digit(a[i]) and j < len(b) and _is_digit(b[j]):
            if not first_diff:
                first_diff = ord(a[i]) - ord(b[j])
            i += 1
            j += 1
        if i < len(a) and _is_digit(a[i]):
            return 1
        if j < len(b) and _is_digit(b[j]):
            return -1
        if first_diff:
            return first_diff
    return 0


#: opkg compares epochs as 32-bit integers; a higher one is ordered wrongly.
EPOCH_LIMIT = 2 ** 31


def epoch_in_range(version: str) -> bool:
    """False when version carries an epoch of EPOCH_LIMIT or more.

    An epoch is a run of ASCII digits before the first colon. Ten digits
    hold every value below EPOCH_LIMIT; a longer run is refused unread.
    """
    head, sep, _ = version.partition(":")
    if not sep or not (head.isascii() and head.isdigit()):
        return True
    return len(head) <= 10 and int(head) < EPOCH_LIMIT


def _split_version(version: str) -> tuple[tuple[int, str], str, str]:
    """Epoch as a sort key, upstream version and revision.

    The epoch key is (number of digits, digits) without leading zeros,
    which orders like the number without converting it, so no epoch can
    make the comparison fail.
    """
    epoch = ""
    head, sep, rest = version.partition(":")
    if sep and (not head or (head.isascii() and head.isdigit())):
        epoch, version = head.lstrip("0"), rest
    upstream, sep, revision = version.rpartition("-")
    if not sep:
        upstream, revision = version, ""
    return (len(epoch), epoch), upstream, revision


def compare_versions(a: str, b: str) -> int:
    """Order two versions as dpkg and opkg do: -1, 0 or 1.

    Never raises; whether an epoch is one opkg can compare is checked by
    epoch_in_range where versions are read.
    """
    epoch_a, upstream_a, revision_a = _split_version(a)
    epoch_b, upstream_b, revision_b = _split_version(b)
    if epoch_a != epoch_b:
        return 1 if epoch_a > epoch_b else -1
    result = (_verrevcmp(upstream_a, upstream_b) or
              _verrevcmp(revision_a, revision_b))
    return (result > 0) - (result < 0)


def _ar_parts(path: Path) -> dict[str, tuple[str, bytes]]:
    """The control and data archives of an ipk, read in one pass.

    Returns "control" and "data" (when present) mapped to the compression
    and the bytes of control.tar.* and data.tar.*; an ipk needs data.
    """
    def broken() -> RuntimeError:
        return RuntimeError(f"{path.name}: kein ipk")

    parts: dict[str, tuple[str, bytes]] = {}
    with path.open("rb") as handle:
        if handle.read(len(_AR_MAGIC)) != _AR_MAGIC:
            raise broken()
        while True:
            header = handle.read(_AR_HEADER)
            if not header:
                break
            if len(header) != _AR_HEADER or header[58:60] != _AR_END:
                raise broken()
            name = header[:16].decode("ascii", "replace").strip().rstrip("/")
            field = header[48:58].strip()
            if not field.isdigit():
                raise broken()
            size = int(field)
            part = next((part for part in ("control", "data")
                         if name.startswith(f"{part}.tar.")), None)
            if part is None:
                handle.seek(size + size % 2, io.SEEK_CUR)
                continue
            suffix = name[len(part) + len(".tar."):]
            if suffix not in _COMPRESSIONS:
                raise RuntimeError(
                    f"{path.name}: unbekannte Kompression {suffix}")
            if part in parts:
                raise RuntimeError(f"{path.name}: Mitglied {name} ist doppelt")
            data = handle.read(size)
            if len(data) != size:
                raise broken()
            parts[part] = (suffix, data)
            handle.seek(size % 2, io.SEEK_CUR)
    if "data" not in parts:
        raise broken()
    return parts


def _normalise(name: str) -> str:
    """A member name as extraction resolves it; "" for the archive root.

    "./", repeated slashes, "." and ".." components and a leading "/" all
    land on the same path when the archive is unpacked on a box.
    """
    path = posixpath.normpath(name).lstrip("/")
    return "" if path == "." else path


def _open_tar(path: Path, part: tuple[str, bytes]) -> tarfile.TarFile:
    suffix, data = part
    try:
        return tarfile.open(fileobj=io.BytesIO(data), mode=f"r:{suffix}")
    except _TAR_ERRORS as error:
        raise RuntimeError(f"{path.name}: Datenarchiv unlesbar ({error})") \
            from None


def _open_data(path: Path) -> tarfile.TarFile:
    return _open_tar(path, _ar_parts(path)["data"])


def _members(path: Path, tar: tarfile.TarFile
             ) -> list[tuple[str, tarfile.TarInfo]]:
    """Every member but the root by normalised name; refuses a name twice.

    A name given twice leaves it open which content a box ends up with,
    and a check could read the other one.
    """
    try:
        entries = tar.getmembers()
    except _TAR_ERRORS as error:
        raise RuntimeError(f"{path.name}: Datenarchiv unlesbar ({error})") \
            from None
    members: list[tuple[str, tarfile.TarInfo]] = []
    seen: set[str] = set()
    for entry in entries:
        name = _normalise(entry.name)
        if not name:
            continue
        if name in seen:
            raise RuntimeError(f"{path.name}: Mitglied {name} ist doppelt")
        seen.add(name)
        members.append((name, entry))
    return members


def contains_bytes(stream, needle: bytes, chunk: int = 1 << 20) -> bool:
    """Whether needle occurs in what stream yields, read chunk by chunk.

    A match across two chunks is found as well; needle must not be empty.
    """
    tail = b""
    while True:
        block = stream.read(chunk)
        if not block:
            return False
        data = tail + block
        if needle in data:
            return True
        tail = data[-(len(needle) - 1):] if len(needle) > 1 else b""


def ipk_contains(path: Path, needle: bytes) -> list[str]:
    """The files of an ipk's data archive whose content holds needle."""
    found: list[str] = []
    with _open_data(path) as tar:
        try:
            for entry in tar:
                if not entry.isfile():
                    continue
                stream = tar.extractfile(entry)
                if stream is not None and contains_bytes(stream, needle):
                    found.append(_normalise(entry.name))
        except _TAR_ERRORS as error:
            raise RuntimeError(f"{path.name}: Datenarchiv unlesbar ({error})") \
                from None
    return found


def ipk_members(path: Path) -> list[str]:
    """Normalised names of everything but directories in the data archive."""
    with _open_data(path) as tar:
        return [name for name, entry in _members(path, tar)
                if not entry.isdir()]


def ipk_links(path: Path) -> dict[str, tuple[str, str]]:
    """Links of the data archive by member name: (kind, target).

    kind is "symbolic", with the target as written, which resolves beside
    the link, or "hard", with the member it shares its content with.
    """
    with _open_data(path) as tar:
        return {name: (("symbolic", entry.linkname) if entry.issym()
                       else ("hard", _normalise(entry.linkname)))
                for name, entry in _members(path, tar)
                if entry.issym() or entry.islnk()}


def _control_fields(path: Path, part: tuple[str, bytes]) -> dict[str, str]:
    """The fields of the control file in an ipk's control archive."""
    with _open_tar(path, part) as tar:
        try:
            for name, entry in _members(path, tar):
                if name == "control" and entry.isfile():
                    text = tar.extractfile(entry).read().decode("utf-8")
                    break
            else:
                raise RuntimeError(f"{path.name}: Steuerdaten fehlen")
        except (*_TAR_ERRORS, UnicodeDecodeError) as error:
            raise RuntimeError(
                f"{path.name}: Steuerdaten unlesbar ({error})") from None
    fields: dict[str, str] = {}
    for line in text.split("\n"):
        key, sep, value = line.partition(":")
        if sep and key and line[0] not in " \t":
            fields[key] = value.strip()
    return fields


def ipk_manifest(path: Path, with_members: bool = True
                 ) -> tuple[dict[str, str], list[str]]:
    """The control fields of an ipk and, with_members, its member names.

    Both come from one read of the archive; members are the normalised
    names of everything but directories in the data archive.
    """
    parts = _ar_parts(path)
    if "control" not in parts:
        raise RuntimeError(f"{path.name}: Steuerdaten fehlen")
    control = _control_fields(path, parts["control"])
    if not with_members:
        return control, []
    with _open_tar(path, parts["data"]) as tar:
        return control, [name for name, entry in _members(path, tar)
                         if not entry.isdir()]


def ipk_has(path: Path, member: str) -> bool:
    """Whether the data archive holds member, of any kind."""
    wanted = _normalise(member)
    with _open_data(path) as tar:
        return any(name == wanted for name, _ in _members(path, tar))


def ipk_read(path: Path, member: str) -> bytes | None:
    """Content of one regular file of the data archive, None when absent."""
    wanted = _normalise(member)
    with _open_data(path) as tar:
        for name, entry in _members(path, tar):
            if name == wanted and entry.isfile():
                try:
                    return tar.extractfile(entry).read()
                except _TAR_ERRORS as error:
                    raise RuntimeError(
                        f"{path.name}: Datenarchiv unlesbar ({error})") \
                        from None
    return None
