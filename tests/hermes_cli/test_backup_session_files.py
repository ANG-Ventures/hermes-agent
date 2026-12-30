"""Copy-out (card t_2e27f616, design step 2 of t_8dae51a1): a quick snapshot, a full backup, an automatic backup, a
profile export and a transfer pack bring their COPY of ``state.db`` to hold what the session files it names hold
(``StoreAdmin.make_whole``). A file is left out only when the run folded it into that copy; every other file in a
shard of ``sessions/`` is carried as before. A copy that cannot be made whole is not kept, and the session and the
reason are said. The home is only read."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tarfile
import time
import zipfile
from argparse import Namespace
from contextlib import closing
from types import SimpleNamespace

import pytest

import persistence_assembly
from hermes_cli import backup, backup_restore, profile_transfer, profiles, profiles_export_scrub
from hermes_cli.backup import _write_full_zip_backup, create_quick_snapshot, restore_quick_snapshot, run_backup
from hermes_constants import get_default_hermes_root
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home, session_files_lab  # noqa: F401 -- autouse here too

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"


@pytest.fixture
def home(monkeypatch):
    """A prepared profile under ``sqlite-sessions`` holding session ``one`` with one message, closed."""
    yield from _prepared(profile_home("snapshots"), monkeypatch)


@pytest.fixture
def root(monkeypatch):
    """The same in the root home, the one a full backup archives ``state.db`` of."""
    yield from _prepared(get_default_hermes_root(), monkeypatch)


def _prepared(home, monkeypatch):
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    store, door = _opened(home)
    seed_session(store, "one", "telegram")
    seed_messages(store, "one", {"role": "user", "content": "before the heat"})
    door.prepare_session_files()
    persistence_assembly.close_all_stores()
    yield home
    persistence_assembly.close_all_stores()


def _opened(home):
    scope = persistence_assembly.profile_scope(home=home)
    return persistence_assembly.open_persistence(scope), persistence_assembly.open_profile_repair(scope, read_only=False)


def _heated(home, *texts) -> None:
    _opened(home)[1].heat_session("one")
    _written(home, *texts)


def _written(home, *texts) -> None:
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        for text in texts:
            conn.execute(INSERT, (text, text))
        conn.commit()
    persistence_assembly.close_all_stores()


def _texts(home) -> list[str]:
    with closing(sqlite3.connect(home / "state.db")) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id")]



ALL = ["before the heat", "in the file"]


def _manifest(home, snapshot) -> dict:
    return json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text(encoding="utf-8"))


def _copy_texts(db) -> tuple[list[str], list[str]]:
    """``(the messages of session one a copy holds, the sessions it says are in files)``."""
    with closing(sqlite3.connect(db)) as conn:
        return ([row[0] for row in conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id")],
                [row[0] for row in conn.execute("SELECT id FROM sessions WHERE file_state IS NOT NULL")])


def _home_as_it_is(home) -> dict[str, bytes]:
    """The home's ``state.db`` and session files by content: a copy-out only reads them."""
    persistence_assembly.close_all_stores()
    return {path.relative_to(home).as_posix(): path.read_bytes()
            for path in (home / "state.db", *sorted((home / "sessions").glob("??/*.db")))}


def _unmounted(home) -> None:
    """An unmounted volume shows an empty directory at its mount point: no shard is there."""
    (home / "sessions").rename(home / "sessions.elsewhere")
    (home / "sessions").mkdir()


def _damage_sessions_page(db) -> None:
    """Zero the root page of ``sessions``: the backup API copies it without an error, the registry column is still
    declared, and a read of the registry fails."""
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        (page,) = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = 'sessions'").fetchone()
        (size,) = conn.execute("PRAGMA page_size").fetchone()
    with open(db, "r+b") as handle:
        handle.seek((page - 1) * size)
        handle.write(bytes(size))


# ── quick snapshot ──


