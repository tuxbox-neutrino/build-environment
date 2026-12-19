"""Build small opkg feeds for tests: ipk files and their Packages indexes.

Deliberately independent of tuxbox_release.feedindex, so that a bug in the
reader cannot be hidden by the code that builds its test input.
"""
from __future__ import annotations

import bz2
import gzip
import hashlib
import io
import lzma
import tarfile
from pathlib import Path

_AR_MAGIC = b"!<arch>\n"


def _ar_member(name: str, data: bytes) -> bytes:
    header = (f"{name + '/':<16}{0:<12}{0:<6}{0:<6}{'100644':<8}"
              f"{len(data):<10}").encode("ascii") + b"`\n"
    assert len(header) == 60
    return header + data + (b"\n" if len(data) % 2 else b"")


#: Files of a data archive; a list may name a path twice.
Entries = dict[str, bytes] | list[tuple[str, bytes]]


def _tar(entries: Entries, compression: str,
         links: dict[str, str] | None = None,
         hardlinks: dict[str, str] | None = None,
         dirs: list[str] | None = None) -> bytes:
    """A tar of entries (a list may name a path twice), links and dirs."""
    raw = io.BytesIO()
    pairs = entries.items() if isinstance(entries, dict) else entries
    with tarfile.open(fileobj=raw, mode="w") as tar:
        root = tarfile.TarInfo("./")
        root.type = tarfile.DIRTYPE
        root.mode = 0o755
        tar.addfile(root)
        for path, content in pairs:
            info = tarfile.TarInfo("./" + path)
            info.size = len(content)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
        for path in dirs or []:
            info = tarfile.TarInfo("./" + path)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            tar.addfile(info)
        for path, target in (links or {}).items():
            info = tarfile.TarInfo("./" + path)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            info.mode = 0o777
            tar.addfile(info)
        for path, target in (hardlinks or {}).items():
            info = tarfile.TarInfo("./" + path)
            info.type = tarfile.LNKTYPE
            info.linkname = "./" + target
            info.mode = 0o644
            tar.addfile(info)
    payload = raw.getvalue()
    if compression == "gz":
        return gzip.compress(payload, mtime=0)
    if compression == "xz":
        return lzma.compress(payload)
    if compression == "bz2":
        return bz2.compress(payload)
    raise ValueError(f"unsupported compression {compression}")


def make_ipk(directory: Path, name: str, version: str, arch: str,
             files: Entries | None = None, depends: str = "",
             compression: str = "xz", pre_depends: str = "",
             links: dict[str, str] | None = None,
             hardlinks: dict[str, str] | None = None, oe: str = "",
             dirs: list[str] | None = None) -> Path:
    """Write <name>_<version without epoch>_<arch>.ipk and return its path.

    oe is the recipe the control data names in its OE field; none if "".
    """
    directory.mkdir(parents=True, exist_ok=True)
    control = f"Package: {name}\nVersion: {version}\nArchitecture: {arch}\n"
    if oe:
        control += f"OE: {oe}\n"
    if depends:
        control += f"Depends: {depends}\n"
    if pre_depends:
        control += f"Pre-Depends: {pre_depends}\n"
    control_tar = _tar({"control": control.encode()}, "gz")
    if compression == "zst":
        data_member, data = "data.tar.zst", b"not a real zstd stream"
    else:
        data_member = f"data.tar.{compression}"
        data = _tar(files or {}, compression, links, hardlinks, dirs)
    file_version = version.split(":", 1)[1] if ":" in version else version
    path = directory / f"{name}_{file_version}_{arch}.ipk"
    path.write_bytes(_AR_MAGIC + _ar_member("debian-binary", b"2.0\n") +
                     _ar_member("control.tar.gz", control_tar) +
                     _ar_member(data_member, data))
    return path


def _control_of(ipk: Path) -> dict[str, str]:
    blob = ipk.read_bytes()
    pos = len(_AR_MAGIC)
    while pos < len(blob):
        name = blob[pos:pos + 16].decode().strip().rstrip("/")
        size = int(blob[pos + 48:pos + 58])
        body = blob[pos + 60:pos + 60 + size]
        pos += 60 + size + size % 2
        if name == "control.tar.gz":
            with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
                text = tar.extractfile("./control").read().decode()
            return dict(line.split(": ", 1) for line in text.splitlines())
    raise AssertionError(f"{ipk}: no control archive")


def write_indexes(arch_dir: Path) -> None:
    """Write Packages and Packages.gz for every *.ipk in arch_dir."""
    stanzas = []
    for ipk in sorted(arch_dir.glob("*.ipk")):
        control = _control_of(ipk)
        fields = [("Package", control["Package"]),
                  ("Version", control["Version"])]
        for key in ("Depends", "Pre-Depends"):
            if key in control:
                fields.append((key, control[key]))
        fields += [
            ("Architecture", control["Architecture"]),
            ("SHA256sum", hashlib.sha256(ipk.read_bytes()).hexdigest()),
            ("Size", str(ipk.stat().st_size)),
            ("Filename", ipk.name),
            ("Description", f"Test package {control['Package']}"),
        ]
        if "OE" in control:  # the index carries the recipe, as Yocto's does
            fields.append(("OE", control["OE"]))
        stanzas.append("".join(f"{key}: {value}\n" for key, value in fields))
    text = "\n".join(stanzas)
    (arch_dir / "Packages").write_text(text)
    (arch_dir / "Packages.gz").write_bytes(gzip.compress(text.encode(),
                                                         mtime=0))


def make_feed(root: Path, packages: dict[str, list[dict]]) -> Path:
    """Build every ipk under root/<arch>/ plus its indexes; return root."""
    for arch, entries in packages.items():
        arch_dir = root / arch
        arch_dir.mkdir(parents=True, exist_ok=True)
        for entry in entries:
            make_ipk(arch_dir, entry["name"], entry["version"], arch,
                     files=entry.get("files"), depends=entry.get("depends", ""),
                     compression=entry.get("compression", "xz"),
                     pre_depends=entry.get("pre_depends", ""),
                     links=entry.get("links"),
                     hardlinks=entry.get("hardlinks"),
                     oe=entry.get("oe", ""))
        write_indexes(arch_dir)
    return root
