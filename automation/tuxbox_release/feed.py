"""The opkg package feed of one version line."""
from __future__ import annotations

import ipaddress
import re
import shutil
import tarfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from .config import Config

#: What a box needs from the feed: the packages and their index.
FEED_FILES = ("*.ipk", "Packages", "Packages.gz")
#: A feed line or PR authority names a directory or a database; neither may
#: start with a dot or contain a separator.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: A calendar month names a release, not a version line.
_MONTH = re.compile(r"\d{4}\.\d{2}")


def feed_line_problem(line: str) -> str | None:
    """Reject a feed line that is not a plain directory name or a month."""
    if not _NAME.fullmatch(line) or _MONTH.fullmatch(line):
        return "TUXBOX_FEED_LINE fehlt oder ist ungueltig"
    return None


def feed_dest_path(dest: str) -> str:
    """The path part of an rsync destination.

    What follows the first colon when the destination names a host (a
    colon before any slash, as rsync reads it), otherwise all of it.
    """
    host, sep, path = dest.partition(":")
    return path if sep and "/" not in host else dest


def _feed_dest_problem(dest: str) -> str | None:
    """Reject a destination the upload cannot anchor --link-dest in.

    The generation is uploaded to "<dest><line>/.gen/..." and linked
    against "/<path part>/<line>/.gen/...": the path part has to be empty
    (rrsync maps the leading slash to the directory it restricts to) or
    absolute (a plain login), and the destination has to end where a
    path can be appended.
    """
    if "://" in dest:
        return "TUXBOX_FEED_DEST: eine rsync-URL wird nicht unterstuetzt"
    path = feed_dest_path(dest)
    if path and not path.startswith("/"):
        return "TUXBOX_FEED_DEST: der Pfad muss leer oder absolut sein"
    if not dest.endswith((":", "/")):
        return 'TUXBOX_FEED_DEST muss auf ":" oder "/" enden'
    return None


def feed_config_problem(cfg: Config) -> str | None:
    """Reject a release feed that cannot be used by boxes outside the LAN."""
    if not cfg.feed_base_url or not cfg.feed_dest:
        return "TUXBOX_FEED_BASE_URL und TUXBOX_FEED_DEST muessen beide gesetzt sein"
    problem = _feed_dest_problem(cfg.feed_dest)
    if problem:
        return problem
    try:
        url = urlsplit(cfg.feed_base_url)
        url.port  # Accessing it rejects malformed port numbers.
    except ValueError:
        return "TUXBOX_FEED_BASE_URL ist keine gueltige HTTPS-URL"
    if (url.scheme != "https" or not url.hostname or url.username or
            url.password or url.query or url.fragment):
        return "TUXBOX_FEED_BASE_URL muss eine oeffentliche HTTPS-URL sein"
    host = url.hostname.lower()
    if "." not in host or host.endswith((".local", ".lan", ".internal",
                                           ".home.arpa", ".fritz.box")):
        return "TUXBOX_FEED_BASE_URL darf keinen lokalen Host nennen"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not address.is_global:
            return "TUXBOX_FEED_BASE_URL darf keine private IP enthalten"
    problem = feed_line_problem(cfg.feed_line)
    if problem:
        return problem
    if not _NAME.fullmatch(cfg.pr_authority):
        return "TUXBOX_PR_AUTHORITY fehlt oder ist ungueltig"
    return None


def image_feed_url(cfg: Config, machine: str) -> str:
    """Where an image of this line looks for its packages."""
    return f"{cfg.feed_base_url.rstrip('/')}/{cfg.feed_line}/{machine}"


def generation_url(cfg: Config, machine: str, build_id: str) -> str:
    """Where the packages of one build are kept, apart from the line's feed."""
    return (f"{cfg.feed_base_url.rstrip('/')}/{cfg.feed_line}/.gen/"
            f"{machine}/{build_id}")


def verify_image_feed(image: Path, feed_url: str,
                      architectures: set[str]) -> None:
    """Read the flash archive and prove its opkg sources match this release.

    Current monthly machines (HD51, HD60, H7) carry rootfs.tar.bz2 in their
    multi.zip. An unknown image layout must stop publishing until inspected.
    """
    try:
        with zipfile.ZipFile(image) as archive:
            roots = [name for name in archive.namelist()
                     if name.endswith("/rootfs.tar.bz2")]
            if len(roots) != 1:
                raise RuntimeError(f"{image.name}: genau ein rootfs.tar.bz2 erwartet")
            with archive.open(roots[0]) as rootfs:
                with tarfile.open(fileobj=rootfs, mode="r|bz2") as tar:
                    for member in tar:
                        if member.name.lstrip("./") == "etc/opkg/base-feeds.conf":
                            if not member.isfile() or member.size > 65536:
                                raise RuntimeError(f"{image.name}: base-feeds.conf ungueltig")
                            stream = tar.extractfile(member)
                            if stream is None:
                                raise RuntimeError(f"{image.name}: base-feeds.conf nicht lesbar")
                            content = stream.read().decode("utf-8")
                            break
                    else:
                        raise RuntimeError(f"{image.name}: base-feeds.conf fehlt")
    except (OSError, UnicodeError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"{image.name}: Feed-Pruefung im Image fehlgeschlagen: {exc}") from exc

    actual = {}
    for line in content.splitlines():
        fields = line.split()
        if fields and fields[0].startswith("src") and fields[0] != "src/gz":
            raise RuntimeError(f"{image.name}: unerwarteter opkg-Quellentyp")
        if fields and fields[0] == "src/gz":
            if len(fields) != 3 or fields[1] in actual:
                raise RuntimeError(f"{image.name}: ungueltige opkg-Quelle")
            actual[fields[1]] = fields[2]
    expected = {arch: f"{feed_url}/{arch}" for arch in architectures}
    if not expected or actual != expected:
        raise RuntimeError(
            f"{image.name}: opkg-Quellen stimmen nicht mit dem Release-Feed ueberein")


def collect_feed(deploy_ipk: Path, dest: Path) -> Path | None:
    """Copy the build's feed out of TMPDIR before cleanup_tmpdir removes it.

    Only the packages and their indexes; Packages.stamps and the empty
    top-level Packages are build bookkeeping.
    """
    deploy_ipk = Path(deploy_ipk)
    if not deploy_ipk.is_dir():
        return None
    copied = False
    for arch in sorted(p for p in deploy_ipk.iterdir() if p.is_dir()):
        for pattern in FEED_FILES:
            for source in arch.glob(pattern):
                (dest / arch.name).mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, dest / arch.name / source.name)
                copied = True
    return dest if copied else None