def test_a_snapshot_taken_while_a_session_is_in_its_file_holds_every_message_and_no_session_file(home):
    _heated(home, "in the file")
    before = _home_as_it_is(home)
    snapshot = create_quick_snapshot(hermes_home=home)
    folder, manifest = home / "state-snapshots" / snapshot, _manifest(home, snapshot)
    assert sorted(manifest["files"]) == ["config.yaml", "state.db"]
    assert manifest["failed_dbs"] == [] and manifest["session_files"] == []
    assert sorted(path.name for path in folder.iterdir()) == ["config.yaml", "manifest.json", "state.db"]
    assert _copy_texts(folder / "state.db") == (ALL, [])
    assert _home_as_it_is(home) == before and _opened(home)[1].sessions_in_files() == ["one"]


def test_a_restore_of_such_a_snapshot_by_the_restore_as_it_is_gives_every_message_back(home):
    """The snapshot is a plain one: the restore of today, and of any release before it, reads no session file."""
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    assert _texts(home) == ALL


def test_a_snapshot_whose_session_file_is_not_at_its_place_leaves_state_db_out_and_names_the_session(home, capsys):
    _heated(home, "in the file")
    earlier = create_quick_snapshot(hermes_home=home, label="earlier", keep=1)
    _unmounted(home)
    snapshot = create_quick_snapshot(hermes_home=home, label="later", keep=1)
    manifest = _manifest(home, snapshot)
    assert "state.db" not in manifest["files"] and manifest["failed_dbs"] == ["state.db"]
    assert sorted(path.name for path in (home / "state-snapshots" / snapshot).iterdir()) == ["config.yaml", "manifest.json"]
    said = capsys.readouterr().out
    assert "session 'one'" in said and "NOT captured" in said and "CRITICAL: could not snapshot DB file(s): state.db" in said
    assert (home / "state-snapshots" / earlier / "state.db").exists()  # the rotation spared the last whole one


def test_a_snapshot_of_a_state_db_whose_registry_cannot_be_read_leaves_it_out(home, capsys):
    """Ruling 1: such a copy is not one that names none. Kept, it would lack every turn that is only in a file."""
    _heated(home, "in the file")
    _damage_sessions_page(home / "state.db")
    snapshot = create_quick_snapshot(hermes_home=home)
    assert snapshot is None or "state.db" not in _manifest(home, snapshot)["files"]
    assert "NOT captured" in capsys.readouterr().out
    assert not list((home / "state-snapshots").glob("*/state.db"))


def test_a_snapshot_over_the_size_cap_copies_no_state_db_and_fetches_no_session_file(home):
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home, max_file_size=(home / "state.db").stat().st_size - 1)
    assert snapshot is None or _manifest(home, snapshot)["oversized_skipped"] == ["state.db"]
    assert not list((home / "state-snapshots").glob("**/*.db"))


def test_a_home_that_went_on_between_the_two_copies_gets_a_fresh_copy_and_three_refusals_end_it(home, capsys):
    """A.3: a session folded and heated again after ``state.db`` was copied has another heat's file at its place.
    The fold of the copy refuses it, and a fresh copy of ``state.db`` names the new heat."""
    _heated(home, "in the file")
    door = persistence_assembly.open_store_admin(home / "state.db")
    copies = []

    def copy_then_fold_and_heat(dst):
        copies.append(dst)
        done = door.backup_to(dst)
        if len(copies) == 1:
            repair = _opened(home)[1]
            assert repair.fold_session("one").status == "folded" and repair.heat_session("one").status == "heated"
            persistence_assembly.close_all_stores()
        return done

    stage = home.parent / "stage"
    stage.mkdir()
    assert backup_restore.whole_store_copy(copy_then_fold_and_heat, home / "state.db", stage / "state.db") is True
    assert len(copies) == 2 and _copy_texts(stage / "state.db") == (ALL, [])
    assert sorted(path.name for path in stage.iterdir()) == ["state.db"]
    _unmounted(home)
    copies.clear()
    assert backup_restore.whole_store_copy(door.backup_to, home / "state.db", stage / "state.db") is False
    assert list(stage.iterdir()) == [] and "session 'one'" in capsys.readouterr().out


