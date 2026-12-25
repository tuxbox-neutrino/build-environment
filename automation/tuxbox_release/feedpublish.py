"""Publish one machine's feed as a generation and switch its line to it.

A generation is a complete feed tree under ``<line>/.gen/<machine>/<id>/``.
It is uploaded and checked over HTTP while boxes still read the previous
one; only then the pointer ``<line>/<machine>``, a symbolic link on the
server, is replaced. The upload key is restricted to rsync, so every change
on the server is an rsync transfer; there is no remote shell.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import subprocess
import tempfile
import time
import zlib
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import quote, urlsplit

from .config import Config
from .feed import feed_dest_path, generation_url, image_feed_url
from .feedindex import Package, parse_index
from .retry import CallFailed, RunAborted, retried

#: rsync gives up after this long without any data moving.
IO_TIMEOUT = 120
#: And a whole transfer of one machine after this long.
UPLOAD_TIMEOUT = 3600
#: Seconds to wait for the feed server on one HTTP request.
VERIFY_TIMEOUT = 15
#: Seconds one online check of one machine may take in all, however
#: slowly the server keeps answering.
VERIFY_DEADLINE = 1800
#: Bytes a downloaded index, table or line.json may have as received, and
#: an index once unpacked.
MAX_RESPONSE = 64 << 20
MAX_INDEX = 256 << 20
_READ_CHUNK = 1 << 16
#: A generation id names one directory below .gen/<machine>/.
_GENERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: What line.json names as the generation: a build id.
_BUILD_ID = re.compile(r"\d{8}T\d{6}Z")
_SHA256 = re.compile(r"[0-9a-f]{64}")
#: A Content-Length value: one plain decimal number.
_LENGTH = re.compile(r"[0-9]+")
#: Answers that never carry a body, whatever length they name.
_BODYLESS = (204, 304)
#: Answers that ask for another attempt later, like every one from 500 on.
_NOT_NOW = (408, 425, 429)
#: The connection broke between two requests; reopening it is safe.
_DROPPED = (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)


def _repair(machine: str) -> str:
    """How the operator repairs a line that serves something broken."""
    return (f"Reparatur: tuxbox-release feed-rollback --machine {machine} "
            f"--generation <Generation>")


def _rsync(cmd: list[str], failure: str) -> None:
    """Run rsync, again while it fails; else CallFailed starting with failure.

    A repetition goes on from what has arrived, and nobody sees it: no
    box reads a generation before the pointer names it, and the pointer
    is replaced with the same link. The output is decoded with
    replacement characters: a file or host name in another encoding must
    not turn the failure into another exception.
    """
    def call(again: bool) -> None:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace",
                                    timeout=UPLOAD_TIMEOUT, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise CallFailed(f"{failure}: {exc}") from exc
        if result.returncode != 0:
            raise CallFailed(f"{failure} ({result.returncode}): "
                             f"{result.stderr.strip()[-300:]}")
    retried(call)


def _link_dest(cfg: Config, machine: str, previous: str) -> str:
    """Where generation previous lies, anchored at the destination's root.

    rrsync refuses ".." in --link-dest and maps one leading slash to the
    directory it restricts the key to; a plain login takes the absolute
    path as it is.
    """
    path = (f"/{feed_dest_path(cfg.feed_dest)}/{cfg.feed_line}/.gen/"
            f"{machine}/{previous}/")
    return re.sub(r"/{2,}", "/", path)


def upload_generation(cfg: Config, machine: str, build_id: str, source: Path,
                      previous: str) -> None:
    """Upload source as generation build_id in a single rsync.

    With a previous generation, files equal to its copy become hard links
    on the server instead of new uploads. --fsync makes the receiver sync
    every file before the pointer can name the generation. --delete makes
    the generation hold exactly source: package files that a stopped
    upload of the same id left behind (require_new_generation lets them
    pass) do not stay beside it.
    """
    for name in (build_id, previous) if previous else (build_id,):
        if not _GENERATION.fullmatch(name):
            raise RuntimeError(
                f"Feed-Upload {machine}: ungueltige Generation {name!r}")
    cmd = ["rsync", "-a", "--checksum", "--delete", "--chmod=D755,F644",
           "--mkpath", "--fsync", f"--timeout={IO_TIMEOUT}"]
    if previous:
        cmd.append(f"--link-dest={_link_dest(cfg, machine, previous)}")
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
            _rsync(["rsync", "-l", "--fsync", f"--timeout={IO_TIMEOUT}",
                    str(link), f"{cfg.feed_dest}{cfg.feed_line}/"], failure)
    except OSError as exc:
        raise RuntimeError(f"{failure}: {exc}") from exc


class _Server:
    """One persistent HTTP(S) connection to the feed server for one check.

    Requests are never redirected; the caller sees every status itself.
    Each socket operation waits at most VERIFY_TIMEOUT seconds, and none
    begins or goes on once the check of machine is VERIFY_DEADLINE seconds
    old; a body is read in pieces and refused beyond MAX_RESPONSE bytes.
    """

    def __init__(self, base_url: str, machine: str):
        url = urlsplit(base_url)
        if url.scheme not in ("http", "https") or not url.hostname:
            raise RuntimeError(f"Feed-URL nicht nutzbar: {base_url}")
        self._scheme = url.scheme
        self._host = url.hostname
        self._port = url.port
        self._machine = machine
        self._deadline = time.monotonic() + VERIFY_DEADLINE
        self._connection: http.client.HTTPConnection | None = None

    def _abandoned(self) -> _Abandoned:
        return _Abandoned(f"Feed {self._machine}: Online-Pruefung nach "
                          f"{VERIFY_DEADLINE} s abgebrochen")

    def _timeout(self) -> float:
        """What one socket operation may wait; raises past the deadline."""
        left = self._deadline - time.monotonic()
        if left <= 0:
            raise self._abandoned()
        return min(VERIFY_TIMEOUT, left)

    def _connect(self) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=self._timeout(),
                context=ssl.create_default_context())
        return http.client.HTTPConnection(self._host, self._port,
                                          timeout=self._timeout())

    def request(self, method: str, path: str
                ) -> tuple[int, http.client.HTTPMessage, bytes]:
        """Status, headers and body; reopens a dropped connection once."""
        try:
            return self._exchange(method, path)
        except _DROPPED:
            return self._exchange(method, path)

    def _settle(self) -> None:
        """Give the next socket operation what is left of the deadline."""
        timeout = self._timeout()
        if self._connection is not None and self._connection.sock is not None:
            self._connection.sock.settimeout(timeout)

    def _exchange(self, method: str, path: str
                  ) -> tuple[int, http.client.HTTPMessage, bytes]:
        self._settle()
        if self._connection is None:
            self._connection = self._connect()
        try:
            self._connection.request(method, path,
                                     headers={"Cache-Control": "no-cache"})
            self._settle()
            response = self._connection.getresponse()
            body = self._body(response)
            _check_length(method, response, body)
            return response.status, response.headers, body
        except TimeoutError:
            self.close()
            if time.monotonic() >= self._deadline:
                raise self._abandoned() from None
            raise
        except BaseException:
            # A half-read response leaves the connection unusable.
            self.close()
            raise

    def _body(self, response: http.client.HTTPResponse) -> bytes:
        """The body in pieces, so the deadline and the limit hold for it."""
        pieces, size = [], 0
        while True:
            self._settle()
            piece = response.read1(_READ_CHUNK)
            if not piece:
                # read() finishes the response, a HEAD answer included, so
                # the connection takes the next request.
                piece = response.read()
                if not piece:
                    return b"".join(pieces)
            size += len(piece)
            if size > MAX_RESPONSE:
                raise _TooLarge()
            pieces.append(piece)

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None


def _check_length(method: str, response: http.client.HTTPResponse,
                  body: bytes) -> None:
    """Refuse an unclear Content-Length, or a body it does not describe.

    The header must be there once with one plain decimal number. It is
    compared with the body only where it frames it: not for HEAD, a
    chunked answer or a status without a body. A body that ends before
    its declared length is not the file; a downloader that checks the
    length refuses it as well.
    """
    lengths = response.headers.get_all("Content-Length") or []
    if not lengths:
        return
    if len(lengths) != 1 or not _LENGTH.fullmatch(lengths[0].strip()):
        raise _Unclear()
    if (method == "HEAD" or response.chunked or response.status < 200 or
            response.status in _BODYLESS):
        return
    if int(lengths[0]) != len(body):
        raise _Incomplete()


class _Abandoned(RuntimeError):
    """A check that ran out of time."""


class _TooLarge(Exception):
    """A response beyond what is read of it."""


class _Incomplete(Exception):
    """A response that ended before the length it declared."""


class _Unclear(Exception):
    """A response whose Content-Length is not one plain decimal number."""


class RecordUnreadable(RuntimeError):
    """line.json or highwater.json of the line that cannot be read."""


class GenerationExists(RuntimeError):
    """The server already has the generation that was to be uploaded."""


def _gunzip(data: bytes, where: str) -> bytes:
    """data unpacked like gzip does, member after member, up to MAX_INDEX.

    Raises RuntimeError beyond MAX_INDEX bytes and zlib.error for data
    that is not gzip, a truncated member included.
    """
    unpacked = bytearray()
    while data:
        member = zlib.decompressobj(16 + zlib.MAX_WBITS)
        unpacked += member.decompress(data, MAX_INDEX + 1 - len(unpacked))
        if len(unpacked) > MAX_INDEX or member.unconsumed_tail:
            raise RuntimeError(f"Feed {where}: Antwort zu gross")
        if not member.eof:
            raise zlib.error("gzip-Daten enden mittendrin")
        data = member.unused_data
    return bytes(unpacked)


def _path(base_url: str, *parts: str) -> str:
    return "/".join([urlsplit(base_url).path.rstrip("/"),
                     *(quote(part) for part in parts)])


def _fetch(server: _Server, method: str, path: str, where: str,
           missing_ok: bool = False, once: bool = False
           ) -> tuple[http.client.HTTPMessage, bytes] | None:
    """A 200 response, or None for 404 when missing_ok; raises otherwise.

    A request that got no answer, a part of one, or one that the server
    cannot answer just now is made again (retried), unless once is set.
    The pauses count towards the deadline of the whole check; one that has
    begun is waited out.
    """
    def ask(again: bool) -> tuple[http.client.HTTPMessage, bytes] | None:
        try:
            status, headers, body = server.request(method, path)
        except _TooLarge:
            raise RuntimeError(f"Feed {where}: Antwort zu gross") from None
        except _Incomplete:
            raise CallFailed(
                f"Feed {where}: Antwort unvollstaendig") from None
        except _Unclear:
            raise RuntimeError(
                f"Feed {where}: Antwort mit unklarer Laenge") from None
        except (OSError, http.client.HTTPException) as exc:
            raise CallFailed(
                f"Feed {where}: HTTP-Pruefung fehlgeschlagen: {exc}") from exc
        if status == 200:
            return headers, body
        if status == 404 and missing_ok:
            return None
        if 300 <= status < 400:
            raise RuntimeError(f"Feed {where}: HTTP-Weiterleitung ({status})")
        if status == 404:
            raise RuntimeError(f"Feed {where}: fehlt auf dem Server (404)")
        failure = (CallFailed if status >= 500 or status in _NOT_NOW
                   else RuntimeError)
        raise failure(f"Feed {where}: HTTP-Status {status}")
    return ask(False) if once else retried(ask)


def _same_content(server: _Server, path: str, local: Path, where: str) -> None:
    _, remote = _fetch(server, "GET", path, where)
    if hashlib.sha256(remote).digest() != hashlib.sha256(
            local.read_bytes()).digest():
        raise RuntimeError(f"Feed {where}: Inhalt weicht ab")


def _same_size(server: _Server, path: str, size: int, where: str) -> None:
    """HEAD path; the answer must announce exactly size bytes."""
    headers, _ = _fetch(server, "HEAD", path, where)
    length = headers.get("Content-Length")
    if length is None or not length.isdigit() or int(length) != size:
        raise RuntimeError(f"Feed {where}: Groesse weicht ab")


def _checked_line(body: bytes, where: str) -> dict[str, str]:
    """line.json as written by the release: exactly its three string fields.

    generation is a build id, kernel_baseline a SHA-256 or "", rollback
    the generation a rollback returned to or "".
    """
    try:
        line = json.loads(body.decode("utf-8"))
    except ValueError as exc:  # includes UnicodeDecodeError
        raise RecordUnreadable(f"Feed {where}: unlesbar: {exc}") from exc
    if (not isinstance(line, dict) or
            set(line) != {"generation", "kernel_baseline", "rollback"} or
            not all(isinstance(value, str) for value in line.values()) or
            not _BUILD_ID.fullmatch(line["generation"]) or
            not (line["kernel_baseline"] == "" or
                 _SHA256.fullmatch(line["kernel_baseline"])) or
            not (line["rollback"] == "" or
                 _BUILD_ID.fullmatch(line["rollback"]))):
        raise RecordUnreadable(f"Feed {where}: keine gueltige Linienangabe")
    return line


def _checked_table(body: bytes, where: str) -> dict[str, dict]:
    """highwater.json as written by the release: a table of entries."""
    try:
        table = json.loads(body.decode("utf-8"))
    except ValueError as exc:  # includes UnicodeDecodeError
        raise RecordUnreadable(f"Feed {where}: unlesbar: {exc}") from exc
    if not isinstance(table, dict) or not all(
            isinstance(entry, dict) for entry in table.values()):
        raise RecordUnreadable(f"Feed {where}: keine Tabelle")
    return table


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
    that serves indexes but not packages. highwater.json and line.json,
    when present, must match as well.
    """
    base = generation_url(cfg, machine, build_id)
    server = _Server(base, machine)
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
                _same_size(server, _path(base, arch, package.name),
                           package.stat().st_size,
                           f"{machine}/{arch}/{package.name}")
        for name in ("highwater.json", "line.json"):
            local = source / name
            if local.is_file():
                _same_content(server, _path(base, name), local,
                              f"{machine}/{name}")
    finally:
        server.close()


