"""Read an opkg feed: Packages indexes, version order and ipk contents.

Pure functions over files already on disk; nothing here touches the network.
"""
from __future__ import annotations

import io
import lzma
import re
import tarfile
import zlib
from dataclasses import dataclass
from pathlib import Path

_MANDATORY = ("Package", "Version", "Architecture", "Filename", "Size",
              "SHA256sum")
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


def _depends_names(value: str) -> tuple[str, ...]:
    """Names in a Depends field; every alternative of "a | b" is listed."""
    names = (entry.split(None, 1)[0].split("(", 1)[0]
             for entry in _DEPENDS_SPLIT.split(value) if entry.strip())
    return tuple(name for name in names if name)


def _stanza_to_package(fields: dict[str, str]) -> Package:
    missing = [key for key in _MANDATORY if key not in fields]
    if missing:
        raise ValueError(f"Stanza ohne {', '.join(missing)}: {fields}")
    try:
        size = int(fields["Size"])
    except ValueError:
        raise ValueError(f"{fields['Package']}: Size ist keine Zahl") from None
    return Package(name=fields["Package"], version=fields["Version"],
                   architecture=fields["Architecture"],
                   filename=fields["Filename"], size=size,
                   sha256=fields["SHA256sum"],
                   depends=_depends_names(fields.get("Depends", "")))


def parse_index(text: str) -> dict[str, Package]:
    """Parse the text of a Packages file into packages by name."""
    packages: dict[str, Package] = {}
    fields: dict[str, str] = {}
    last = ""

    def close() -> None:
        nonlocal fields, last
        if fields:
            package = _stanza_to_package(fields)
            if package.name in packages:
                raise ValueError(f"Paket {package.name} steht doppelt im Index")
            packages[package.name] = package
        fields, last = {}, ""

    for line in text.splitlines():
        if not line.strip():
            close()
        elif line[0] in " \t":
            if not last:
                raise ValueError(f"Fortsetzungszeile ohne Feld: {line!r}")
            fields[last] += "\n" + line.strip()
        else:
            key, sep, value = line.partition(":")
            if not sep or not key:
                raise ValueError(f"Zeile ohne Feldnamen: {line!r}")
            fields[key] = value.strip()
            last = key
    close()
    return packages


def read_feed(feed_dir: Path) -> dict[str, dict[str, Package]]:
    """Read every architecture directory of a feed into packages by name."""
    feed: dict[str, dict[str, Package]] = {}
    for arch_dir in sorted(p for p in feed_dir.iterdir() if p.is_dir()):
        index = arch_dir / "Packages"
        if not index.is_file():
            raise RuntimeError(f"Feed {arch_dir.name}: Packages fehlt")
        try:
            feed[arch_dir.name] = parse_index(index.read_bytes().decode("utf-8"))
        except ValueError as error:  # includes UnicodeDecodeError
            raise RuntimeError(
                f"Feed {arch_dir.name}: Index unlesbar: {error}") from None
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


def _split_version(version: str) -> tuple[int, str, str]:
    epoch = 0
    head, sep, rest = version.partition(":")
    if sep and (not head or (head.isascii() and head.isdigit())):
        epoch, version = int(head or 0), rest
    upstream, sep, revision = version.rpartition("-")
    if not sep:
        upstream, revision = version, ""
    return epoch, upstream, revision


def compare_versions(a: str, b: str) -> int:
    """Order two versions as dpkg and opkg do: -1, 0 or 1."""
    epoch_a, upstream_a, revision_a = _split_version(a)
    epoch_b, upstream_b, revision_b = _split_version(b)
    if epoch_a != epoch_b:
        return 1 if epoch_a > epoch_b else -1
    result = (_verrevcmp(upstream_a, upstream_b) or
              _verrevcmp(revision_a, revision_b))
    return (result > 0) - (result < 0)


def _data_archive(path: Path) -> tuple[str, bytes]:
    """Suffix and bytes of the data.tar.* member of an ipk."""
    def broken() -> RuntimeError:
        return RuntimeError(f"{path.name}: kein ipk")

    with path.open("rb") as handle:
        if handle.read(len(_AR_MAGIC)) != _AR_MAGIC:
            raise broken()
        while True:
            header = handle.read(_AR_HEADER)
            if not header:
                raise broken()
            if len(header) != _AR_HEADER or header[58:60] != _AR_END:
                raise broken()
            name = header[:16].decode("ascii", "replace").strip().rstrip("/")
            field = header[48:58].strip()
            if not field.isdigit():
                raise broken()
            size = int(field)
            if name.startswith("data.tar."):
                suffix = name[len("data.tar."):]
                if suffix not in _COMPRESSIONS:
                    raise RuntimeError(
                        f"{path.name}: unbekannte Kompression {suffix}")
                data = handle.read(size)
                if len(data) != size:
                    raise broken()
                return suffix, data
            handle.seek(size + size % 2, io.SEEK_CUR)


def _normalise(name: str) -> str:
    return name[2:] if name.startswith("./") else name


def _open_data(path: Path) -> tarfile.TarFile:
    suffix, data = _data_archive(path)
    try:
        return tarfile.open(fileobj=io.BytesIO(data), mode=f"r:{suffix}")
    except _TAR_ERRORS as error:
        raise RuntimeError(f"{path.name}: Datenarchiv unlesbar ({error})") \
            from None


def ipk_members(path: Path) -> list[str]:
    """Names of the files in the data archive, without leading "./"."""
    with _open_data(path) as tar:
        try:
            return [_normalise(m.name) for m in tar
                    if not m.isdir() and _normalise(m.name) not in ("", ".")]
        except _TAR_ERRORS as error:
            raise RuntimeError(
                f"{path.name}: Datenarchiv unlesbar ({error})") from None


def ipk_read(path: Path, member: str) -> bytes | None:
    """Content of one file of the data archive, None when it is absent."""
    wanted = _normalise(member)
    with _open_data(path) as tar:
        try:
            for entry in tar:
                if _normalise(entry.name) == wanted and entry.isfile():
                    return tar.extractfile(entry).read()
        except _TAR_ERRORS as error:
            raise RuntimeError(
                f"{path.name}: Datenarchiv unlesbar ({error})") from None
    return None
