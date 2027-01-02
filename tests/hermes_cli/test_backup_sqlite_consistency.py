"""Every SQLite file a backup takes is one consistent copy, or the backup names it (t_5ce58dd9).

2026-12-30: the quick snapshot put a board's live ``-wal`` beside its copy (#2415). A board whose old comments are in
``kanban-archive.db`` was damaged by it every night: they are written back into the copy, so the WAL no longer fits it.
"""
import contextlib
import errno
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from hermes_cli import backup, kanban_archive_read, kanban_comment_archive

BOARD = "kanban/boards/work/kanban.db"


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    (root / "config.yaml").write_text("model: {}\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    return root


def _live(path: Path, rows: int = 1500) -> sqlite3.Connection:
    """A WAL database with an index, its last commit still only in the ``-wal``; the writer stays open."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
    conn.execute("CREATE INDEX i ON t(body)")
    _commit(conn, rows)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    _commit(conn, 1)
    return conn


def _commit(conn: sqlite3.Connection, rows: int) -> None:
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO t(body) VALUES (hex(randomblob(60)))", [()] * rows)
    conn.execute("COMMIT")


def _read(path: Path) -> tuple[list, int]:
    """What the next reader of a copy sees, as the fleet's restore check opens it."""
    with contextlib.closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as conn:
        return conn.execute("PRAGMA integrity_check").fetchall(), conn.execute("SELECT count(*) FROM t").fetchone()[0]


def _snapshot(home: Path) -> tuple[Path, dict]:
    snap = home / "state-snapshots" / str(backup.create_quick_snapshot(hermes_home=home))
    return snap, json.loads((snap / "manifest.json").read_text())


def _move_comments(writer: sqlite3.Connection, archive: Path, count: int) -> None:
    """What ``hermes kanban comment-archive run`` leaves: one card's comments in the archive, their ids on the board."""
    rows: list[dict] = [{"id": n, "task_id": "old", "body": f"{n} " * 900} for n in range(1, count + 1)]
    with kanban_comment_archive._archive(archive, write=True) as conn:
        kanban_comment_archive._store(conn, list(rows[0]), rows, 1)
        digest = kanban_archive_read.digest(kanban_archive_read.archived_comments(conn, [r["id"] for r in rows]).values())
    writer.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY)")
    writer.execute("INSERT INTO tasks VALUES ('old')")
    writer.execute("CREATE TABLE task_comments (id INTEGER PRIMARY KEY, task_id TEXT, body TEXT)")
    writer.execute(f"CREATE TABLE {kanban_archive_read.MOVED_TABLE} (task_id TEXT PRIMARY KEY, ids TEXT, sha256 TEXT, moved_at INTEGER)")
    writer.execute(f"INSERT INTO {kanban_archive_read.MOVED_TABLE} VALUES ('old', ?, ?, 1)",
                   (json.dumps([r["id"] for r in rows]), digest))


def test_a_board_whose_comments_were_moved_is_copied_whole(home, monkeypatch):
    """No checkpoint and no race: one ordinary commit after the board was copied is enough."""
    copy2 = shutil.copy2
    with contextlib.closing(_live(home / BOARD)) as writer:
        _move_comments(writer, (home / BOARD).with_name("kanban-archive.db"), 70)
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        _commit(writer, 1)

        def copy_after_a_commit(src, dst, **kwargs):
            if str(src).endswith("-wal"):
                _commit(writer, 200)
            return copy2(src, dst, **kwargs)

        monkeypatch.setattr(shutil, "copy2", copy_after_a_commit)
        rglob = Path.rglob
        monkeypatch.setattr(Path, "rglob", lambda self, pattern: iter(
            sorted(rglob(self, pattern), key=lambda p: p.name.endswith("-wal"))))
        snap, _ = _snapshot(home)

    assert _read(snap / BOARD) == ([("ok",)], 1502)
    with contextlib.closing(sqlite3.connect(snap / BOARD)) as conn:
        assert conn.execute("SELECT count(*) FROM task_comments").fetchone() == (70,)


@pytest.mark.parametrize("name", ["kanban.db.bak-before-sweep", "history.sqlite"])
def test_a_database_under_another_name_is_copied_with_its_wal(home, name):
    rel = f"kanban/boards/work/{name}"
    with contextlib.closing(_live(home / rel)):
        snap, manifest = _snapshot(home)
        out = home.parent / "full.zip"
        assert backup.run_backup(Namespace(output=str(out)))
    with zipfile.ZipFile(out) as zf:
        zf.extractall(home.parent / "full")

    for copy in (snap, home.parent / "full"):
        assert [p.name for p in (copy / rel).parent.iterdir() if p.name.startswith(name) and p.stat().st_size] == [name]
        assert _read(copy / rel) == ([("ok",)], 1501)
    assert rel in manifest["files"]