def verify_pointer_online(cfg: Config, machine: str, build_id: str,
                          source: Path) -> None:
    """Prove the line's pointer now serves generation build_id.

    The indexes and highwater.json must be those of source and line.json
    must name build_id: another generation can carry the very same
    indexes.
    """
    base = image_feed_url(cfg, machine)
    server = _Server(base, machine)
    try:
        for arch_dir in _architectures(machine, source):
            index = arch_dir / "Packages.gz"
            _same_content(server, _path(base, arch_dir.name, index.name),
                          index, f"{machine}/{arch_dir.name}/{index.name}")
        table = source / "highwater.json"
        if table.is_file():
            _same_content(server, _path(base, table.name), table,
                          f"{machine}/{table.name}")
        where = f"{machine}/line.json"
        _, body = _fetch(server, "GET", _path(base, "line.json"), where)
        serving = _checked_line(body, where)["generation"]
        if serving != build_id:
            raise RuntimeError(f"Feed {machine}: der Zeiger bedient "
                               f"{serving} statt {build_id}")
    finally:
        server.close()


def verify_line_online(cfg: Config, machine: str,
                       feed: dict[str, dict[str, Package]]) -> None:
    """Prove every ipk the served indexes name is there behind the pointer.

    HEAD through the pointer URL with the size the index names, as a box
    would download it. A failure names the rollback that repairs the line,
    unless it says nothing about the line: the server just does not
    answer, or the run was stopped.
    """
    base = image_feed_url(cfg, machine)
    server = _Server(base, machine)
    try:
        for arch, packages in sorted(feed.items()):
            for package in sorted(packages.values(),
                                  key=lambda package: package.filename):
                _same_size(server, _path(base, arch, package.filename),
                           package.size,
                           f"{machine}/{arch}/{package.filename}")
    except (CallFailed, _Abandoned, RunAborted):
        raise
    except RuntimeError as exc:
        raise RuntimeError(f"{exc}; {_repair(machine)}") from exc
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
    server = _Server(base, machine)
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
                    _gunzip(found[1], where).decode("utf-8"))
            except (zlib.error, ValueError) as exc:
                raise RuntimeError(
                    f"Feed {where}: Index unlesbar: {exc}") from exc
    finally:
        server.close()
    if not feed:
        return None
    if missing:
        raise RuntimeError(
            f"Feed {machine}: nur teilweise veroeffentlicht, es fehlen "
            f"{', '.join(missing)}; {_repair(machine)}")
    return feed


