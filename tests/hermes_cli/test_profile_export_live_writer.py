"""A profile export beside a running writer holds a readable ``state.db`` with every turn committed before it began.

The export used to copy ``state.db`` and its sidecars as raw files. A second process that commits or checkpoints
between two of those reads leaves a copy that is short of committed turns or fails SQLite's integrity check, and
the export still exited 0. Every database now goes into the staged tree through SQLite's backup API and is checked
before the archive is written. The writer here is a real second process with its own connection.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import types
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from tests.fixtures.storage_seed import seed_messages, seed_session
from hermes_cli import profiles_export_scrub
from hermes_cli.profiles import export_profile

pytestmark = pytest.mark.platforms("posix")  # not run on Windows: its file locks differ, and no lane here has them

_INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"

# Commits every few milliseconds, in the journal mode named by argv[2]; prints one line per commit it was acknowledged.
_WRITER = f"""
import sqlite3, sys, time
db = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=5)
db.execute('PRAGMA cache_size=2')
if sys.argv[2] == 'delete':
    db.execute('PRAGMA journal_mode=delete')
print('go', flush=True)
n = 0
while True:
    n += 1
    try:
        db.execute('BEGIN IMMEDIATE')
        for i in range(1 if n % 3 else 30):
            db.execute({_INSERT!r}, (f'L{{n}}.{{i}}' + 'z' * 1500, f'L{{n}}.{{i}}'))
        db.execute('COMMIT')
        print(n, flush=True)
    except sqlite3.Error:
        if db.in_transaction:
            db.execute('ROLLBACK')
    time.sleep(0.004)
"""

# Holds three committed turns in the WAL, as a gateway with the store open does, and checkpoints when told to.
_CHECKPOINTER = f"""
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute('PRAGMA wal_autocheckpoint=0')
for text in ('BEFORE-1', 'BEFORE-2', 'BEFORE-3'):
    db.execute({_INSERT!r}, (text, text))
print('ok', flush=True)
for _ in sys.stdin:
    db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchall()
    print('done', flush=True)
