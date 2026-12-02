"""Local state of one machine's feed line between release runs.

The build host keeps, per machine: the high-water table, the kernel
baseline, the generation a rollback returned to (which holds the next
release until it is approved), the tree of the last recorded
generation (``released/``), the day each superseded ipk stopped being named
by an index (``released.json``), copies of the indexes of earlier
generations (``generations/``) for a rollback and the approval whose
generation may be online before the guard's state shows it
(``pending.json``). No network and no subprocess work.

``released.d/current`` points at one complete state directory; it is
what every read goes through. A record builds the next state directory
beside the current one, flushes it to disk and then switches ``current``
with a single rename, so a record that fails half-way leaves the previous
state untouched. Only after the switch does it add the index copy under
``generations/`` and, once, the fixed symlinks ``released`` and
``released.json`` into ``released.d/current``. A store that never got to
a switch therefore has neither, which tells the leftovers of a first
record that died before its switch from a store that lost its
``current``: the first count as nothing released and the next record
removes them; links, index copies or state directories that do not fit
together otherwise mark a damaged store, which is refused rather than
read as one that never released anything.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .feedguard import merge_highwater
from .feedindex import Package, read_feed

_INDEXES = ("Packages", "Packages.gz")
#: Generation ids are build ids: a plain directory name, no dot first.
_GENERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20
#: What a record that stops before its switch leaves: its state directory
#: (tempfile names it "<generation>.<8 characters>"), the temporary link of
#: the switch and the temporary index copy.
_STATE_DIR = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\.[a-z0-9_]{8}")
_SWITCH_LINK = re.compile(r"\.current\.\d+")
_INDEX_COPY = re.compile(r"\.[A-Za-z0-9][A-Za-z0-9._-]*\.[a-z0-9_]{8}")

Feed = dict[str, dict[str, Package]]


def _check_generation(generation: str) -> None:
    if not _GENERATION.fullmatch(generation):
        raise RuntimeError(f"Generation {generation!r}: ungueltige Kennung")


def _sync_dir(path: Path) -> None:
    """Make the entries of the directory path durable."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    """Write through a synced temporary file, rename, sync the directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    _sync_dir(path.parent)


def _write_json(path: Path, data: dict) -> None:
    _atomic_write(path, (json.dumps(data, indent=2, sort_keys=True) + "\n")
                  .encode("utf-8"))


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _read_json(path: Path) -> dict | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise RuntimeError(f"Feed-Zustand {path} ist unlesbar")
    return data


def _link_or_copy(src: Path, dst: Path) -> None:
    """Hard link src to dst; copy where the file system refuses links."""
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError:
        shutil.copy2(src, dst)


def _arch_dirs(tree: Path) -> list[Path]:
    return sorted(path for path in tree.iterdir() if path.is_dir())


def _feed_files(arch_dir: Path) -> list[Path]:
    """The ipk files and indexes of one architecture; nothing else."""
    return sorted(path for path in arch_dir.iterdir()
                  if path.is_file() and (path.name.endswith(".ipk") or
                                         path.name in _INDEXES))


def _named(feed: Feed, arch: str) -> set[str]:
    return {package.filename for package in feed.get(arch, {}).values()}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_indexes(src: Path, dst: Path) -> None:
    """Copy the index files of every architecture of src into dst."""
    for arch_dir in _arch_dirs(src):
        (dst / arch_dir.name).mkdir()
        for name in _INDEXES:
            if (arch_dir / name).is_file():
                shutil.copy2(arch_dir / name, dst / arch_dir.name / name)


def _contents(tree: Path) -> dict[str, bytes]:
    """Every regular file below tree by relative path, with its content."""
    return {str(path.relative_to(tree)): path.read_bytes()
            for path in tree.rglob("*") if path.is_file()}


def _damaged(path: Path) -> RuntimeError:
    return RuntimeError(f"Feed-Zustand {path} ist beschaedigt")


@dataclass
class Pending:
    """An open approval: the run whose generation it publishes and the
    exact table and line record (generation, kernel_baseline, rollback)
    it publishes as highwater.json and line.json. It stays recorded until
    the guard's state shows the approval or the approval is obsolete."""
    run: str
    table: dict[str, dict]
    line: dict[str, str]


def _is_table(table) -> bool:
    """True when every entry of table is one the guard accepts."""
    if not isinstance(table, dict):
        return False
    try:
        merge_highwater(table, {})
    except RuntimeError:
        return False
    return True


