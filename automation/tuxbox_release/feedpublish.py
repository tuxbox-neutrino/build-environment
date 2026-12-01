"""Publish one machine's feed as a generation and switch its line to it.

A generation is a complete feed tree under ``<line>/.gen/<machine>/<id>/``.
It is uploaded and checked over HTTP while boxes still read the previous
one; only then the pointer ``<line>/<machine>``, a symbolic link on the
server, is replaced. The upload key is restricted to rsync, so every change
on the server is an rsync transfer; there is no remote shell.
"""
from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import tempfile
import zlib
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote, urlsplit

from .config import Config
from .feed import generation_url, image_feed_url
from .feedindex import Package, parse_index

#: rsync gives up after this long without any data moving.
IO_TIMEOUT = 120
#: And a whole transfer of one machine after this long.
UPLOAD_TIMEOUT = 3600
#: Seconds to wait for the feed server on one HTTP request.
VERIFY_TIMEOUT = 15
#: A generation id names one directory below .gen/<machine>/.
_GENERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: The connection broke between two requests; reopening it is safe.
_DROPPED = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


def _rsync(cmd: list[str], failure: str) -> None:
    """Run one rsync; raise RuntimeError starting with failure otherwise."""
    try:
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=UPLOAD_TIMEOUT, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{failure}: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"{failure} ({result.returncode}): "
                           f"{result.stderr.strip()[-300:]}")


def upload_generation(cfg: Config, machine: str, build_id: str, source: Path,
                      previous: str) -> None:
    """Upload source as generation build_id in a single rsync.

    With a previous generation, files equal to its copy become hard links
    on the server instead of new uploads.
    """
    for name in (build_id, previous) if previous else (build_id,):
        if not _GENERATION.fullmatch(name):
            raise RuntimeError(
                f"Feed-Upload {machine}: ungueltige Generation {name!r}")
    cmd = ["rsync", "-a", "--checksum", "--chmod=D755,F644", "--mkpath",
           f"--timeout={IO_TIMEOUT}"]
    if previous:
        cmd.append(f"--link-dest=../{previous}/")
    cmd += [f"{source}/",
            f"{cfg.feed_dest}{cfg.feed_line}/.gen/{machine}/{build_id}/"]
    _rsync(cmd, f"Feed-Upload {machine} fehlgeschlagen")


def switch_pointer(cfg: Config, machine: str, build_id: str) -> None:
    """Point <line>/<machine> on the server at generation build_id."""
    failure = f"Feed {machine}: Umschalten fehlgeschlagen"
    if not _GENERATION.fullmatch(build_id):
        raise RuntimeError(f"{failure}: ungueltige Generation {build_id!r}")
    try:
        with tempfile.TemporaryDirectory(prefix="feed-pointer-") as tmp:
            link = Path(tmp) / machine
            os.symlink(f".gen/{machine}/{build_id}", link)
            _rsync(["rsync", "-l", f"--timeout={IO_TIMEOUT}", str(link),
                    f"{cfg.feed_dest}{cfg.feed_line}/"], failure)
    except OSError as exc:
        raise RuntimeError(f"{failure}: {exc}") from exc


class _Server:
    """One persistent HTTP(S) connection to the feed server.

    Requests are never redirected; the caller sees every status itself.
    """

    def __init__(self, base_url: str):
        url = urlsplit(base_url)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise RuntimeError(f"Feed-URL nicht nutzbar: {base_url}")
        self._scheme = url.scheme
        self._host = url.hostname
        self._port = url.port
        self._connection: http.client.HTTPConnection | None = None

    def _connect(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=VERIFY_TIMEOUT,
                context=ssl.create_default_context())
        return http.client.HTTPConnection(self._host, self._port,
                                          timeout=VERIFY_TIMEOUT)

    def request(self, method: str, path: str
                ) -> tuple[int, http.client.HTTPMessage, bytes]:
        """Status, headers and body; reopens a dropped connection once."""
        try:
            return self._exchange(method, path)
        except _DROPPED:
            return self._exchange(method, path)

    def _exchange(self, method: str, path: str
                  ) -> tuple[int, http.client.HTTPMessage, bytes]:
        if self._connection is None:
            self._connection = self._connect()
        try:
            self._connection.request(method, path,
                                     headers={"Cache-Control": "no-cache"})
            response = self._connection.getresponse()
            return response.status, response.headers, response.read()
        except BaseException:
            # A half-read response leaves the connection unusable.
            self.close()
            raise

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None


def _path(base_url: str, *parts: str) -> str:
    return "/".join([urlsplit(base_url).path.rstrip("/"),
                     *(quote(part) for part in parts)])


def _fetch(server: _Server, method: str, path: str, where: str,
           missing_ok: bool = False) -> tuple[http.client.HTTPMessage, bytes] | None:
    """A 200 response, or None for 404 when missing_ok; raises otherwise."""
    try:
        status, headers, body = server.request(method, path)
    except (OSError, http.client.HTTPException) as exc:
        raise RuntimeError(
            f"Feed {where}: HTTP-Pruefung fehlgeschlagen: {exc}") from exc
    if status == 200:
        return headers, body
    if status == 404 and missing_ok:
        return None
    if 300 <= status < 400:
        raise RuntimeError(f"Feed {where}: HTTP-Weiterleitung ({status})")
    if status == 404:
        raise RuntimeError(f"Feed {where}: fehlt auf dem Server (404)")
    raise RuntimeError(f"Feed {where}: HTTP-Status {status}")