# ── full backup, automatic backup ──


def _backup(root, tmp_path) -> tuple[bool, zipfile.ZipFile]:
    out = tmp_path / "out.zip"
    complete = run_backup(Namespace(output=str(out), quick=False, label=None, keep=0))
    return complete, zipfile.ZipFile(out)


def _member_texts(archive: zipfile.ZipFile, tmp_path) -> tuple[list[str], list[str]]:
    archive.extract("state.db", tmp_path / "read")
    return _copy_texts(tmp_path / "read" / "state.db")


def test_a_full_backup_holds_every_message_and_no_session_file(root, tmp_path):
    _heated(root, "in the file")
    notes = root / "sessions" / "ab" / "notes.db"
    with closing(sqlite3.connect(notes)) as conn:  # another program's database in a shard is not a session's file
        conn.execute("CREATE TABLE notes (x)")
        conn.commit()
    kept = root / "sessions" / ".trash" / "two.db.replaced"
    kept.write_bytes(b"set aside")
    before = _home_as_it_is(root)
    complete, archive = _backup(root, tmp_path)
    names = archive.namelist()
    assert complete and _member_texts(archive, tmp_path) == (ALL, [])
    assert session_file.path_for(root, "one").relative_to(root).as_posix() not in names
    assert "sessions/ab/notes.db" in names and "sessions/.trash/two.db.replaced" in names
    assert [name for name in names if name.endswith((".db", ".db-wal", ".db-shm")) and name.startswith("sessions/")] \
        == ["sessions/ab/notes.db"]
    assert _home_as_it_is(root) == before and not list(tmp_path.glob(".hermes-backup-*"))


@pytest.mark.parametrize("fault", ["not at its place", "registry cannot be read"])
def test_a_full_backup_that_cannot_make_state_db_whole_is_incomplete_without_it_and_says_why(root, tmp_path, capsys, fault):
    _heated(root, "in the file")
    _unmounted(root) if fault == "not at its place" else _damage_sessions_page(root / "state.db")
    complete, archive = _backup(root, tmp_path)
    said = capsys.readouterr().out
    assert complete is False and "state.db" not in archive.namelist() and "config.yaml" in archive.namelist()
    # The copy of a state.db whose registry cannot be read is refused; the file it may name is then in the archive.
    assert (_rel(root) in archive.namelist()) is (fault == "registry cannot be read")
    assert "Backup incomplete" in said and "NOT captured" in said and ("session 'one'" in said) is (fault == "not at its place")


def test_an_automatic_backup_holds_every_message_or_is_not_published(root, tmp_path):
    _heated(root, "in the file")
    out = tmp_path / "auto.zip"
    assert _write_full_zip_backup(out, root) == out
    with zipfile.ZipFile(out) as archive:
        assert _member_texts(archive, tmp_path) == (ALL, [])
        assert not [name for name in archive.namelist() if name.startswith("sessions/") and name.endswith(".db")]
    _unmounted(root)
    later = tmp_path / "later.zip"
    assert _write_full_zip_backup(later, root) is None and not later.exists() and not list(tmp_path.glob("later*"))


# ── profile export, transfer pack ──


def _tar_state(archive_path, member: str, tmp_path) -> tuple[list[str], tuple[list[str], list[str]]]:
    with tarfile.open(archive_path) as archive:
        names = archive.getnames()
        archive.extract(member, tmp_path / "read", filter="data")
    return names, _copy_texts(tmp_path / "read" / member)


def test_a_profile_export_holds_every_message_and_no_session_file(home, tmp_path):
    _heated(home, "in the file")
    before = _home_as_it_is(home)
    archive = profiles.export_profile("snapshots", str(tmp_path / "export"))
    names, texts = _tar_state(archive, "snapshots/state.db", tmp_path)
    assert texts == (ALL, []) and not [name for name in names if "/sessions/" in name and ".db" in name]
    assert _home_as_it_is(home) == before
    _unmounted(home)
    with pytest.raises(ValueError, match="refusing export"):
        profiles.export_profile("snapshots", str(tmp_path / "refused"))
    assert not list(tmp_path.glob("refused*"))


