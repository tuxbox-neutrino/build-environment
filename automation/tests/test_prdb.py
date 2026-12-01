import dataclasses
from pathlib import Path

import pytest

from tuxbox_release.config import Config, Machine
from tuxbox_release.prdb import backup_pr_database


def make_config(tmp_path: Path) -> Config:
    return Config(
        work_root=tmp_path / "work",
        tmp_root=tmp_path / "tmp",
        archive_root=tmp_path / "archive",
        image="tuxbox-build:ci",
        machines=(Machine("hd51", "mutant51"),),
        repo="tuxbox-neutrino/build-environment",
        channel="release",
        mail_to="ops@example.org",
        token="secret",
        pr_authority="a1",
    )


def write_database(cfg: Config, payload: bytes = b"pr-data") -> Path:
    cfg.persist_dir.mkdir(parents=True, exist_ok=True)
    source = cfg.persist_dir / "prserv.sqlite3"
    source.write_bytes(payload)
    return source


def test_backup_copies_the_database(tmp_path):
    cfg = make_config(tmp_path)
    source = write_database(cfg)
    copy = backup_pr_database(cfg, "20261201-0300")
    assert copy == cfg.archive_root / "prserv" / "20261201-0300" / "prserv.sqlite3"
    assert copy.read_bytes() == source.read_bytes()


def test_missing_database_is_refused(tmp_path):
    cfg = make_config(tmp_path)
    with pytest.raises(RuntimeError, match="PR-Datenbank fehlt"):
        backup_pr_database(cfg, "20261201-0300")
    assert not (cfg.archive_root / "prserv").exists()


def test_only_the_newest_backups_are_kept(tmp_path):
    cfg = make_config(tmp_path)
    write_database(cfg)
    for build_id in ("20261101-0300", "20261102-0300", "20261103-0300"):
        backup_pr_database(cfg, build_id, keep=30)
    backup_pr_database(cfg, "20261104-0300", keep=2)
    kept = sorted(p.name for p in (cfg.archive_root / "prserv").iterdir())
    assert kept == ["20261103-0300", "20261104-0300"]
