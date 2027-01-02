"""``hermes profile create --clone-all`` copies a database through SQLite, not as a raw file (t_f573fb20)."""
import contextlib
import logging
import shutil
import sqlite3
from pathlib import Path

import pytest

from hermes_cli import profiles


@pytest.fixture
def source(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model:\n  default: m\n")
    return home


def _clone() -> Path:
    return profiles.create_profile("copy", clone_from="default", clone_all=True)


def _rows(db: Path) -> tuple[str, int]:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        return conn.execute("PRAGMA integrity_check").fetchone()[0], conn.execute("SELECT count(*) FROM t").fetchone()[0]


@pytest.mark.parametrize("mode", ["delete", "wal"])
@pytest.mark.parametrize("name", ["memory_store.db", "notes/history.sqlite"])
def test_a_database_written_during_the_clone_is_copied_whole(source, monkeypatch, name, mode):
    """The writer commits while a raw copy has read half of the file: the two halves are of different moments, and the
    clone fails its integrity check. The backup API takes one moment."""
    db = source / name
    db.parent.mkdir(exist_ok=True)
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as writer:
        writer.execute(f"PRAGMA journal_mode={mode}")
        writer.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
        writer.execute("CREATE INDEX i ON t(body)")
        writer.execute("BEGIN")
        writer.executemany("INSERT INTO t(body) VALUES (hex(randomblob(60)))", [()] * 500)
        writer.execute("COMMIT")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        real = shutil.copyfile

        def copyfile(src, dst, **kw):
            if Path(src).name != db.name:
                return real(src, dst, **kw)
            with open(src, "rb") as read, open(dst, "wb") as write:
                write.write(read.read(db.stat().st_size // 2 // 4096 * 4096))
                writer.execute("UPDATE t SET body = hex(randomblob(60))")
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                write.write(read.read())
            return dst

        monkeypatch.setattr(shutil, "copyfile", copyfile)
        clone = _clone()
    beside = [p.name for p in (clone / name).parent.iterdir() if p.name.startswith(db.name) and p.name != db.name]
    assert _rows(clone / name) == ("ok", 500)
    assert beside == []


def test_a_file_that_is_no_database_is_cloned_byte_for_byte(source):
    (source / "Thumbs.db").write_bytes(b"not sqlite")
    (source / "Thumbs.db-journal").write_bytes(b"nor this")
    clone = _clone()
    assert (clone / "Thumbs.db").read_bytes() == b"not sqlite" and (clone / "Thumbs.db-journal").read_bytes() == b"nor this"


def test_a_database_that_stays_locked_does_not_stop_the_clone_and_is_named(source, monkeypatch, caplog):
    """A running browser keeps its databases locked for as long as it runs."""
    monkeypatch.setattr("hermes_cli.profiles_export_scrub._CLONE_LOCK_WAIT_SECONDS", 0.0)
    with contextlib.closing(sqlite3.connect(source / "History", isolation_level=None)) as browser:
        browser.execute("CREATE TABLE t (v)")
        browser.execute("INSERT INTO t VALUES (1)")
        browser.execute("BEGIN EXCLUSIVE")
        with caplog.at_level(logging.WARNING):
            clone = _clone()
    assert _rows(clone / "History") == ("ok", 1)
    assert [r for r in caplog.records if "copied as plain files" in r.getMessage() and "History" in r.getMessage()]