def test_an_export_of_the_default_profile_carries_the_session_file_as_before(root, tmp_path):
    """It carries ``sessions/`` and no ``state.db``, so nothing is folded and the file is the only copy it can
    hold of the session's turns."""
    _heated(root, "in the file")
    (root / "sessions" / "transcript.json").write_text("{}", encoding="utf-8")
    with tarfile.open(profiles.export_profile("default", str(tmp_path / "export"))) as archive:
        names = archive.getnames()
        archive.extract(f"default/{_rel(root)}", tmp_path / "carried", filter="data")
    assert "default/sessions/transcript.json" in names and "default/state.db" not in names
    assert _file_texts(tmp_path / "carried" / "default") == ALL


def test_a_transfer_pack_holds_every_message_and_no_session_file(home, tmp_path):
    _heated(home, "in the file")
    staged = tmp_path / "staged"
    profile_transfer.stage_profile("snapshots", staged)
    assert _copy_texts(staged / "state.db") == (ALL, [])
    assert not list((staged / "sessions").glob("??/*")) if (staged / "sessions").exists() else True
    _unmounted(home)
    with pytest.raises(OSError, match="consistent copy"):
        profile_transfer.stage_profile("snapshots", tmp_path / "refused")


# ── a session's file state.db does not name is carried; a raw copy of state.db is not trusted to name one ──


def _left_unnamed(home) -> str:
    """A restore of a snapshot from before a heat leaves the file in its shard, named by no registry, with the only
    copy of the turns since. Where it lies, relative to the home."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "only in the file")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    assert _opened(home)[1].sessions_in_files() == [] and _texts(home) == ["before the heat"]
    persistence_assembly.close_all_stores()
    return _rel(home)


def test_a_full_backup_carries_a_session_file_state_db_does_not_name(root, tmp_path):
    """Prism 55949a8794e9, 80d357ccadec, c1a1e7db7e1f: left out, its turns were in no copy at all."""
    rel = _left_unnamed(root)
    complete, archive = _backup(root, tmp_path)
    assert complete and rel in archive.namelist() and _member_texts(archive, tmp_path) == (["before the heat"], [])
    archive.extract(rel, tmp_path / "carried")
    assert _file_texts(tmp_path / "carried") == ["before the heat", "only in the file"]


def test_an_export_and_a_pack_carry_a_session_file_state_db_does_not_name(home, tmp_path):
    rel = _left_unnamed(home)
    with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
        archive.extract(f"snapshots/{rel}", tmp_path / "carried", filter="data")
    assert _file_texts(tmp_path / "carried" / "snapshots") == ["before the heat", "only in the file"]
    profile_transfer.stage_profile("snapshots", tmp_path / "staged")
    assert _file_texts(tmp_path / "staged") == ["before the heat", "only in the file"]


def test_an_export_whose_raw_copy_of_state_db_lacks_the_commit_that_names_a_file_carries_the_file(home, tmp_path, monkeypatch):
    """Prism 6be43703c1e9: a raw copy of a store in use can open without the registry commit (its WAL was
    checkpointed between the two file copies). It names none, so nothing is folded, and the file is carried."""
    before_the_heat = (home / "state.db").read_bytes()
    _heated(home, "in the file")
    def torn(src, dst, **kwargs):
        shutil.copytree(src, dst, **kwargs)
        for side in ("-wal", "-shm"):
            (dst / f"state.db{side}").unlink(missing_ok=True)
        (dst / "state.db").write_bytes(before_the_heat)

    monkeypatch.setattr(profiles_export_scrub, "shutil", SimpleNamespace(copytree=torn))
    with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
        archive.extract(f"snapshots/{_rel(home)}", tmp_path / "carried", filter="data")
    assert _file_texts(tmp_path / "carried" / "snapshots") == ALL


def _linked(home) -> None:
    """``state.db`` as a link to the store: a full backup and an export archive no copy of the store through it."""
    _heated(home, "in the file")
    (home / "state.db").rename(home / "chat-store.db")
    (home / "state.db").symlink_to("chat-store.db")


def test_an_export_of_a_linked_state_db_carries_the_session_file_it_names(home, tmp_path):
    """Prism 9fc2cbd6d12b: the link was archived, the file it names was left out, and nothing was folded."""
    _linked(home)
    with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
        archive.extract(f"snapshots/{_rel(home)}", tmp_path / "carried", filter="data")
    assert _file_texts(tmp_path / "carried" / "snapshots") == ALL


def test_a_full_backup_of_a_linked_state_db_carries_the_session_file_it_names(root, tmp_path):
    """Prism 80d357ccadec: a full backup archives no link, so no copy of ``state.db`` was there to fold the file
    into, and the file was left out: its turns were in no copy at all."""
    _linked(root)
    _complete, archive = _backup(root, tmp_path)
    assert "state.db" not in archive.namelist()
    archive.extract(_rel(root), tmp_path / "carried")
    assert _file_texts(tmp_path / "carried") == ALL


# ── the home is changed between two steps of a run (reader F2, Prism 6e85d86f77a3) ──


def test_a_full_backup_with_a_restore_between_its_scan_and_its_copy_of_state_db_holds_the_turns(root, tmp_path, monkeypatch):
    """The scan saw a file ``state.db`` named and left it out; the restore then put back a ``state.db`` that does
    not name it; the copy named none and was kept as whole: a complete archive without the session's turns."""
    snapshot = create_quick_snapshot(hermes_home=root)
    _heated(root, "acknowledged after the snapshot")
    scan = backup._iter_backup_files

    def scan_then_restore(*args, **kwargs):
        listed = list(scan(*args, **kwargs))
        assert restore_quick_snapshot(snapshot, hermes_home=root) is True
        persistence_assembly.close_all_stores()
        return iter(listed)

    monkeypatch.setattr(backup, "_iter_backup_files", scan_then_restore)
    complete, archive = _backup(root, tmp_path)
    assert complete and _member_texts(archive, tmp_path) == (["before the heat"], [])
    archive.extract(_rel(root), tmp_path / "carried")
    assert _file_texts(tmp_path / "carried") == ["before the heat", "acknowledged after the snapshot"]


