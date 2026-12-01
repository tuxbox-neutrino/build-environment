"""Backup of the PR service database that numbers the published packages."""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .config import Config

DATABASE_NAME = "prserv.sqlite3"
#: A backup directory is named by the build id of its run.
_BUILD_ID = re.compile(r"\d{8}T\d{6}Z")


def _snapshot(source: Path, copy: Path) -> None:
    """A consistent copy of the database source through SQLite itself.

    The backup API reads one consistent state, the part still in a
    write-ahead log included, while the PR service may be writing.
    """
    database = sqlite3.connect(source, timeout=60)
    try:
        target = sqlite3.connect(copy)
        try:
            database.backup(target)
        finally:
            target.close()
    finally:
        database.close()


def backup_pr_database(cfg: Config, build_id: str, keep: int = 30) -> Path:
    """Copy the PR database next to the run's archive and prune old copies.

    The database is the only record of which package revisions were
    already handed out; losing it lets version numbers repeat. The copy
    is made under a temporary name and renamed into place, so a backup
    directory always holds a complete database. Pruning keeps the newest
    keep directories named by a build id, never removes the copy just
    made and leaves every other directory alone. Returns the new copy.
    """
    if keep < 1:
        raise ValueError(f"keep must be at least 1, got {keep}")
    source = cfg.persist_dir / DATABASE_NAME
    if not source.is_file():
        raise RuntimeError(f"PR-Datenbank fehlt: {source}")
    root = cfg.archive_root / "prserv"
    root.mkdir(parents=True, exist_ok=True)
    target = root / build_id
    tmp = Path(tempfile.mkdtemp(dir=root, prefix=f".{build_id}."))
    try:
        _snapshot(source, tmp / DATABASE_NAME)
        os.rename(tmp, target)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    backups = sorted(path.name for path in root.iterdir()
                     if _BUILD_ID.fullmatch(path.name) and path.is_dir()
                     and not path.is_symlink())
    for name in backups[:max(len(backups) - keep, 0)]:
        if name != build_id:
            shutil.rmtree(root / name)
    return target / DATABASE_NAME