def test_another_readers_private_copies_are_left_out_of_a_quick_snapshot(home):
    _live(home / BOARD).close()
    _live(home / "kanban/boards/work/.sqlite-snapshots/fleet-1-x/snapshot.db").close()
    _, manifest = _snapshot(home)
    assert [rel for rel in manifest["files"] if rel.startswith("kanban")] == [BOARD]


def test_a_copy_past_its_time_budget_is_removed_and_named(home, monkeypatch, capsys):
    _live(home / BOARD, rows=6000).close()
    with contextlib.closing(sqlite3.connect(home / BOARD)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")  # copied in steps: the budget is read between them
    monkeypatch.setattr("hermes_cli.backup_sqlite._safe_copy_budget_s", lambda _src: -1.0)
    snap, manifest = _snapshot(home)
    assert not (snap / BOARD).exists() and BOARD not in manifest["files"]
    assert manifest["failed_dbs"] == [BOARD]
    assert BOARD in capsys.readouterr().out


def _damaged(path: Path) -> None:
    _live(path).close()
    data = bytearray(path.read_bytes())
    data[4096 * 20:4096 * 24] = b"\xa5" * 4096 * 4
    path.write_bytes(data)


def test_a_full_backup_of_a_damaged_database_says_incomplete_and_names_it(home, capsys):
    _damaged(home / BOARD)
    out = home.parent / "full.zip"
    assert backup.run_backup(Namespace(output=str(out))) is False
    said = capsys.readouterr().out
    assert "Backup incomplete" in said and f"{BOARD}: " in said
    with zipfile.ZipFile(out) as zf:
        assert BOARD in zf.namelist()  # all there is of it, for a repair

    assert backup.create_pre_update_backup(hermes_home=home) is None
    assert len(list((home / "backups").glob("*.incomplete.zip"))) == 1


def test_a_providers_database_outside_the_home_is_copied_with_its_wal(home, monkeypatch):
    store = home.parent / ".provider"
    monkeypatch.setattr(backup, "_collect_memory_provider_external_paths", lambda: [store])
    out = home.parent / "full.zip"
    with contextlib.closing(_live(store / "facts.db")):
        assert backup.run_backup(Namespace(output=str(out)))
    with zipfile.ZipFile(out) as zf:
        zf.extract("_external/.provider/facts.db", home.parent / "full")
    assert _read(home.parent / "full/_external/.provider/facts.db") == ([("ok",)], 1501)


def test_a_restore_does_not_replay_the_wal_an_older_snapshot_holds(home):
    """Snapshots taken before the fix hold the board's live WAL and list it as a file to restore."""
    with contextlib.closing(_live(home / BOARD)) as writer:
        snap, manifest = _snapshot(home)
        _commit(writer, 400)
        writer.execute("PRAGMA wal_checkpoint(RESTART)")
        _commit(writer, 5)
        for side in ("-wal", "-shm"):
            shutil.copy2(f"{home / BOARD}{side}", f"{snap / BOARD}{side}")
            manifest["files"][BOARD + side] = 1
    (snap / "manifest.json").write_text(json.dumps(manifest))

    assert backup.restore_quick_snapshot(snap.name, hermes_home=home) is True
    assert _read(home / BOARD) == ([("ok",)], 1501)


def test_an_import_over_a_database_under_another_name_leaves_no_foreign_wal(home):
    rel = "workspace/history.sqlite"
    out = home.parent / "full.zip"
    with contextlib.closing(_live(home / rel)) as writer:
        assert backup.run_backup(Namespace(output=str(out)))
        _commit(writer, 400)
        assert not backup.run_import(Namespace(zipfile=str(out), force=True))
        assert writer.execute("SELECT count(*) FROM t").fetchone() == (1501,)
    assert _read(home / rel) == ([("ok",)], 1501)


@pytest.mark.parametrize("config", [True, False], ids=["the rest is kept", "nothing else to keep"])
def test_a_quick_backup_that_left_a_database_out_exits_1_and_names_it(home, capsys, config):
    """It exited 0, so a timer took the night for backed up (t_6d41d3a1)."""
    (home / BOARD).parent.mkdir(parents=True)
    (home / BOARD).write_bytes(b"not a database" * 100)
    if not config:
        (home / "config.yaml").unlink()
    with pytest.raises(SystemExit) as exc:
        backup.cmd_backup(Namespace(quick=True, label="nightly"))
    out, err = capsys.readouterr()
    assert exc.value.code == 1 and BOARD in err
    assert ("State snapshot created: " in out) is config  # what a caller finds the rest by
    assert "No state files found" not in out


def test_a_whole_quick_backup_exits_0(home, capsys):
    _live(home / BOARD).close()
    backup.cmd_backup(Namespace(quick=True, label=None))
    assert capsys.readouterr().err == ""


def test_a_store_behind_a_dead_link_is_named_too(home, capsys):
    (home / "state.db").symlink_to(home.parent / "unmounted" / "state.db")
    with pytest.raises(SystemExit):
        backup.cmd_backup(Namespace(quick=True, label=None))
    assert "database(s): state.db" in capsys.readouterr().err


def test_session_files_without_a_state_db_are_named_too(home, capsys):
    """They are restored only with a ``state.db``, so the snapshot leaves them out."""
    _live(home / "sessions/ab/ab123.db").close()
    with pytest.raises(SystemExit) as exc:
        backup.cmd_backup(Namespace(quick=True, label=None))
    assert exc.value.code == 1 and "database(s): sessions/ab/ab123.db" in capsys.readouterr().err


@pytest.mark.parametrize("folder", [False, True], ids=["a file that is gone", "a folder"])
def test_a_board_that_is_a_link_to_no_file_is_named_too(home, capsys, folder):
    target = home.parent / "unmounted"
    if folder:
        target.mkdir()
    left_out = home / "kanban/workspaces/t_1/scratch.db"  # what the walk leaves out stays unnamed
    for link in (home / BOARD, left_out):
        link.parent.mkdir(parents=True)
        link.symlink_to(target)
    with pytest.raises(SystemExit) as exc:
        backup.cmd_backup(Namespace(quick=True, label=None))
    assert exc.value.code == 1 and capsys.readouterr().err.endswith(f"database(s): {BOARD}\n")


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root enters any folder")
def test_a_board_in_a_folder_that_may_not_be_entered_is_named_too(home, capsys):
    _live(home / BOARD).close()
    (home / BOARD).parent.chmod(0o400)  # its names can be listed, its files not looked at
    try:
        with pytest.raises(SystemExit) as exc:
            backup.cmd_backup(Namespace(quick=True, label=None))
    finally:
        (home / BOARD).parent.chmod(0o700)
    assert exc.value.code == 1 and capsys.readouterr().err.endswith(f"database(s): {BOARD}\n")


_OTHER_WRITER = """
import sqlite3, sys
try:
    sqlite3.connect(sys.argv[1], isolation_level=None, timeout=0).execute("BEGIN IMMEDIATE")
    print("acquired")
except sqlite3.OperationalError as exc:
    print(exc)
"""


def _second_process_begins(db: Path) -> str:
    return subprocess.run([sys.executable, "-c", _OTHER_WRITER, str(db)], capture_output=True, text=True, check=True).stdout.strip()


def _export(home: Path, monkeypatch, out: Path) -> None:
    from hermes_cli import profiles

    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: home.parent)
    monkeypatch.setattr(profiles, "get_profile_dir", lambda name: home)
    monkeypatch.setattr(profiles, "validate_profile_name", lambda name: None)
    profiles.export_profile("coder", str(out))


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("rel", ["state.db", "memory_store.db", "kanban/boards/work/history.sqlite"],
                         ids=["the store admin's copy", "the plain copy", "known by its header"])