def test_an_export_with_a_restore_between_its_copy_of_the_tree_and_its_copy_of_state_db_holds_the_turns(home, tmp_path, monkeypatch):
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "acknowledged after the snapshot")

    def copy_then_restore(src, dst, **kwargs):
        shutil.copytree(src, dst, **kwargs)
        assert restore_quick_snapshot(snapshot, hermes_home=home) is True
        persistence_assembly.close_all_stores()

    monkeypatch.setattr(profiles_export_scrub, "shutil", SimpleNamespace(
        copytree=copy_then_restore, move=shutil.move, rmtree=shutil.rmtree))
    with tarfile.open(profiles.export_profile("snapshots", str(tmp_path / "export"))) as archive:
        archive.extractall(tmp_path / "read", filter="data")
    assert _copy_texts(tmp_path / "read" / "snapshots" / "state.db") == (["before the heat"], [])
    assert _file_texts(tmp_path / "read" / "snapshots") == ["before the heat", "acknowledged after the snapshot"]


def test_a_quick_snapshot_carries_a_session_file_state_db_does_not_name(home):
    """Reader F4: after a restore the file is the only copy of the turns since, and the snapshot left it out
    without a word."""
    rel = _left_unnamed(home)
    snapshot = create_quick_snapshot(hermes_home=home)
    folder, manifest = home / "state-snapshots" / snapshot, _manifest(home, snapshot)
    assert rel in manifest["files"] and manifest["failed_dbs"] == [] and manifest["session_files"] == []
    assert _copy_texts(folder / "state.db") == (["before the heat"], [])
    assert _file_texts(folder) == ["before the heat", "only in the file"]


# ── a home with no session file: nothing but the read of the copy ──