"""


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """A named profile ``coder`` whose ``state.db`` holds one session, made through the storage interface."""
    profile_dir = tmp_path / "profiles" / "coder"
    profile_dir.mkdir(parents=True)
    (profile_dir / "config.yaml").write_text("model:\n  default: m\n")
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=profile_dir))
    seed_session(store, "one", "telegram")
    seed_messages(store, "one", {"role": "user", "content": "one#0"})
    persistence_assembly.close_all_stores()
    monkeypatch.setattr("hermes_cli.profiles._get_profiles_root", lambda: tmp_path / "profiles")
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda name: profile_dir)
    monkeypatch.setattr("hermes_cli.profiles.validate_profile_name", lambda name: None)
    return profile_dir


def _archived_state(archive: Path, into: Path) -> tuple[str, set[str]]:
    """(integrity check answer, message texts) of the ``state.db`` in *archive*."""
    shutil.rmtree(into, ignore_errors=True)
    with tarfile.open(archive) as tar:
        tar.extractall(into, filter="fully_trusted")
    with closing(sqlite3.connect(into / "coder" / "state.db")) as db:
        check = db.execute("PRAGMA integrity_check(1)").fetchone()[0]
        return check, {text.rstrip("z") for (text,) in db.execute("SELECT content FROM messages")}


@pytest.mark.parametrize("journal_mode", ["delete", "wal"])
def test_export_beside_a_committing_writer_is_readable_and_complete(profile, tmp_path, journal_mode):
    writer = subprocess.Popen([sys.executable, "-c", _WRITER, str(profile / "state.db"), journal_mode],
                              stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
    acknowledged: list[int] = []
    try:
        assert writer.stdout is not None and writer.stdout.readline().strip() == "go"
        reader = threading.Thread(target=lambda: acknowledged.extend(int(line) for line in writer.stdout), daemon=True)
        reader.start()
        written = 0
        for run in range(10):
            before = {f"L{n}.{i}" for n in list(acknowledged) for i in range(1 if n % 3 else 30)}
            try:
                archive = export_profile("coder", str(tmp_path / f"export-{run}.tar.gz"))
            except ValueError as refused:  # said, and nothing written: never a torn archive
                assert "state.db" in str(refused)
                assert not (tmp_path / f"export-{run}.tar.gz").exists()
                continue
            written += 1
            check, texts = _archived_state(archive, tmp_path / "out")
            assert check == "ok", f"run {run}: the archived state.db fails the integrity check: {check}"
            assert not before - texts, f"run {run}: {len(before - texts)} acknowledged turn(s) are not in the archive"
        assert written, "every export was refused: nothing was shown about what an archive holds"
    finally:
        writer.kill()
        writer.wait()


def test_checkpoint_during_the_export_loses_no_committed_turn(profile, tmp_path, monkeypatch):
    """Three turns are committed and still in the WAL when the export starts; the other process moves them into the
    main file at the worst moment for a raw copy: after ``state.db`` was read, before its ``-wal`` is."""
    gateway = subprocess.Popen([sys.executable, "-c", _CHECKPOINTER, str(profile / "state.db")],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    checkpoints = []

    def checkpoint() -> None:
        if not checkpoints:
            gateway.stdin.write("now\n")
            gateway.stdin.flush()
            checkpoints.append(gateway.stdout.readline().strip())

    real_copytree = shutil.copytree
    held_back = []  # the -wal, when the folder lists it first: read after the main file, as the torn order needs

    def copytree_main_file_first(source, target, **kwargs):
        copy_one = kwargs.pop("copy_function", shutil.copy2)

        def copy_file(file, to, **more):
            if Path(file) == profile / "state.db-wal" and not checkpoints:
                held_back.append((file, to))
                return to
            made = copy_one(file, to, **more)
            if Path(file) == profile / "state.db":
                checkpoint()
                for late_file, late_to in held_back:
                    copy_one(late_file, late_to, **more)
            return made

        made = real_copytree(source, target, copy_function=copy_file, **kwargs)
        checkpoint()
        return made

    # Its own namespace: shutil.copytree calls itself by its module name for every folder below.
    monkeypatch.setattr(profiles_export_scrub, "shutil", types.SimpleNamespace(
        **{**vars(shutil), "copytree": copytree_main_file_first}))
    try:
        assert gateway.stdout.readline().strip() == "ok"
        archive = export_profile("coder", str(tmp_path / "export.tar.gz"))
    finally:
        gateway.stdin.close()
        gateway.wait()
    assert checkpoints == ["done"]
    check, texts = _archived_state(archive, tmp_path / "out")
    assert check == "ok"
    assert {"one#0", "BEFORE-1", "BEFORE-2", "BEFORE-3"} <= texts


def test_export_names_a_database_whose_copy_is_not_sound_and_writes_no_archive(profile, tmp_path):
    notes = profile / "workspace" / "notes.sqlite"
    notes.parent.mkdir()
    with closing(sqlite3.connect(notes)) as db:
        db.execute("CREATE TABLE note (body TEXT)")
        db.executemany("INSERT INTO note VALUES (?)", [("n" * 900,)] * 200)
        db.commit()
    damaged = bytearray(notes.read_bytes())
    damaged[4096:12288] = b"\xff" * 8192  # two whole pages of the table, past the header and schema
    notes.write_bytes(damaged)

    with pytest.raises(ValueError, match="notes.sqlite"):
        export_profile("coder", str(tmp_path / "export.tar.gz"))
    assert not (tmp_path / "export.tar.gz").exists()


def test_export_in_the_process_that_has_the_store_open_takes_its_wal_and_shm_as_part_of_it(profile, tmp_path):
    """Prism b71214d119e9, df503a3a21fb: with the store open here (``/export``, the dashboard) its ``-wal`` and
    ``-shm`` count as held too. They are that database's, not databases: the export copied them as such and refused."""
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=profile))
    try:
        seed_messages(store, "one", {"role": "user", "content": "in the wal"})
        assert (profile / "state.db-shm").is_file() and (profile / "state.db-wal").is_file()
        archive = export_profile("coder", str(tmp_path / "export.tar.gz"))
    finally:
        persistence_assembly.close_all_stores()
    with tarfile.open(archive) as tar:
        names = tar.getnames()
    assert "coder/state.db" in names and not [n for n in names if n.endswith(("-wal", "-shm", "-journal"))]
    check, texts = _archived_state(archive, tmp_path / "out")
    assert check == "ok" and {"one#0", "in the wal"} <= texts


