"""Tests for the read-only DB preflight (port of Kilo-Org/kilocode#12508).

A stray read-only ``state.db`` / ``-wal`` / ``-shm`` (sudo run, restored
backup, copied dotfiles) used to surface as an opaque
``sqlite3.OperationalError: attempt to write a readonly database`` raised
from deep inside ``_init_schema`` — naming no file and no fix.

``preflight_db_writability`` now runs before the first connection:

- files inside the Hermes home tree are repaired with ``chmod u+rw``
  (the safe scope — chmod fails on files the user doesn't own);
- anything else fails fast with an error naming the exact file and the
  exact ``chmod`` command;
- WAL sidecars are never deleted, so committed frames survive repair.
"""

import os
import sqlite3
import stat
import sys
from pathlib import Path

import pytest

import storage_user_copy
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state import repair as repair_module
from persistence.sqlite._state.repair import preflight_db_writability

pytestmark = [
    pytest.mark.platforms("posix"),  # POSIX chmod semantics
    pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root bypasses file permission checks",
    ),
]


@pytest.fixture()
def hermes_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME so the repair scope covers tmp DBs."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE t (x)")
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    conn.close()


def _make_wal_db(path: Path) -> None:
    """Create a WAL-mode DB with committed-but-uncheckpointed frames."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x)")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    # Hold an open READ transaction on a read-only second connection while
    # the writer closes. The holder's SHARED lock stops the writer's
    # checkpoint-and-unlink on close (a bare open connection is not enough:
    # stock Linux sqlite checkpoints and deletes the WAL anyway). The ro
    # holder then closes last, and a read-only connection never checkpoints.
    # The committed row therefore lives only in the -wal file.
    holder = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    holder.execute("BEGIN")
    holder.execute("SELECT count(*) FROM t").fetchone()
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    conn.close()
    holder.execute("COMMIT")
    holder.close()
    assert path.with_name(path.name + "-wal").is_file(), (
        "fixture precondition: -wal sidecar must survive with pending frames"
    )


class TestRepairScope:
    def test_repairs_readonly_db_inside_home(self, hermes_home):
        db = hermes_home / "state.db"
        _make_db(db)
        os.chmod(db, 0o444)

        preflight_db_writability(db, db_label="state.db")

        assert os.access(db, os.W_OK)

    def test_repairs_readonly_sidecars(self, hermes_home):
        db = hermes_home / "state.db"
        _make_wal_db(db)
        wal = db.with_name(db.name + "-wal")
        assert wal.is_file(), "fixture must leave a -wal behind"
        os.chmod(db, 0o444)
        os.chmod(wal, 0o444)

        preflight_db_writability(db, db_label="state.db")

        assert os.access(db, os.W_OK)
        assert os.access(wal, os.W_OK)


    def test_repairs_readonly_parent_directory(self, hermes_home):
        sub = hermes_home / "kanban"
        sub.mkdir()
        db = sub / "kanban.db"
        _make_db(db)
        os.chmod(sub, 0o555)
        try:
            preflight_db_writability(db, db_label="kanban.db")
            assert os.access(sub, os.W_OK)
        finally:
            os.chmod(sub, 0o755)


class TestRefusalOutsideScope:
    def test_actionable_error_names_file_and_chmod(self, hermes_home, tmp_path):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        db = outside / "custom.db"
        _make_db(db)
        os.chmod(db, 0o444)
        try:
            with pytest.raises(sqlite3.OperationalError) as exc_info:
                preflight_db_writability(db, db_label="custom.db")
            msg = str(exc_info.value)
            assert str(db) in msg
            # Must NOT have silently chmod'd a file outside the home tree.
            assert not os.access(db, os.W_OK)
        finally:
            os.chmod(db, 0o644)

    def test_wal_error_warns_against_deletion(self, hermes_home, tmp_path):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        db = outside / "custom.db"
        _make_wal_db(db)
        wal = db.with_name(db.name + "-wal")
        os.chmod(wal, 0o444)
        try:
            with pytest.raises(sqlite3.OperationalError) as exc_info:
                preflight_db_writability(db, db_label="custom.db")
            msg = str(exc_info.value)
            assert str(wal) in msg
        finally:
            os.chmod(wal, 0o644)


class TestCheckpointRace:
    """Regression for t_848a5d29: a sidecar unlinked (last-close checkpoint) or recreated by another
    connection mid-preflight is not a read-only file; sqlite recreates it on open."""

    def test_sidecar_vanishing_mid_check_does_not_refuse(self, hermes_home, tmp_path, monkeypatch):
        outside = tmp_path / "elsewhere"  # out of repair scope: the chmod path cannot mask the race
        outside.mkdir()
        db = outside / "custom.db"
        _make_wal_db(db)
        wal = db.with_name(db.name + "-wal")
        real_access = os.access

        def access_then_checkpoint(p, mode, *a, **kw):
            if Path(p) == wal and wal.exists():
                wal.unlink()  # the other process's last close removes the WAL right here
            return real_access(p, mode, *a, **kw)

        monkeypatch.setattr(repair_module.os, "access", access_then_checkpoint)
        preflight_db_writability(db, db_label="custom.db")

    def test_transient_mode_flip_does_not_refuse(self, hermes_home, tmp_path, monkeypatch):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        db = outside / "custom.db"
        _make_wal_db(db)
        wal = db.with_name(db.name + "-wal")
        real_access = os.access
        calls = {"n": 0}

        def flaky_access(p, mode, *a, **kw):
            if Path(p) == wal:
                calls["n"] += 1
                if calls["n"] == 1:
                    return False  # observed mid-recreate; settled by the next look
            return real_access(p, mode, *a, **kw)

        monkeypatch.setattr(repair_module.os, "access", flaky_access)
        monkeypatch.setattr(repair_module.time, "sleep", lambda s: None)
        preflight_db_writability(db, db_label="custom.db")

    def test_persistently_readonly_wal_still_refuses(self, hermes_home, tmp_path, monkeypatch):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        db = outside / "custom.db"
        _make_wal_db(db)
        wal = db.with_name(db.name + "-wal")
        os.chmod(wal, 0o444)
        monkeypatch.setattr(repair_module.time, "sleep", lambda s: None)
        try:
            with pytest.raises(sqlite3.OperationalError, match="read-only for this user"):
                preflight_db_writability(db, db_label="custom.db")
            assert wal.is_file(), "the WAL must never be deleted"
        finally:
            os.chmod(wal, 0o644)

    def test_main_db_vanishing_mid_check_still_refuses(self, hermes_home, tmp_path, monkeypatch):
        """Absence is safe only for -wal/-shm: a vanished main db must refuse, or the next connect() would
        create an empty database at that path and hide the history."""
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        db = outside / "custom.db"
        _make_db(db)
        moved = outside / "custom.db.moved"
        real_access = os.access

        def access_then_rename(p, mode, *a, **kw):
            if Path(p) == db and db.exists():
                db.rename(moved)  # replaced/renamed away between is_file() and access()
                return False
            return real_access(p, mode, *a, **kw)

        monkeypatch.setattr(repair_module.os, "access", access_then_rename)
        monkeypatch.setattr(repair_module.time, "sleep", lambda s: None)
        with pytest.raises(sqlite3.OperationalError, match="read-only for this user"):
            preflight_db_writability(db, db_label="custom.db")
        assert not db.exists(), "preflight must not create an empty database"
        assert moved.is_file()


class TestSkips:
    @pytest.mark.parametrize("next_opener_recreates", [False, True], ids=["vanished", "recreated"])
    def test_sidecars_unlinked_by_sibling_close_mid_preflight_are_not_readonly(
        self, hermes_home, tmp_path, monkeypatch, next_opener_recreates
    ):
        """A sibling connection's last close() unlinks -wal/-shm after the preflight
        listed them (and the next opener may recreate them before the re-check); a
        vanished sidecar is not read-only (CI flake in
        test_concurrent_openers_zero_byte_startup_serialization). Outside the home
        tree, so the chmod repair cannot mask a false verdict."""
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        db = outside / "state.db"
        sibling = sqlite3.connect(str(db))
        sibling.execute("PRAGMA journal_mode=WAL")
        sibling.execute("CREATE TABLE t (x)")
        sibling.commit()
        wal = db.with_name(db.name + "-wal")
        assert wal.is_file(), "fixture precondition: the live sibling holds a -wal"
        real_access = os.access
        open_sibling, next_opener = [sibling], []

        def access_racing_sibling_close(path, mode, *args, **kwargs):
            if Path(path) != wal or not open_sibling:
                return real_access(path, mode, *args, **kwargs)
            open_sibling.pop().close()  # last connection: SQLite unlinks -wal/-shm
            verdict = real_access(path, mode, *args, **kwargs)
            if next_opener_recreates:
                next_opener.append(conn := sqlite3.connect(str(db)))
                conn.execute("INSERT INTO t VALUES (1)")
                conn.commit()  # a fresh -wal generation appears before the re-check
            return verdict

        monkeypatch.setattr(os, "access", access_racing_sibling_close)
        try:
            preflight_db_writability(db, db_label="state.db")
        finally:
            for conn in next_opener:
                conn.close()
        assert not open_sibling and len(next_opener) == int(next_opener_recreates)

    def test_healthy_db_untouched(self, hermes_home):
        db = hermes_home / "state.db"
        _make_db(db)
        before = stat.S_IMODE(db.stat().st_mode)
        preflight_db_writability(db)
        assert stat.S_IMODE(db.stat().st_mode) == before


class TestSessionDBIntegration:
    def test_sessiondb_repairs_readonly_dir_before_fresh_db_lock(self, hermes_home):
        sub = hermes_home / "profiles" / "p1"
        sub.mkdir(parents=True)
        os.chmod(sub, 0o555)
        try:
            db = StoreHolder(sub / "state.db")  # absent DB: the quarantine lock lives in this dir
            db.close()
            assert os.access(sub, os.W_OK)
        finally:
            os.chmod(sub, 0o755)

    def test_sessiondb_selfheals_readonly_db_in_home(self, hermes_home):
        db_path = hermes_home / "state.db"
        first = StoreHolder(db_path)
        first.close()
        for suffix in ("", "-wal", "-shm"):
            p = db_path.with_name(db_path.name + suffix)
            if p.is_file():
                os.chmod(p, 0o444)

        db = StoreHolder(db_path)  # must not raise "readonly database"
        try:
            assert os.access(db_path, os.W_OK)
        finally:
            db.close()

    def test_sessiondb_repairs_readonly_dir_with_no_db(self, hermes_home):
        """No state.db takes the quarantine-lock path; the lock file lives in the db's directory, so the
        directory repair must run before the lock opens (Prism 26a59b3bfb21)."""
        sub = hermes_home / "profiles" / "p"
        sub.mkdir(parents=True)
        os.chmod(sub, 0o555)
        try:
            db = StoreHolder(sub / "state.db")  # must not raise PermissionError on the lock file
            try:
                assert os.access(sub, os.W_OK)
            finally:
                db.close()
        finally:
            os.chmod(sub, 0o755)

    def test_sessiondb_actionable_error_outside_home(
        self, hermes_home, tmp_path
    ):
        outside = tmp_path / "custom-loc"
        outside.mkdir()
        db_path = outside / "state.db"
        first = StoreHolder(db_path)
        first.close()
        os.chmod(db_path, 0o444)
        storage_user_copy.set_last_init_error(None)
        try:
            with pytest.raises(sqlite3.OperationalError) as exc_info:
                StoreHolder(db_path)
            msg = str(exc_info.value)
            assert str(db_path) in msg
        finally:
            os.chmod(db_path, 0o644)
            storage_user_copy.set_last_init_error(None)
