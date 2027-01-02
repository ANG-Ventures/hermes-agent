"""``hermes profile create --clone-all`` copies a database through SQLite, not as a raw file (t_f573fb20)."""
import contextlib
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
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


_BROWSER = """
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1], isolation_level=None)
conn.execute("CREATE TABLE t (v)")
conn.execute("INSERT INTO t VALUES (1)")
conn.execute("BEGIN EXCLUSIVE")
print("locked", flush=True)
sys.stdin.read()
"""
_OTHER_WRITER = """
import sqlite3, sys
try:
    sqlite3.connect(sys.argv[1], isolation_level=None, timeout=0).execute("BEGIN IMMEDIATE")
    print("acquired")
except sqlite3.OperationalError as exc:
    print(exc)
"""


@contextlib.contextmanager
def _locked_by_a_browser(db: Path):
    """Another process makes *db* and keeps it locked."""
    with subprocess.Popen([sys.executable, "-c", _BROWSER, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as browser:
        assert browser.stdout.readline() == "locked\n"
        yield  # leaving closes its stdin, which ends it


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
    with _locked_by_a_browser(source / "History"):
        with caplog.at_level(logging.WARNING):
            clone = _clone()
    assert _rows(clone / "History") == ("ok", 1)
    assert [r for r in caplog.records if "copied as plain files" in r.getMessage() and "History" in r.getMessage()]


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("link_first", [True, False])
def test_a_locked_databases_linked_sidecar_stays_a_link_and_its_target_is_not_written(source, monkeypatch, link_first):
    """Prism 091b71a8c957: the clone has the link already, and the plain copy of the sidecar wrote through it."""
    monkeypatch.setattr("hermes_cli.profiles_export_scrub._CLONE_LOCK_WAIT_SECONDS", 0.0)
    (source / "notes").mkdir()
    outside = source / "profiles" / "saved"  # what the link leads to from the clone's own folder
    real = os.scandir

    def scandir(path):
        with real(path) as entries:
            found = sorted(entries, key=lambda e: e.name.endswith("-shm") is not link_first)
        return contextlib.nullcontext(iter(found))

    with _locked_by_a_browser(source / "notes/History"):
        (source / "notes/History-shm").symlink_to("../../saved")
        (source.parent / "saved").write_text("beside the home")
        outside.parent.mkdir(exist_ok=True)
        outside.write_text("beside the clone")
        monkeypatch.setattr(shutil.os, "scandir", scandir)
        clone = _clone()
    assert os.readlink(clone / "notes/History-shm") == "../../saved"
    assert outside.read_text() == "beside the clone"
    assert _rows(clone / "notes/History") == ("ok", 1)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("empty", [False, True])
def test_a_clone_keeps_the_write_lock_this_process_holds(source, monkeypatch, empty):
    """Prism 091b71a8c957: the plain copy of a database this process keeps locked dropped the lock. That clone is
    refused and leaves nothing behind; of a database with nothing in it yet the clone has an empty file."""
    monkeypatch.setattr("hermes_cli.profiles_export_scrub._CLONE_LOCK_WAIT_SECONDS", 0.0)
    db = source / "History"
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as conn:
        if not empty:
            conn.execute("CREATE TABLE t (v)")
        conn.execute("BEGIN EXCLUSIVE")
        if empty:
            assert (_clone() / "History").read_bytes() == b""
        else:
            with pytest.raises(ValueError, match="History.*this process has it open"):
                _clone()
            assert not [p.name for p in (source / "profiles").iterdir() if "copy" in p.name]
        other = subprocess.run([sys.executable, "-c", _OTHER_WRITER, str(db)], capture_output=True, text=True, check=True)
        assert other.stdout == "database is locked\n"
