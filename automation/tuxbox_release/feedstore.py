"""Local state of one machine's feed line between release runs.

The build host keeps, per machine: the high-water table, the kernel
baseline, a pending approval, the generation a rollback returned to (which
holds the next release until it is approved), the tree of the last recorded
generation (``released/``), the day each superseded ipk stopped being named
by an index (``released.json``) and copies of the indexes of earlier
generations (``generations/``) for a rollback. No network and no subprocess
work.

``released`` and ``released.json`` are fixed symlinks into
``released.d/current``, which points at one complete state directory. A
record builds the next state directory beside the current one, flushes it
to disk and then switches ``current`` with a single rename, so a record
that fails half-way leaves the previous state untouched. Links or state
directories that do not fit together mark a damaged store, which is
refused rather than read as one that never released anything.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from datetime import date
from pathlib import Path

from .feedindex import Package, read_feed

_INDEXES = ("Packages", "Packages.gz")
#: Generation ids are build ids: a plain directory name, no dot first.
_GENERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20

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
        self.released_dir = self.root / "released"
        self._released_json = self.root / "released.json"
        self._states = self.root / "released.d"
        self._current = self._states / "current"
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

    def approval(self) -> str:
        return (_read_text(self.root / "approved") or "").strip()

    def set_approval(self, fingerprint: str) -> None:
        _atomic_write(self.root / "approved", f"{fingerprint}\n".encode())

    def clear_approval(self) -> None:
        (self.root / "approved").unlink(missing_ok=True)

    def take_approval(self, fingerprint: str) -> bool:
        """Remove the stored approval if, and only if, it is fingerprint.

        The approval is moved aside before it is read, so one that the
        approve command writes meanwhile is never removed in its place: a
        moved one that does not match goes back only where no newer one
        has arrived. Returns whether the approval was taken.
        """
        path = self.root / "approved"
        taken = self.root / f".approved.taken.{os.getpid()}"
        try:
            os.rename(path, taken)
        except FileNotFoundError:
            return False
        try:
            if taken.read_text(encoding="utf-8").strip() == fingerprint:
                return True
            try:
                os.link(taken, path)
            except FileExistsError:
                pass
            return False
        finally:
            taken.unlink(missing_ok=True)
            _sync_dir(self.root)

    def rollback(self) -> str:
        """The generation the line was rolled back to; "" when none."""
        return (_read_text(self.root / "rollback") or "").strip()

    def set_rollback(self, generation: str) -> None:
        _atomic_write(self.root / "rollback", f"{generation}\n".encode())

    def clear_rollback(self) -> None:
        (self.root / "rollback").unlink(missing_ok=True)

    # -- released state -------------------------------------------------

    def _check_intact(self) -> None:
        """Refuse a store whose links and state directories do not fit.

        A fixed link or current pointing nowhere, current without both
        fixed links, or state directories without current: reading such a
        store would make it look as if nothing had been released.
        """
        for link in (self._released_json, self.released_dir, self._current):
            if link.is_symlink() and not link.exists():
                raise RuntimeError(f"Feed-Zustand {link} ist beschaedigt")
        if self._current.is_symlink():
            for link in (self._released_json, self.released_dir):
                if not link.is_symlink():
                    raise RuntimeError(f"Feed-Zustand {link} ist beschaedigt")
        elif self._states.is_dir() and any(
                path.is_dir() for path in self._states.iterdir()):
            raise RuntimeError(f"Feed-Zustand {self._states} ist beschaedigt")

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
        keeps a copy of the indexes under generations/<build_id>.
        """
        _check_generation(build_id)
        _, retired_before = self._released()
        self._states.mkdir(parents=True, exist_ok=True)
        state = Path(tempfile.mkdtemp(dir=self._states, prefix=f"{build_id}."))
        generation = None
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
            generation = self._save_indexes(build_id, staged)
            self._ensure_links()
            # The new state must be on disk before current selects it.
            os.sync()
            _swap_symlink(self._current, state.name)
            _sync_dir(self._states)
        except BaseException:
            # Whether the switch happened is read from the link itself: an
            # exception can arrive right after the rename.
            if not self._selects(state):
                shutil.rmtree(state, ignore_errors=True)
                if generation is not None:
                    shutil.rmtree(generation, ignore_errors=True)
                self._drop_dangling_links()
            raise
        for path in self._states.iterdir():
            if path.name in (self._current.name, state.name):
                continue
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)

    def _save_indexes(self, build_id: str, staged: Path) -> Path | None:
        """Copy the indexes of staged to generations/<build_id>.

        Returns the directory when this call created it. An existing copy
        with the same indexes (a repeated record) is kept as it is; one
        with other indexes is refused.
        """
        self._generations.mkdir(parents=True, exist_ok=True)
        target = self._generations / build_id
        tmp = Path(tempfile.mkdtemp(dir=self._generations,
                                    prefix=f".{build_id}."))
        try:
            _copy_indexes(staged, tmp)
            if not target.exists():
                os.rename(tmp, target)
                return target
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
        for link, target in (
                (self.released_dir, "released.d/current/released"),
                (self._released_json, "released.d/current/released.json")):
            if link.is_symlink():
                continue
            if link.exists():
                raise RuntimeError(f"Feed-Zustand: {link} ist kein Verweis")
            os.symlink(target, link)
        _sync_dir(self.root)

    def _drop_dangling_links(self) -> None:
        """Remove the fixed links a failed first record left pointing nowhere.

        Only while no current exists: then nothing was ever released and
        the links are this record's own.
        """
        if os.path.lexists(self._current):
            return
        for link in (self.released_dir, self._released_json):
            if link.is_symlink() and not link.exists():
                link.unlink()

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