def published_highwater(cfg: Config, machine: str, once: bool = False
                        ) -> dict[str, dict] | None:
    """The high-water table the line currently serves, None if it has none.

    A table that cannot be read raises RecordUnreadable. once is for a
    caller that can do without the table: it does not wait for a server
    that fails.
    """
    base = image_feed_url(cfg, machine)
    where = f"{machine}/highwater.json"
    server = _Server(base, machine)
    try:
        found = _fetch(server, "GET", _path(base, "highwater.json"), where,
                       missing_ok=True, once=once)
    finally:
        server.close()
    return None if found is None else _checked_table(found[1], where)


def require_new_generation(cfg: Config, machine: str, build_id: str,
                           architectures: Iterable[str]) -> None:
    """Refuse a generation id the server already has.

    A generation is written once: uploading into an existing one could
    change, file by file, what the pointer may already serve. Its
    line.json, its highwater.json and the Packages.gz of every one of
    architectures must all be missing (404). Package files alone are what
    an upload leaves that stopped before any index; a box reads nothing
    there.
    """
    if not _GENERATION.fullmatch(build_id):
        raise RuntimeError(f"Generation {build_id!r}: ungueltige Kennung")
    names = [("line.json",), ("highwater.json",),
             *((arch, "Packages.gz") for arch in sorted(set(architectures)))]
    base = generation_url(cfg, machine, build_id)
    server = _Server(base, machine)
    try:
        for parts in names:
            if _fetch(server, "GET", _path(base, *parts),
                      f"{machine}/{build_id}/{'/'.join(parts)}",
                      missing_ok=True) is not None:
                raise GenerationExists(
                    f"Generation {build_id} gibt es auf dem Server schon")
    finally:
        server.close()


def published_line(cfg: Config, machine: str, once: bool = False
                   ) -> dict[str, str] | None:
    """The line.json the line's pointer serves for machine.

    It names the generation the pointer serves, the line's kernel
    baseline and the generation a rollback holds the line at. None when
    the server answers 404; anything but those three string fields
    raises RecordUnreadable. once as for published_highwater.
    """
    base = image_feed_url(cfg, machine)
    where = f"{machine}/line.json"
    server = _Server(base, machine)
    try:
        found = _fetch(server, "GET", _path(base, "line.json"), where,
                       missing_ok=True, once=once)
    finally:
        server.close()
    return None if found is None else _checked_line(found[1], where)