def test_export_refuses_a_store_whose_header_is_damaged(profile, tmp_path):
    """Prism aab2f4727533: without SQLite's header the store was no database to the export, and went in as a file."""
    assert not (profile / "state.db-wal").exists()
    with open(profile / "state.db", "r+b") as raw:
        raw.write(b"\0" * 16)

    with pytest.raises(ValueError, match="state.db"):
        export_profile("coder", str(tmp_path / "export.tar.gz"))
    assert not (tmp_path / "export.tar.gz").exists()


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root writes into a folder of mode 0555")
def test_export_refuses_a_store_in_a_write_that_leaves_no_journal_in_a_folder_that_takes_no_file(profile, tmp_path):
    """Prism 9d4f68b10957: a writer with its journal in memory spills uncommitted pages into the main file and has
    no ``-journal`` to show for it; the raw copy kept for a folder that takes no ``-shm`` took those pages."""
    with closing(sqlite3.connect(profile / "state.db", isolation_level=None)) as writer:
        assert writer.execute("PRAGMA journal_mode = MEMORY").fetchone() == ("memory",)
        writer.execute("PRAGMA cache_size = 2")
        writer.execute("BEGIN EXCLUSIVE")
        writer.executemany(_INSERT, [("never committed" + "x" * 4000, f"spill-{n}") for n in range(200)])
        assert not (profile / "state.db-journal").exists()
        profile.chmod(0o555)
        try:
            with pytest.raises(ValueError, match="state.db: no consistent copy"):
                export_profile("coder", str(tmp_path / "export.tar.gz"))
            assert not (tmp_path / "export.tar.gz").exists()
            writer.execute("ROLLBACK")
            archive = export_profile("coder", str(tmp_path / "export.tar.gz"))
        finally:
            profile.chmod(0o755)
    check, texts = _archived_state(archive, tmp_path / "out")
    assert check == "ok" and texts == {"one#0"}


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root writes into a folder of mode 0555")
def test_export_of_a_store_in_a_folder_that_takes_no_file_keeps_the_stores_mode(profile, tmp_path):
    """Prism cc856f66f2ea: the raw copy kept for a WAL store in a folder that takes no ``-shm`` was made with the
    process's umask, so a ``state.db`` of mode 0600 was archived, and then imported, as 0644."""
    (profile / "state.db").chmod(0o600)
    profile.chmod(0o555)
    before = os.umask(0o022)
    try:
        archive = export_profile("coder", str(tmp_path / "export.tar.gz"))
    finally:
        os.umask(before)
        profile.chmod(0o755)
    with tarfile.open(archive) as tar:
        assert tar.getmember("coder/state.db").mode & 0o777 == 0o600


def test_export_keeps_a_folder_that_only_has_the_name_of_a_sidecar(profile, tmp_path):
    """Prism 3b1360c9bd89: a folder named as a database's ``-shm`` is the user's folder; it was left out whole."""
    notes = profile / "workspace" / "notes.sqlite"
    (profile / "workspace" / "notes.sqlite-shm").mkdir(parents=True)
    (profile / "workspace" / "notes.sqlite-shm" / "keep.txt").write_text("mine")
    with closing(sqlite3.connect(notes)) as db:
        db.execute("CREATE TABLE note (body TEXT)")
        db.commit()

    with tarfile.open(export_profile("coder", str(tmp_path / "export.tar.gz"))) as tar:
        names = tar.getnames()
    assert {"coder/workspace/notes.sqlite", "coder/workspace/notes.sqlite-shm/keep.txt"} <= set(names)
