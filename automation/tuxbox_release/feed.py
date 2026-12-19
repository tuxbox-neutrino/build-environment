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
from .feedindex import (compare_versions, contains_bytes, ipk_contains,
                        ipk_has, ipk_manifest, ipk_read)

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


#: The files Neutrino's flash manager takes its update address from: the
#: package-owned one first, then the image's own.
IMAGE_UPDATE_FILES = ("etc/tuxbox/image-update.conf", "etc/image-version")
#: Packages built with a service key in them, by the start of their file
#: name: Neutrino compiles one in, tuxbox-feed-config writes the update file.
KEYED_PACKAGES = ("neutrino", "tuxbox-feed-config")
#: The first tuxbox-feed-config revision that writes the update file.
UPDATE_FILE_SINCE = "1.0-r6"


def local_service_key(cfg: Config) -> bytes | None:
    """The key of the build host's own image server, or None without one.

    It opens that server only and must never go out with an image or a
    package. Read from image-server/service-key in the checkout; never
    printed or put into a message. A missing file or a placeholder means
    no key; a file that cannot be read raises RuntimeError, since the
    searches for the key would then not run.
    """
    path = cfg.checkout / "image-server" / "service-key"
    try:
        value = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as exc:
        raise RuntimeError(f"Schluessel des lokalen Image-Servers ({path}) "
                           f"nicht lesbar: {type(exc).__name__}") from None
    if _placeholder_key(value):
        return None
    return value.encode("ascii")


def _placeholder_key(value: str) -> bool:
    """Empty, or X-only with 8 or more characters: never authenticates."""
    value = value.strip()
    return not value or (len(value) >= 8 and set(value.lower()) == {"x"})


def _key_values(content: str) -> dict[str, str]:
    """key=value lines as Neutrino reads them: # starts a comment, blanks
    around key and value and one pair of double quotes are dropped."""
    values = {}
    for line in content.splitlines():
        line = line.split("#", 1)[0]
        key, sep, value = line.partition("=")
        if not sep or not key.strip():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        values[key.strip()] = value
    return values


def verify_image_update(image: Path, update_url: str, manifest_name: str,
                        secret: bytes | None = None) -> None:
    """Prove the flash archive's online flash points at the release page.

    Both files of IMAGE_UPDATE_FILES must name update_url and
    manifest_name and carry no service key. With secret given, no regular
    file of the root file system may contain it. Reads the whole
    rootfs.tar.bz2 once.
    """
    found: dict[str, str] = {}
    leaked: list[str] = []
    try:
        with zipfile.ZipFile(image) as archive:
            roots = [name for name in archive.namelist()
                     if name.endswith("/rootfs.tar.bz2")]
            if len(roots) != 1:
                raise RuntimeError(f"{image.name}: genau ein rootfs.tar.bz2 erwartet")
            with archive.open(roots[0]) as rootfs:
                with tarfile.open(fileobj=rootfs, mode="r|bz2") as tar:
                    for member in tar:
                        if not member.isfile():
                            continue
                        name = member.name.lstrip("./")
                        stream = tar.extractfile(member)
                        if stream is None:
                            continue
                        if name in IMAGE_UPDATE_FILES:
                            if member.size > 65536:
                                raise RuntimeError(f"{image.name}: {name} ungueltig")
                            data = stream.read()
                            found[name] = data.decode("utf-8")
                            if secret and secret in data:
                                leaked.append(name)
                        elif secret and contains_bytes(stream, secret):
                            leaked.append(name)
    except (OSError, UnicodeError, tarfile.TarError, zipfile.BadZipFile) as exc:
        raise RuntimeError(f"{image.name}: Pruefung der Update-Adresse im Image "
                           f"fehlgeschlagen: {exc}") from exc

    if leaked:
        raise RuntimeError(
            f"{image.name}: {len(leaked)} Datei(en) enthalten den Schluessel des "
            f"lokalen Image-Servers, z. B. {leaked[0]}")
    for name in IMAGE_UPDATE_FILES:
        if name not in found:
            raise RuntimeError(f"{image.name}: {name} fehlt")
        _check_update_values(f"{image.name}: {name}", found[name], update_url,
                             manifest_name)


