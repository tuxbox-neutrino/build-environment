import sqlite3
from pathlib import Path

import pytest

from tuxbox_release import prdb
from tuxbox_release.config import Config, Machine
from tuxbox_release.prdb import backup_pr_database

ID1, ID2, ID3, ID4 = ("20261101T030000Z", "20261102T030000Z",
                      "20261103T030000Z", "20261104T030000Z")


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


def write_database(cfg: Config, rows=(("a", 1),)) -> Path:
    """A PR database like the one the PR service keeps."""
    cfg.persist_dir.mkdir(parents=True, exist_ok=True)
    source = cfg.persist_dir / "prserv.sqlite3"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE IF NOT EXISTS PRMAIN (version TEXT, "
                   "value INTEGER)")
        db.executemany("INSERT INTO PRMAIN VALUES (?, ?)", rows)
    return source


def _rows(path: Path) -> list:
    db = sqlite3.connect(path)
    try:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return db.execute("SELECT * FROM PRMAIN ORDER BY version").fetchall()
    finally:
        db.close()


def test_backup_copies_the_database(tmp_path):
    cfg = make_config(tmp_path)
    write_database(cfg)
    copy = backup_pr_database(cfg, ID1)
    assert copy == cfg.archive_root / "prserv" / ID1 / "prserv.sqlite3"
    assert _rows(copy) == [("a", 1)]


def test_missing_database_is_refused(tmp_path):
    cfg = make_config(tmp_path)
    with pytest.raises(RuntimeError, match="PR-Datenbank fehlt"):
        backup_pr_database(cfg, ID1)
    assert not (cfg.archive_root / "prserv").exists()


def test_the_backup_of_a_database_being_written_is_readable(tmp_path):
    # In WAL mode the committed rows can still be in the -wal file, and a
    # writer may hold a transaction open while the backup runs.
    cfg = make_config(tmp_path)
    cfg.persist_dir.mkdir(parents=True)
    writer = sqlite3.connect(cfg.persist_dir / "prserv.sqlite3")
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE PRMAIN (version TEXT, value INTEGER)")
        writer.execute("INSERT INTO PRMAIN VALUES ('a', 1)")
        writer.commit()
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO PRMAIN VALUES ('b', 2)")
        copy = backup_pr_database(cfg, ID1)
    finally:
        writer.rollback()
        writer.close()
    assert _rows(copy) == [("a", 1)]


def test_an_interrupted_backup_leaves_no_backup_directory(tmp_path,
                                                          monkeypatch):
    cfg = make_config(tmp_path)
    write_database(cfg)

    def broken(source, copy):
        copy.write_bytes(b"half a database")
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(prdb, "_snapshot", broken)
    with pytest.raises(sqlite3.OperationalError):
        backup_pr_database(cfg, ID1)
    assert list((cfg.archive_root / "prserv").iterdir()) == []


def test_only_the_newest_backups_are_kept(tmp_path):
    cfg = make_config(tmp_path)
    write_database(cfg)
    for build_id in (ID1, ID2, ID3):
        backup_pr_database(cfg, build_id, keep=30)
    backup_pr_database(cfg, ID4, keep=2)
    kept = sorted(p.name for p in (cfg.archive_root / "prserv").iterdir())
    assert kept == [ID3, ID4]


def test_pruning_touches_only_backup_directories(tmp_path):
    cfg = make_config(tmp_path)
    write_database(cfg)
    root = cfg.archive_root / "prserv"
    (root / "0-operator-notes").mkdir(parents=True)
    (root / "before-reset").mkdir()
    for build_id in (ID1, ID2):
        backup_pr_database(cfg, build_id, keep=1)
    assert sorted(p.name for p in root.iterdir()) == [
        "0-operator-notes", ID2, "before-reset"]


def test_the_newest_backup_is_never_removed(tmp_path):
    # A clock that went back gives the new backup an older name; it still
    # stays, and so does the one with the newest name.
    cfg = make_config(tmp_path)
    write_database(cfg)
    backup_pr_database(cfg, ID3, keep=1)
    copy = backup_pr_database(cfg, ID2, keep=1)
    assert copy.is_file()
    assert sorted(p.name for p in (cfg.archive_root / "prserv").iterdir()) \
        == [ID2, ID3]


@pytest.mark.parametrize("keep", [0, -1])
def test_keeping_fewer_than_one_backup_is_refused(tmp_path, keep):
    cfg = make_config(tmp_path)
    write_database(cfg)
    with pytest.raises(ValueError, match="keep"):
        backup_pr_database(cfg, ID1, keep=keep)
    assert not (cfg.archive_root / "prserv").exists()
