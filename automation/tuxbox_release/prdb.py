"""Backup of the PR service database that numbers the published packages."""
from __future__ import annotations

import shutil
from pathlib import Path

from .config import Config

DATABASE_NAME = "prserv.sqlite3"


def backup_pr_database(cfg: Config, build_id: str, keep: int = 30) -> Path:
    """Copy the PR database next to the run's archive and prune old copies.

    The database is the only record of which package revisions were
    already handed out; losing it lets version numbers repeat. Backup
    directories are named by build id, so sorting by name puts the oldest
    first. Returns the new copy.
    """
    source = cfg.persist_dir / DATABASE_NAME
    if not source.is_file():
        raise RuntimeError(f"PR-Datenbank fehlt: {source}")
    root = cfg.archive_root / "prserv"
    target = root / build_id / DATABASE_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    backups = sorted(p for p in root.iterdir() if p.is_dir())
    for stale in backups[:max(len(backups) - keep, 0)]:
        shutil.rmtree(stale)
    return target