def _same_content(server: _Server, path: str, local: Path, where: str) -> None:
    _, remote = _fetch(server, "GET", path, where)
    if hashlib.sha256(remote).digest() != hashlib.sha256(
            local.read_bytes()).digest():
        raise RuntimeError(f"Feed {where}: Inhalt weicht ab")


def _architectures(machine: str, source: Path) -> list[Path]:
    arch_dirs = sorted(p for p in source.iterdir() if p.is_dir())
    if not arch_dirs:
        raise RuntimeError(f"Feed {machine}: keine Architekturverzeichnisse")
    return arch_dirs


def verify_generation_online(cfg: Config, machine: str, build_id: str,
                             source: Path) -> None:
    """Prove the server serves generation build_id exactly as in source.

    Each architecture's Packages.gz must match byte for byte and every ipk
    must answer HEAD with its local size, which also catches a web server
    that serves indexes but not packages. highwater.json, when present,
    must match as well.
    """
    base = generation_url(cfg, machine, build_id)
    server = _Server(base)
    try:
        for arch_dir in _architectures(machine, source):
            arch = arch_dir.name
            index = arch_dir / "Packages.gz"
            packages = sorted(arch_dir.glob("*.ipk"))
            if not index.is_file() or not packages:
                raise RuntimeError(
                    f"Feed {machine}/{arch}: Packages.gz oder IPKs fehlen")
            _same_content(server, _path(base, arch, index.name), index,
                          f"{machine}/{arch}/{index.name}")
            for package in packages:
                where = f"{machine}/{arch}/{package.name}"
                headers, _ = _fetch(server, "HEAD",
                                    _path(base, arch, package.name), where)
                length = headers.get("Content-Length")
                if (length is None or not length.isdigit() or
                        int(length) != package.stat().st_size):
                    raise RuntimeError(f"Feed {where}: Groesse weicht ab")
        highwater = source / "highwater.json"
        if highwater.is_file():
            _same_content(server, _path(base, highwater.name), highwater,
                          f"{machine}/{highwater.name}")
    finally:
        server.close()


def verify_pointer_online(cfg: Config, machine: str, source: Path) -> None:
    """Prove the line's pointer now serves the indexes of source."""
    base = image_feed_url(cfg, machine)
    server = _Server(base)
    try:
        for arch_dir in _architectures(machine, source):
            index = arch_dir / "Packages.gz"
            _same_content(server, _path(base, arch_dir.name, index.name),
                          index, f"{machine}/{arch_dir.name}/{index.name}")
    finally:
        server.close()


def published_feed(cfg: Config, machine: str, architectures: Iterable[str]
                   ) -> dict[str, dict[str, Package]] | None:
    """The indexes the line currently serves for machine, by architecture.

    None when no architecture has an index (nothing published yet). Some
    present and some missing is a broken line and raises.
    """
    archs = sorted(set(architectures))
    if not archs:
        raise RuntimeError(f"Feed {machine}: keine Architekturen angegeben")
    base = image_feed_url(cfg, machine)
    server = _Server(base)
    feed: dict[str, dict[str, Package]] = {}
    missing: list[str] = []
    try:
        for arch in archs:
            where = f"{machine}/{arch}/Packages.gz"
            found = _fetch(server, "GET", _path(base, arch, "Packages.gz"),
                           where, missing_ok=True)
            if found is None:
                missing.append(where)
                continue
            try:
                feed[arch] = parse_index(
                    gzip.decompress(found[1]).decode("utf-8"))
            except (OSError, EOFError, zlib.error, ValueError) as exc:
                raise RuntimeError(
                    f"Feed {where}: Index unlesbar: {exc}") from exc
    finally:
        server.close()
    if not feed:
        return None
    if missing:
        raise RuntimeError(
            f"Feed {machine}: nur teilweise veroeffentlicht, es fehlen "
            f"{', '.join(missing)}")
    return feed


def published_highwater(cfg: Config, machine: str) -> dict[str, dict] | None:
    """The high-water table the line currently serves, None if it has none."""
    base = image_feed_url(cfg, machine)
    where = f"{machine}/highwater.json"
    server = _Server(base)
    try:
        found = _fetch(server, "GET", _path(base, "highwater.json"), where,
                       missing_ok=True)
    finally:
        server.close()
    if found is None:
        return None
    try:
        table = json.loads(found[1].decode("utf-8"))
    except ValueError as exc:  # includes UnicodeDecodeError
        raise RuntimeError(f"Feed {where}: unlesbar: {exc}") from exc
    if not isinstance(table, dict) or not all(
            isinstance(entry, dict) for entry in table.values()):
        raise RuntimeError(f"Feed {where}: keine Tabelle")
    return table