def test_a_home_with_no_session_file_is_copied_as_before(home, tmp_path, monkeypatch):
    """The copy is asked once which sessions it names. No session door is opened, no file is fetched and nothing is
    left beside the copy."""
    monkeypatch.setattr(backup_restore, "_session_door", lambda home: pytest.fail("a session door was opened"))
    snapshot = create_quick_snapshot(hermes_home=home)
    folder = home / "state-snapshots" / snapshot
    assert sorted(path.name for path in folder.iterdir()) == ["config.yaml", "manifest.json", "state.db"]
    assert _copy_texts(folder / "state.db") == (["before the heat"], [])
    archive = profiles.export_profile("snapshots", str(tmp_path / "export"))
    assert _tar_state(archive, "snapshots/state.db", tmp_path)[1] == (["before the heat"], [])


def _plain(monkeypatch, plain=None):
    """A home that was never prepared for session files, with one message, closed: every real agent's."""
    plain = plain or profile_home("plain")
    (plain / "config.yaml").write_text("model: {default: x/y}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(plain))
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=plain))
    seed_session(store, "one", "telegram")
    seed_messages(store, "one", {"role": "user", "content": "plain"})
    persistence_assembly.close_all_stores()
    return plain


def _another_programs_database(home) -> str:
    (home / "sessions" / "ab").mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(home / "sessions" / "ab" / "notes.db")) as conn:
        conn.execute("CREATE TABLE notes (x)")
        conn.execute("INSERT INTO notes VALUES ('kept')")
        conn.commit()
    return "sessions/ab/notes.db"


def test_an_export_of_a_store_with_a_rollback_journal_to_play_back_is_written_as_before(monkeypatch, tmp_path):
    """Reader F1: a store in rollback-journal mode whose gateway is inside a write is copied with its journal. The
    copy cannot be read on a read-only connection, which is no word about session files: the export was refused."""
    plain = _plain(monkeypatch)
    with closing(sqlite3.connect(plain / "state.db", isolation_level=None)) as writer:
        assert writer.execute("PRAGMA journal_mode = DELETE").fetchone() == ("delete",)
        writer.execute("PRAGMA cache_size = 1")
        writer.execute("BEGIN IMMEDIATE")
        writer.executemany(INSERT, [("x" * 4000, f"spill-{n}") for n in range(200)])  # past the cache: into the file
        assert (plain / "state.db-journal").stat().st_size > 0
        archive = profiles.export_profile("plain", str(tmp_path / "export"))
        writer.execute("ROLLBACK")
    with tarfile.open(archive) as members:
        assert {"plain/state.db", "plain/state.db-journal"} <= set(members.getnames())


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root writes into a folder of mode 0555")
def test_an_export_of_a_profile_folder_that_takes_no_new_file_is_written_as_before(monkeypatch, tmp_path):
    """Reader F6: the staged copy has the folder's mode, so SQLite can make no ``-shm`` beside the staged
    ``state.db`` and cannot read it; the export failed with Permission denied."""
    plain = _plain(monkeypatch)
    plain.chmod(0o555)
    try:
        archive = profiles.export_profile("plain", str(tmp_path / "export"))
    finally:
        plain.chmod(0o755)
    with tarfile.open(archive) as members:
        assert "plain/state.db" in members.getnames()


def test_a_quick_snapshot_carries_another_programs_database_in_a_shard(monkeypatch):
    plain = _plain(monkeypatch)
    rel = _another_programs_database(plain)
    snapshot = create_quick_snapshot(hermes_home=plain)
    assert rel in _manifest(plain, snapshot)["files"]
    with closing(sqlite3.connect(plain / "state-snapshots" / snapshot / rel)) as conn:
        assert conn.execute("SELECT x FROM notes").fetchall() == [("kept",)]