@pytest.mark.parametrize("way", ["quick", "full", "export"])
def test_a_copy_keeps_the_write_lock_this_process_holds(home, tmp_path, monkeypatch, way, rel):
    """Prism 02368a17e0c1: the copy read the journal mode through a descriptor of its own, and closing that one drops
    this process's POSIX locks: another process began a write inside the open transaction. So did the read of the header
    that tells a database under another name."""
    (home / rel).parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(home / rel, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE t (v)")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT INTO t VALUES (1)")
        assert _second_process_begins(home / rel) == "database is locked"
        if way == "quick":
            backup.create_quick_snapshot(hermes_home=home)
        elif way == "full":
            backup.run_backup(Namespace(output=str(tmp_path / "out.zip")))
        else:
            with contextlib.suppress(ValueError):  # refused or written, the lock stays
                _export(home, monkeypatch, tmp_path / "out.tar.gz")
        assert _second_process_begins(home / rel) == "database is locked"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("rel", ["state.db", "memory_store.db"])
@pytest.mark.parametrize("way", ["quick", "full", "export"])
def test_a_copy_that_fails_keeps_the_write_lock_this_process_holds(home, tmp_path, monkeypatch, way, rel):
    """Prism 488210b6ca21: the look at whether a database that could not be copied is zeroed dropped the lock."""
    from persistence.sqlite.admin import _backup
    from hermes_cli import backup_sqlite

    for module in (backup_sqlite, _backup):
        monkeypatch.setattr(module._safe_copy_db, "__kwdefaults__", {"timeout_seconds": 0.2})
    with contextlib.closing(sqlite3.connect(home / rel, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE t (v)")
        conn.execute("BEGIN EXCLUSIVE")
        if way == "quick":
            _, manifest = _snapshot(home)
            assert manifest["failed_dbs"] == [rel]
        elif way == "full":
            backup.run_backup(Namespace(output=str(tmp_path / "out.zip")))
        else:
            with pytest.raises(ValueError):
                _export(home, monkeypatch, tmp_path / "out.tar.gz")
        assert _second_process_begins(home / rel) == "database is locked"


@pytest.mark.platforms("posix")
def test_asking_whether_an_empty_file_is_a_database_keeps_its_lock(tmp_path):
    """Prism 15725b491d12: a database nothing was committed to yet is an empty file, and may be locked."""
    from hermes_cli.sqlite_safe_read import is_database_file

    with contextlib.closing(sqlite3.connect(tmp_path / "new.sqlite", isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert not is_database_file(tmp_path / "new.sqlite")
        assert _second_process_begins(tmp_path / "new.sqlite") == "database is locked"


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("way", ["quick", "full", "export"])
def test_a_copy_keeps_the_write_lock_on_a_database_with_nothing_in_it_yet(home, tmp_path, monkeypatch, way):
    """Prism 15725b491d12: it is an empty file, and was copied as a plain one."""
    rel = "kanban/boards/work/new.sqlite"
    (home / rel).parent.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(home / rel, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        if way == "quick":
            assert _snapshot(home)[1]["files"][rel] == 0
        elif way == "full":
            backup.run_backup(Namespace(output=str(tmp_path / "out.zip")))
            with zipfile.ZipFile(tmp_path / "out.zip") as zf:
                assert zf.read(rel) == b""
        else:
            _export(home, monkeypatch, tmp_path / "out.tar.gz")
            with tarfile.open(tmp_path / "out.tar.gz") as tar:
                assert [m.size for m in tar if m.name.endswith(rel)] == [0]
        assert _second_process_begins(home / rel) == "database is locked"


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root writes in any folder")
def test_an_export_keeps_the_lock_on_a_database_in_a_folder_that_takes_no_file(home, tmp_path, monkeypatch):
    """There the export reads the database as a file when SQLite cannot copy it."""
    from hermes_cli import backup_sqlite

    monkeypatch.setattr(backup_sqlite._safe_copy_db, "__kwdefaults__", {"timeout_seconds": 0.2})
    db = home / "notes/history.sqlite"
    db.parent.mkdir()
    with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE t (v)")
        conn.execute("BEGIN EXCLUSIVE")
        db.parent.chmod(0o500)
        try:
            with pytest.raises(ValueError):
                _export(home, monkeypatch, tmp_path / "out.tar.gz")
        finally:
            db.parent.chmod(0o700)
        assert _second_process_begins(db) == "database is locked"


def test_a_database_held_open_that_needs_a_rollback_is_a_database(tmp_path):
    """Prism ec9f690a77ff: a read-only connection may not roll a hot journal back, and says so."""
    from hermes_cli.sqlite_safe_read import is_database_file

    with contextlib.closing(sqlite3.connect(tmp_path / "live", isolation_level=None)) as conn:
        conn.execute("CREATE TABLE t (v)")
        conn.execute("INSERT INTO t VALUES (zeroblob(400000))")
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN")
        conn.execute("UPDATE t SET v = randomblob(400000)")  # spills: the journal is on disk and hot
        for side in ("", "-journal"):
            shutil.copyfile(f"{tmp_path / 'live'}{side}", f"{tmp_path / 'killed'}{side}")
    with open(tmp_path / "killed", "rb"):
        assert is_database_file(tmp_path / "killed")


def test_a_file_this_process_holds_open_is_a_database_only_if_sqlite_says_so(tmp_path):
    from hermes_cli.sqlite_safe_read import is_database_file

    (tmp_path / "log").write_bytes(b"x" * 4096)
    with open(tmp_path / "log", "rb"):
        assert not is_database_file(tmp_path / "log")
    with contextlib.closing(sqlite3.connect(tmp_path / "history", isolation_level=None)) as conn:
        conn.execute("CREATE TABLE t (v)")
        assert is_database_file(tmp_path / "history")
        conn.execute("BEGIN EXCLUSIVE")
        assert is_database_file(tmp_path / "history")


def _damage_schema(path: Path) -> None:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (v)")
        conn.execute("INSERT INTO t VALUES (7)")
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute("UPDATE sqlite_master SET sql = 'CREATE TABLE t (' WHERE name = 't'")
        conn.commit()


def _cut_short(path: Path) -> None:
    _live(path).close()
    with open(path, "r+b") as handle:
        handle.truncate(path.stat().st_size // 2 // 4096 * 4096)


@pytest.mark.parametrize(("damage", "copied"), [(_damage_schema, True), (_cut_short, False)])
def test_asking_the_journal_mode_changes_nothing_about_which_damaged_database_is_copied(tmp_path, damage, copied):
    from hermes_cli.backup_sqlite import _safe_copy_db

    damage(tmp_path / "a.db")
    assert _safe_copy_db(tmp_path / "a.db", tmp_path / "copy.db") is copied
    assert (tmp_path / "copy.db").exists() is copied


@pytest.mark.parametrize("mode", ["delete", "wal"])
def test_a_source_locked_for_a_moment_is_waited_for(tmp_path, mode):
    """The question about the journal mode needs a lock the read of the header did not."""
    from hermes_cli import backup_sqlite

    with contextlib.closing(sqlite3.connect(tmp_path / "a.db", isolation_level=None)) as conn:
        conn.execute(f"PRAGMA journal_mode={mode}")
        conn.execute("CREATE TABLE t (v)")
        asked = []
        if mode == "delete":
            conn.execute("BEGIN EXCLUSIVE")

        def busy(*args):
            asked.append(args)
            conn.execute("ROLLBACK")

        with contextlib.closing(sqlite3.connect(f"{(tmp_path / 'a.db').as_uri()}?mode=ro", uri=True, timeout=0)) as reader:
            assert backup_sqlite._uses_wal(reader, busy) is (mode == "wal")
        assert len(asked) == (mode == "delete")


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root lists any folder")
@pytest.mark.parametrize(("locked", "named"), [
    ("kanban/boards/work", "kanban/boards/work"), ("kanban/boards", "kanban/boards"), ("kanban", "kanban/boards"),
    ("sessions/ab", "sessions/ab"), ("sessions", "sessions")])
def test_a_folder_that_cannot_be_listed_is_named_and_the_quick_backup_exits_1(home, capsys, monkeypatch, locked, named):
    monkeypatch.setattr("hermes_cli.config._secure_dir", lambda path: None)  # else it opens the user's own sessions/ again
    _live(home / BOARD).close()
    _live(home / "state.db").close()
    _live(home / "sessions/ab/notes.db").close()  # state.db does not name it
    (home / locked).chmod(0)
    try:
        with pytest.raises(SystemExit) as exc:
            backup.cmd_backup(Namespace(quick=True, label=None))
    finally:
        (home / locked).chmod(0o700)
    assert exc.value.code == 1 and capsys.readouterr().err.endswith(f"database(s): {named}\n")
    manifest = next((home / "state-snapshots").glob("*/manifest.json"))
    assert json.loads(manifest.read_text())["failed_dbs"] == [named]


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root lists any folder")
def test_a_scratch_folder_that_cannot_be_listed_is_no_fault(home):
    _live(home / BOARD).close()
    scratch = home / "kanban/boards/work/workspaces/t_1"
    scratch.mkdir(parents=True)
    scratch.chmod(0)
    try:
        _, manifest = _snapshot(home)
    finally:
        scratch.chmod(0o700)
    assert manifest["failed_dbs"] == [] and BOARD in manifest["files"]


def test_judging_a_snapshot_leaves_no_file_beside_its_copies(home):
    """The page check opened a WAL-mode copy read-only, which makes a ``-shm`` and a ``-wal`` and leaves both."""
    from hermes_cli.backup_restore import snapshot_faults

    _live(home / "kanban/boards/work/history.sqlite").close()
    _live(home / BOARD).close()
    snap, manifest = _snapshot(home)
    before = sorted(path.name for path in snap.rglob("*"))
    assert snapshot_faults(snap, manifest["files"]) == []
    assert sorted(path.name for path in snap.rglob("*")) == before


def test_judging_a_snapshot_on_a_read_only_mount_finds_no_fault(home, monkeypatch):
    """Prism e31164524348: there an unlink is refused also for a file that does not exist."""
    from hermes_cli.backup_restore import snapshot_faults

    _live(home / BOARD).close()
    snap, manifest = _snapshot(home)

    def refused(self, missing_ok=False):
        raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(self))

    monkeypatch.setattr(Path, "unlink", refused)
    assert snapshot_faults(snap, manifest["files"]) == []