def _check_update_values(where: str, content: str, update_url: str,
                         manifest_name: str) -> None:
    """content names update_url and manifest_name and no real key."""
    values = _key_values(content)
    url = values.get("image_update_url", "")
    if url != update_url:
        raise RuntimeError(f"{where} nennt die Update-Adresse "
                           f"{url or '(keine)'} statt {update_url}")
    manifest = values.get("image_manifest_file", "")
    if manifest != manifest_name:
        raise RuntimeError(f"{where} nennt das Manifest "
                           f"{manifest or '(keines)'} statt {manifest_name}")
    if not _placeholder_key(values.get("image_service_key", "")):
        raise RuntimeError(f"{where} traegt einen Service-Key")


def verify_feed_update(feed: Path, update_url: str, manifest_name: str) -> None:
    """The update file of every tuxbox-feed-config in the feed is right.

    A package that carries etc/tuxbox/image-update.conf must name
    update_url and manifest_name and no real key, like the image. Only a
    revision older than UPDATE_FILE_SINCE may lack the file; at that path
    anything but a regular file is refused.
    """
    for ipk in sorted(Path(feed).glob("*/tuxbox-feed-config_*.ipk")):
        _check_feed_config(ipk, update_url, manifest_name)


def _check_feed_config(ipk: Path, update_url: str, manifest_name: str) -> None:
    """The update file of one tuxbox-feed-config, as verify_feed_update."""
    member = IMAGE_UPDATE_FILES[0]
    data = ipk_read(ipk, member)
    if data is None:
        if ipk_has(ipk, member):
            raise RuntimeError(f"{ipk.name}: {member} ist keine Datei")
        control, _ = ipk_manifest(ipk, with_members=False)
        version = control.get("Version", "")
        if not version or compare_versions(version, UPDATE_FILE_SINCE) >= 0:
            raise RuntimeError(f"{ipk.name}: {member} fehlt")
        return
    try:
        content = data.decode("utf-8")
    except UnicodeError:
        raise RuntimeError(f"{ipk.name}: {member} ungueltig") from None
    _check_update_values(f"{ipk.name}: {member}", content, update_url,
                         manifest_name)


def verify_feed_secret(feed: Path, secret: bytes | None) -> None:
    """No package of KEYED_PACKAGES in the staged feed may hold secret.

    Only those packages are read: the key reaches packages through
    TUXBOX_SERVICE_KEY, and only their recipes use it.
    """
    if not secret:
        return
    for ipk in sorted(Path(feed).glob("*/*.ipk")):
        if not ipk.name.startswith(KEYED_PACKAGES):
            continue
        files = ipk_contains(ipk, secret)
        if files:
            raise RuntimeError(f"{ipk.name}: enthaelt den Schluessel des lokalen "
                               f"Image-Servers ({files[0]})")


def drop_unsafe_leftovers(feed: Path, kept: list[str], secret: bytes | None,
                          update_url: str, manifest_name: str) -> list[str]:
    """Remove the superseded packages in kept that fail the feed checks.

    kept names the "<arch>/<file>" packages FeedStore.stage linked in for
    boxes that still read an older index. No index names them, so a new
    generation does not serve one that verify_feed_secret or
    verify_feed_update would refuse: a package of KEYED_PACKAGES that
    holds secret, or a tuxbox-feed-config whose update file is wrong. A
    box that reads an older index misses only that file. Returns the
    removed names.
    """
    dropped = []
    for name in kept:
        path = Path(feed) / name
        unsafe = bool(secret) and path.name.startswith(KEYED_PACKAGES) \
            and bool(ipk_contains(path, secret))
        if not unsafe and path.name.startswith("tuxbox-feed-config_"):
            try:
                _check_feed_config(path, update_url, manifest_name)
            except RuntimeError:
                unsafe = True
        if unsafe:
            path.unlink()
            dropped.append(name)
    return dropped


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