@pytest.mark.parametrize("command", ["backup", "export"])
def test_a_home_set_to_an_unknown_provider_with_a_database_in_a_shard_is_copied_as_before(monkeypatch, tmp_path, command):
    """The database in the shard had the home's session door opened, which reads ``persistence.provider``: the
    unknown one raised out of the backup, and the export was refused."""
    plain = _plain(monkeypatch, get_default_hermes_root() if command == "backup" else None)
    rel = _another_programs_database(plain)
    (plain / "config.yaml").write_text("persistence:\n  provider: no-such-provider\n", encoding="utf-8")
    if command == "backup":
        _complete, archive = _backup(plain, tmp_path)
        assert rel in archive.namelist()
    else:
        with tarfile.open(profiles.export_profile("plain", str(tmp_path / "export"))) as members:
            assert {f"plain/{rel}", "plain/state.db"} <= set(members.getnames())


def test_a_snapshot_whose_copy_of_state_db_no_restore_could_read_is_not_a_capture_and_rotates_nothing_out(monkeypatch, capsys):
    """Prism 0cba5aa93fe0, 259ad0e198fa, ba0270e07a91, 8858008b1fc4, 8f8a7a70884c: the backup API copies damaged
    pages without an error. With no registry to fold, the copy was kept as a capture, and a rotation that keeps one
    snapshot deleted the last readable one. No session file is involved: the store was never prepared for them."""
    plain = profile_home("plain")
    (plain / "config.yaml").write_text("model: {default: x/y}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(plain))
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=plain))
    seed_session(store, "one", "telegram")
    seed_messages(store, "one", {"role": "user", "content": "before the damage"})
    persistence_assembly.close_all_stores()
    with closing(sqlite3.connect(plain / "state.db")) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    readable = create_quick_snapshot(label="pre-update", keep=1, hermes_home=plain)
    assert _manifest(plain, readable)["failed_dbs"] == []
    persistence_assembly.close_all_stores()
    damaged = bytearray((plain / "state.db").read_bytes())
    middle = len(damaged) // 2 // 4096 * 4096
    damaged[middle:middle + 8192] = b"\xff" * 8192
    (plain / "state.db").write_bytes(damaged)
    capsys.readouterr()
    snapshot = create_quick_snapshot(label="pre-update", keep=1, hermes_home=plain)
    manifest, said = _manifest(plain, snapshot), capsys.readouterr().out
    assert "state.db" not in manifest["files"] and manifest["failed_dbs"] == ["state.db"]
    assert "SQLite safe copy FAILED for state.db" in said and "CRITICAL" in said
    assert not list((plain / "state-snapshots" / snapshot).glob("state.db*"))
    with closing(sqlite3.connect(plain / "state-snapshots" / readable / "state.db")) as conn:
        assert conn.execute("SELECT content FROM messages").fetchall() == [("before the damage",)]


def test_a_restore_of_a_snapshot_from_before_a_heat_does_not_cost_the_turns_since(home):
    """Reader F1, with the product's own snapshot and restore: the restored ``state.db`` no longer named the file,
    and the next two maintenance passes trashed and deleted it."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "since the heat 0", "since the heat 1")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    _store, door = _opened(home)
    assert door.sessions_in_files() == [] and _texts(home) == ["before the heat"]
    path = session_file.path_for(home, "one")
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(path, (old, old))
    for days in (2, 4):
        assert door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0, "kept": 1}
    assert path.exists() and door.heat_session("one").status == "adopted" and door.fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "since the heat 0", "since the heat 1"]


def _file_texts(home) -> list[str]:
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id")]


def _rel(home) -> str:
    return session_file.path_for(home, "one").relative_to(home).as_posix()


def test_a_restore_does_not_put_the_file_a_fold_left_over_the_file_of_a_later_heat(home):
    """Prism 759a722f1945, f1991f975e36: a snapshot taken after a fold carries the file the fold left, which its
    ``state.db`` does not name. Restored by path, it took the place of the file a later heat made, and the turns
    only that file held were gone."""
    _heated(home, "first heat")
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "only in the file of the second heat")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    assert _texts(home) == ["before the heat", "first heat"]
    assert _file_texts(home) == ["before the heat", "first heat", "only in the file of the second heat"]
    _store, door = _opened(home)
    assert door.heat_session("one").status == "adopted" and door.fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "first heat", "only in the file of the second heat"]