def _is_pending(data: dict) -> bool:
    """True when data holds exactly the fields of a Pending record and its
    table passes the guard's check of table entries."""
    run, table, line = data.get("run"), data.get("table"), data.get("line")
    return (set(data) == {"run", "table", "line"} and
            isinstance(run, str) and bool(_GENERATION.fullmatch(run)) and
            _is_table(table) and
            isinstance(line, dict) and
            set(line) == {"generation", "kernel_baseline", "rollback"} and
            all(isinstance(value, str) for value in line.values()) and
            line["generation"] == run and
            (line["kernel_baseline"] == "" or
             bool(_SHA256.fullmatch(line["kernel_baseline"]))) and
            (line["rollback"] == "" or
             bool(_GENERATION.fullmatch(line["rollback"]))))


def _swap_symlink(link: Path, target: str) -> None:
    """Point link at target in one rename."""
    tmp = link.with_name(f".{link.name}.{os.getpid()}")
    tmp.unlink(missing_ok=True)
    os.symlink(target, tmp)
    os.replace(tmp, link)


class FeedStore:
    """The build host's memory of one machine's feed line."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self._states = self.root / "released.d"
        self._current = self._states / "current"
        #: The released tree and its record, read through current.
        self.released_dir = self._current / "released"
        self._released_json = self._current / "released.json"
        #: Fixed links for whoever looks into the store.
        self._links = ((self.root / "released", "released.d/current/released"),
                       (self.root / "released.json",
                        "released.d/current/released.json"))
        self._generations = self.root / "generations"

    # -- small values ---------------------------------------------------

    def load_highwater(self) -> dict[str, dict]:
        return _read_json(self.root / "highwater.json") or {}

    def save_highwater(self, table: dict[str, dict]) -> None:
        _write_json(self.root / "highwater.json", table)

    def kernel_baseline(self) -> str:
        """The kernel image digest of the line; "" before there is one."""
        text = _read_text(self.root / "kernel.sha256")
        if text is None:
            return ""
        digest = text.strip()
        if not _SHA256.fullmatch(digest):
            raise RuntimeError("Feed-Zustand: Kernel-Baseline unlesbar")
        return digest

    def set_kernel_baseline(self, digest: str) -> None:
        _atomic_write(self.root / "kernel.sha256", f"{digest}\n".encode())

    def rollback(self) -> str:
        """The generation the line was rolled back to; "" when none."""
        return (_read_text(self.root / "rollback") or "").strip()

    def set_rollback(self, generation: str) -> None:
        _atomic_write(self.root / "rollback", f"{generation}\n".encode())

    def clear_rollback(self) -> None:
        (self.root / "rollback").unlink(missing_ok=True)

    # -- the open approval ----------------------------------------------

    def pending(self) -> Pending | None:
        """The open approval; None when there is none.

        A file that is not such a record, one with a table entry the
        guard refuses included, makes the store damaged.
        """
        path = self.root / "pending.json"
        try:
            data = _read_json(path)
        except ValueError:  # bytes that are not UTF-8
            data = {}
        if data is None:
            return None
        if not _is_pending(data):
            raise RuntimeError(f"Feed-Zustand {path} ist unlesbar")
        return Pending(data["run"], data["table"], data["line"])

    def set_pending(self, run: str, table: dict[str, dict],
                    line: dict[str, str]) -> None:
        """Record the approval of run: the table and line record it
        publishes as highwater.json and line.json."""
        _check_generation(run)
        _write_json(self.root / "pending.json",
                    {"run": run, "table": table, "line": line})

    def clear_pending(self) -> None:
        path = self.root / "pending.json"
        try:
            path.unlink()
        except FileNotFoundError:
            return
        _sync_dir(self.root)

    # -- released state -------------------------------------------------

    def _check_intact(self) -> None:
        """Refuse a store whose parts do not fit together.

        With current: it, the record and the tree it selects must exist,
        and a fixed link must not point nowhere (a missing one is made by
        the next record). Without current: no fixed link, and nothing but
        what a first record that never reached its switch leaves. Reading
        anything else would make it look as if nothing had been released.
        """
        for link, _ in self._links:
            if os.path.lexists(link) and not link.is_symlink():
                raise _damaged(link)
        if os.path.lexists(self._current):
            for path in (self._current, self._released_json,
                         self.released_dir):
                if not path.exists():
                    raise _damaged(path)
            for link, _ in self._links:
                if link.is_symlink() and not link.exists():
                    raise _damaged(link)
            return
        for link, _ in self._links:
            if os.path.lexists(link):
                raise _damaged(link)
        if self._unfinished() is None:
            raise _damaged(self._states)

    def _unfinished(self) -> list[Path] | None:
        """What first records that never reached their switch left behind.

        Only for a store that never switched: no current, no fixed link
        and no index copy, since all three appear only after a switch.
        released.d may then hold nothing but state directories and the
        temporary link of a switch, and generations/ nothing but temporary
        index copies. None for anything else.
        """
        if (os.path.lexists(self._current) or self.generations() or
                any(os.path.lexists(link) for link, _ in self._links)):
            return None
        leftovers = []
        for directory, dir_name, link_name in (
                (self._states, _STATE_DIR, _SWITCH_LINK),
                (self._generations, _INDEX_COPY, None)):
            if not directory.is_dir():
                continue
            for path in directory.iterdir():
                if path.is_symlink():
                    fits = bool(link_name and link_name.fullmatch(path.name))
                else:
                    fits = path.is_dir() and bool(dir_name.fullmatch(path.name))
                if not fits:
                    return None
                leftovers.append(path)
        return leftovers

    def _drop_unfinished(self) -> None:
        """Remove what first records that never switched left behind."""
        for path in self._unfinished() or ():
            if path.is_symlink():
                path.unlink()
            else:
                shutil.rmtree(path)

    def _selects(self, state: Path) -> bool:
        """True when current names the state directory state."""
        try:
            return os.readlink(self._current) == state.name
        except OSError:
            return False

    def _released(self) -> tuple[str, dict[str, str]]:
        self._check_intact()
        data = _read_json(self._released_json)
        if data is None:
            return "", {}
        generation, retired = data.get("generation"), data.get("retired")
        if not isinstance(generation, str) or not isinstance(retired, dict):
            raise RuntimeError(
                f"Feed-Zustand {self._released_json} ist unlesbar")
        return generation, retired

    def released_generation(self) -> str:
        return self._released()[0]

    def stage(self, staged: Path, feed: Feed, today: date,
              keep_days: int) -> list[str]:
        """Link superseded ipk files of the released tree into staged.

        A file is kept while fewer than keep_days days have passed since
        the first day no index named it, so a box that read an earlier
        index still finds it. Returns the kept "<arch>/<file>" names.
        """
        _, retired = self._released()
        kept = []
        if not self.released_dir.is_dir():
            return kept
        for arch_dir in _arch_dirs(self.released_dir):
            arch = arch_dir.name
            if arch not in feed:
                continue
            named = _named(feed, arch)
            for path in _feed_files(arch_dir):
                target = staged / arch / path.name
                if (not path.name.endswith(".ipk") or path.name in named or
                        os.path.lexists(target)):
                    continue
                key = f"{arch}/{path.name}"
                since = retired.get(key, today.isoformat())
                try:
                    age = (today - date.fromisoformat(since)).days
                except (TypeError, ValueError):
                    raise RuntimeError(
                        f"Feed-Zustand: Datum {since!r} fuer {key} "
                        "ist unlesbar") from None
                if age < keep_days:
                    _link_or_copy(path, target)
                    kept.append(key)
        return sorted(kept)

    def record(self, build_id: str, staged: Path, feed: Feed,
               today: date) -> None:
        """Make the staged tree the released state of generation build_id.

        Called once the staged tree was published. Copies the ipk files
        and indexes (hard links), stores the retire date of every ipk no
        index names (kept from the previous state when it had one) and
        keeps a copy of the indexes under generations/<build_id>. In a
        store that never switched, the leftovers of first records that
        died before their switch are removed first.
        """
        _check_generation(build_id)
        _, retired_before = self._released()
        if not os.path.lexists(self._current):
            self._drop_unfinished()
        self._states.mkdir(parents=True, exist_ok=True)
        state = Path(tempfile.mkdtemp(dir=self._states, prefix=f"{build_id}."))
        copy = None
        try:
            tree = state / "released"
            tree.mkdir()
            retired = {}
            for arch_dir in _arch_dirs(staged):
                arch = arch_dir.name
                named = _named(feed, arch)
                (tree / arch).mkdir()
                for path in _feed_files(arch_dir):
                    _link_or_copy(path, tree / arch / path.name)
                    if path.name.endswith(".ipk") and path.name not in named:
                        key = f"{arch}/{path.name}"
                        retired[key] = retired_before.get(key,
                                                          today.isoformat())
            _write_json(state / "released.json",
                        {"generation": build_id, "retired": retired})
            copy = self._copy_of_indexes(build_id, staged)
            # The new state must be on disk before current selects it.
            os.sync()
            _swap_symlink(self._current, state.name)
            # Only now the copy gets its name: a generation copy is there
            # only for a generation that current selected once.
            if copy is not None:
                os.rename(copy, self._generations / build_id)
                copy = None
            _sync_dir(self._states)
            _sync_dir(self._generations)
        except BaseException:
            # Whether the switch happened is read from the link itself: an
            # exception can arrive right after the rename.
            if not self._selects(state):
                shutil.rmtree(state, ignore_errors=True)
            if copy is not None:
                shutil.rmtree(copy, ignore_errors=True)
            raise
        self._ensure_links()
        for path in self._states.iterdir():
            if path.name in (self._current.name, state.name):
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)
        # Temporary index copies of records that stopped half-way.
        for path in self._generations.iterdir():
            if (_INDEX_COPY.fullmatch(path.name) and path.is_dir() and
                    not path.is_symlink()):
                shutil.rmtree(path, ignore_errors=True)

    def _copy_of_indexes(self, build_id: str, staged: Path) -> Path | None:
        """A temporary copy of the indexes of staged for generations/build_id.

        None when that copy exists with the same indexes (a repeated
        record); one with other indexes is refused, before anything else
        changes.
        """
        self._generations.mkdir(parents=True, exist_ok=True)
        target = self._generations / build_id
        tmp = Path(tempfile.mkdtemp(dir=self._generations,
                                    prefix=f".{build_id}."))
        try:
            _copy_indexes(staged, tmp)
            if not target.exists():
                return tmp
            if _contents(tmp) != _contents(target):
                raise RuntimeError(f"Generation {build_id} ist bereits mit "
                                   "anderen Indexen erfasst")
            shutil.rmtree(tmp)
            return None
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise

    def _ensure_links(self) -> None:
        """Create the fixed released and released.json symlinks."""
        for link, target in self._links:
            if link.is_symlink():
                continue
            if os.path.lexists(link):
                raise RuntimeError(f"Feed-Zustand: {link} ist kein Verweis")
            os.symlink(target, link)
        _sync_dir(self.root)

    # -- earlier generations --------------------------------------------

    def generation_indexes(self, generation: str) -> Path | None:
        """Directory with the index copies of generation, None if unknown."""
        _check_generation(generation)
        path = self._generations / generation
        return path if path.is_dir() else None

    def generations(self) -> list[str]:
        """The generations whose index copies the store keeps, by name."""
        if not self._generations.is_dir():
            return []
        return sorted(path.name for path in self._generations.iterdir()
                      if path.is_dir() and _GENERATION.fullmatch(path.name))

    def restage(self, generation: str, staged: Path) -> None:
        """Rebuild generation in the empty directory staged for a rollback.

        Takes the saved indexes of that generation and hard links of every
        ipk they name from the released tree; refuses when one is gone or
        no longer matches its index.
        """
        self._check_intact()
        source = self.generation_indexes(generation)
        if source is None:
            raise RuntimeError(f"Generation {generation} ist unbekannt")
        staged = Path(staged)
        staged.mkdir(parents=True, exist_ok=True)
        if any(staged.iterdir()):
            raise RuntimeError(
                f"Generation {generation}: {staged} ist nicht leer")
        links = []
        for arch, packages in read_feed(source).items():
            for package in sorted(packages.values(),
                                  key=lambda package: package.filename):
                name = package.filename
                path = self.released_dir / arch / name
                where = f"Generation {generation}: {arch}/{name}"
                if ("/" in name or name in ("", ".", "..") or
                        not path.is_file()):
                    raise RuntimeError(f"{where} ist nicht mehr vorhanden")
                if (path.stat().st_size != package.size or
                        _sha256(path) != package.sha256):
                    raise RuntimeError(f"{where} passt nicht zum Index")
                links.append((path, staged / arch / name))
        _copy_indexes(source, staged)
        for src, dst in links:
            _link_or_copy(src, dst)

    def prune_generations(self, keep: int = 30) -> None:
        """Drop the oldest index copies beyond keep, never the released one."""
        if not self._generations.is_dir():
            return
        released = self.released_generation()
        names = self.generations()
        for name in names[:max(len(names) - keep, 0)]:
            if name != released:
                shutil.rmtree(self._generations / name)
