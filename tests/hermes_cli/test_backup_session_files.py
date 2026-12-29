"""A quick snapshot takes each session's own SQLite file with ``state.db`` (card t_9efd679a, reader F1b): while a
session is in its file, ``state.db`` lacks every turn since it went there."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
import types
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from hermes_cli.backup import create_quick_snapshot, restore_quick_snapshot
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"


@pytest.fixture
def home(monkeypatch):
    """A prepared profile under ``sqlite-sessions`` holding session ``one`` with one message, closed."""
    home = profile_home("snapshots")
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


def test_a_snapshot_taken_while_a_session_is_in_its_file_carries_the_file_and_a_restore_puts_it_back(home):
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home)
    rel = session_file.path_for(home, "one").relative_to(home).as_posix()
    manifest = json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert rel in manifest["files"] and manifest["failed_dbs"] == []
    _written(home, "after the snapshot")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    assert not list((home / "sessions").glob("??/gateway.lock"))
    _store, door = _opened(home)
    assert door.sessions_in_files() == ["one"] and door.fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "in the file"]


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


def test_a_snapshot_that_leaves_state_db_out_leaves_the_session_files_out(home, capsys):
    """Prism eabef8ee2ed1: the pre-update snapshot skips a ``state.db`` over its size cap and still took the small
    session files; restored, each took the place of the only copy of the turns written since."""
    _heated(home, "in the file")
    cap = (home / "state.db").stat().st_size - 1
    assert session_file.path_for(home, "one").stat().st_size <= cap
    snapshot = create_quick_snapshot(hermes_home=home, max_file_size=cap)
    manifest = json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "state.db" not in manifest["files"] and _rel(home) not in manifest["files"]
    assert "1 session file(s) NOT captured" in capsys.readouterr().out


def test_a_snapshot_that_leaves_a_session_file_out_leaves_state_db_out(home, capsys):
    """Prism 2da717a58633: a session file over the size cap was skipped and the ``state.db`` that names it was
    taken; restored after a fold and a sweep, the registry named a file that was not there."""
    _heated(home, "in the file " * 200_000)
    cap = session_file.path_for(home, "one").stat().st_size - 1
    assert (home / "state.db").stat().st_size <= cap
    snapshot = create_quick_snapshot(hermes_home=home, max_file_size=cap)
    manifest = json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "state.db" not in manifest["files"] and _rel(home) not in manifest["files"]
    assert manifest["failed_dbs"] == ["state.db"] and manifest["oversized_skipped"] == [_rel(home)]
    assert not (home / "state-snapshots" / snapshot / "state.db").exists()
    assert "state.db and the session files NOT captured" in capsys.readouterr().out


def test_a_restore_puts_back_a_kept_file_where_no_file_is(home):
    """Prism 41b410af18db: after a restore from before a heat the session's file is one ``state.db`` does not
    name, and it holds the only copy of the turns since. A later snapshot took it, and its restore left it out."""
    before = create_quick_snapshot(hermes_home=home, label="before")
    _heated(home, "only in the file")
    assert restore_quick_snapshot(before, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    later = create_quick_snapshot(hermes_home=home, label="later")
    path = session_file.path_for(home, "one")
    for side in ("", "-wal", "-shm"):
        path.with_name(path.name + side).unlink(missing_ok=True)
    assert restore_quick_snapshot(later, hermes_home=home) is True
    assert _file_texts(home) == ["before the heat", "only in the file"]
    _store, door = _opened(home)
    assert door.heat_session("one").status == "adopted" and door.fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "only in the file"]


def test_a_restore_that_does_not_restore_state_db_leaves_the_live_session_files(home):
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home)
    path = home / "state-snapshots" / snapshot / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["files"]["state.db"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    _written(home, "after the snapshot")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _file_texts(home) == ["before the heat", "in the file", "after the snapshot"]


def test_a_restore_is_refused_before_it_changes_a_file_when_a_session_file_is_not_in_the_snapshot(home):
    """Prism 170772556c6b: the restore went on without the file, put back a ``state.db`` that names it, and
    answered True."""
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home)
    (home / "state-snapshots" / snapshot / _rel(home)).unlink()
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _texts(home) == ["before the heat", "in the file"] and _opened(home)[1].sessions_in_files() == []


def test_a_session_file_path_that_is_a_link_is_not_snapshotted_and_not_restored_through(home):
    """Prism df3bc6bf4bbf: a session file is restored under this home's reservation alone, so its place must not
    lead to a database with a home of its own."""
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home)
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    with closing(sqlite3.connect(other / "state.db")) as conn:
        conn.execute("CREATE TABLE theirs (x)")
        conn.commit()
    theirs = (other / "state.db").read_bytes()
    path = session_file.path_for(home, "one")
    for side in ("", "-wal", "-shm"):
        path.with_name(path.name + side).unlink(missing_ok=True)
    path.symlink_to(other / "state.db")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert (other / "state.db").read_bytes() == theirs
    later = create_quick_snapshot(hermes_home=home)
    manifest = json.loads((home / "state-snapshots" / later / "manifest.json").read_text(encoding="utf-8"))
    assert _rel(home) not in manifest["files"]


def _manifest(home, snapshot) -> dict:
    return json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text(encoding="utf-8"))


def _heat_of(path) -> tuple:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT first_id, heat FROM session_file_block").fetchone()


def test_the_manifest_carries_the_registry_state_db_holds(home):
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home)
    block, heat = _heat_of(session_file.path_for(home, "one"))
    staged = home / "state-snapshots" / snapshot
    assert heat is not None and _manifest(home, snapshot)["session_files"] == [{
        "session_id": "one", "generation": block, "heat": heat, "path": _rel(home),
        "size": (staged / _rel(home)).stat().st_size}]
    assert sorted(path.name for path in staged.rglob("*.db-*")) == []


def test_a_session_file_whose_copy_fails_takes_state_db_out_of_the_snapshot(home, monkeypatch, capsys):
    """Prism 1d369376d5fe: a copy that raised was logged and not counted, so the snapshot kept a ``state.db``
    that names a file it does not hold; restored after a fold and a sweep, the registry named a file that was not
    there."""
    from hermes_cli import backup

    _heated(home, "in the file")
    copy = backup._snapshot_db

    def denied(src, dst):
        if src.name == "one.db":
            raise PermissionError(13, "Permission denied", str(src))
        return copy(src, dst)

    monkeypatch.setattr(backup, "_snapshot_db", denied)
    snapshot = create_quick_snapshot(hermes_home=home)
    manifest = _manifest(home, snapshot)
    assert "state.db" not in manifest["files"] and manifest["failed_dbs"] == ["state.db"] and manifest["session_files"] == []
    assert not (home / "state-snapshots" / snapshot / "state.db").exists()
    assert "session one is in a file of its own that is not in the snapshot" in capsys.readouterr().out


def test_a_session_file_that_is_not_there_takes_state_db_out_of_the_snapshot(home, capsys):
    """Prism 5ba707ffbb26: a file ``state.db`` names that was not at its path when the snapshot was taken was in
    neither list of missed files, so the snapshot kept that ``state.db`` and a restore put it back over a folded,
    complete transcript."""
    _heated(home, "in the file")
    path = session_file.path_for(home, "one")
    path.rename(path.with_suffix(".aside"))
    snapshot = create_quick_snapshot(hermes_home=home)
    path.with_suffix(".aside").rename(path)
    manifest = _manifest(home, snapshot)
    assert "state.db" not in manifest["files"] and manifest["failed_dbs"] == ["state.db"]
    assert "session one is in a file of its own that is not in the snapshot" in capsys.readouterr().out
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    restore_quick_snapshot(snapshot, hermes_home=home)
    assert _texts(home) == ["before the heat", "in the file"] and _opened(home)[1].sessions_in_files() == []


def test_a_restore_moves_the_file_of_a_later_heat_aside_before_it_puts_an_earlier_one_back(home, capsys):
    """Prism 759a722f1945, round 3: the snapshot names the session's file, of its first heat, and the file at
    that path is the second heat's, with turns no ``state.db`` has. The restore wrote over it in place."""
    _heated(home, "first heat")
    snapshot = create_quick_snapshot(hermes_home=home)
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    _heated(home, "only in the file of the second heat")
    second = _heat_of(session_file.path_for(home, "one"))
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    assert "was the file of another heat" in capsys.readouterr().out
    assert _file_texts(home) == ["before the heat", "first heat"]
    kept = [path for path in (home / "sessions" / ".trash").iterdir() if path.name.endswith(".replaced")]
    assert len(kept) == 1 and _heat_of(kept[0]) == second
    with closing(sqlite3.connect(kept[0])) as conn:
        assert [row[0] for row in conn.execute("SELECT content FROM messages ORDER BY id")] == [
            "before the heat", "first heat", "only in the file of the second heat"]
    _store, door = _opened(home)
    door.sweep_session_files(now=time.time() + 40 * session_file.TRASH_KEEP_S)
    assert kept[0].exists() and door.fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "first heat"]


def test_a_restore_is_refused_before_it_changes_a_file_when_the_snapshot_holds_another_heats_file(home):
    """The restore's own check of the manifest against the files in the snapshot: a file of another heat at a
    named path (a snapshot assembled by hand, or damaged) is not put back under a ``state.db`` that names the
    first."""
    _heated(home, "first heat")
    snapshot = create_quick_snapshot(hermes_home=home)
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    _heated(home, "second heat")
    later = create_quick_snapshot(hermes_home=home)
    staged = home / "state-snapshots"
    (staged / snapshot / _rel(home)).write_bytes((staged / later / _rel(home)).read_bytes())
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _file_texts(home) == ["before the heat", "first heat", "second heat"]
    assert _texts(home) == ["before the heat", "first heat"] and _opened(home)[1].sessions_in_files() == ["one"]


def test_a_snapshot_whose_manifest_has_no_registry_is_asked_through_its_state_db(home):
    """A snapshot taken before the manifest carried ``session_files``: one that is whole restores, and one whose
    ``state.db`` names a file it never took (the release before this one copied no session file) is refused
    before any file changes."""
    _heated(home, "in the file")
    snapshot = create_quick_snapshot(hermes_home=home)
    path = home / "state-snapshots" / snapshot / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["session_files"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    _written(home, "after the snapshot")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    assert _file_texts(home) == ["before the heat", "in the file"]
    del manifest["files"][_rel(home)]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    (home / "state-snapshots" / snapshot / _rel(home)).unlink()
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _texts(home) == ["before the heat", "in the file"] and _opened(home)[1].sessions_in_files() == []


# ── Step 2e (card t_7a997dfd): every step that writes over a file asks which heat's it is ──


def _state_copy(home, name: str) -> Path:
    persistence_assembly.close_all_stores()
    copy = home / name
    with closing(sqlite3.connect(home / "state.db")) as source, closing(sqlite3.connect(copy)) as target:
        source.backup(target)
    return copy


def _put_back(home, copy: Path) -> None:
    persistence_assembly.close_all_stores()
    for side in ("-wal", "-shm"):
        Path(f"{home / 'state.db'}{side}").unlink(missing_ok=True)
    shutil.copy(copy, home / "state.db")


def _record(home):
    return _opened(home)[1].session_file_record(session_file.path_for(home, "one"))


def _trash(home, suffix: str = "") -> list[Path]:
    return sorted(path for path in (home / "sessions" / ".trash").iterdir() if path.name.endswith(suffix or ".db")
                  or (not suffix and not path.name.endswith(("-wal", "-shm"))))


def _texts_of(path: Path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id")]


def _two_heats_of_one_block(home) -> str:
    """A snapshot taken in heat 1 of ``one``, and at the session's path the file of heat 2, which was handed the
    SAME block (a ``state.db`` put back from before heat 1 hands it out again) and holds ``only in heat 2``. The
    block alone does not tell the two files apart: only the heat number does."""
    before = _state_copy(home, "state.before")
    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    first = _record(home)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _put_back(home, before)
    _heated(home, "only in heat 2")
    second = _record(home)
    assert second.generation == first.generation and None not in (first.heat, second.heat) and second.heat != first.heat
    persistence_assembly.close_all_stores()
    return snapshot


def test_a_restore_tells_two_heats_of_the_same_block_apart_and_moves_the_live_one_aside(home):
    """The restore compared the live file with the snapshot's by block alone in every test: the heats there had
    different blocks. With the same block, a compare without the heat writes over the only copy of heat 2's turn."""
    snapshot = _two_heats_of_one_block(home)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    replaced = _trash(home, ".replaced")
    assert len(replaced) == 1 and _texts_of(replaced[0]) == ["before the heat", "only in heat 2"]
    assert _file_texts(home) == ["before the heat", "in heat 1"]


@pytest.mark.parametrize("edit", [
    lambda entry, files: entry.update(heat=entry["heat"] + 1),
    lambda entry, files: entry.update(size=entry["size"] + 1),
    lambda entry, files: entry.update(session_id="two"),
    lambda entry, files: files.pop(entry["path"]),
    lambda entry, files: entry.update(path=[]),
], ids=["heat", "size", "session", "not listed", "path not a string"])
def test_a_manifest_that_does_not_name_the_snapshots_own_file_is_refused_before_any_change(home, edit):
    snapshot = _two_heats_of_one_block(home)
    manifest = home / "state-snapshots" / snapshot / "manifest.json"
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    edit(meta["session_files"][0], meta["files"])
    manifest.write_text(json.dumps(meta), encoding="utf-8")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _file_texts(home) == ["before the heat", "only in heat 2"] and _trash(home, ".replaced") == []


@pytest.mark.parametrize("session_files", [[], None, ["x"]], ids=["emptied", "null", "not entries"])
def test_a_manifest_is_checked_against_the_snapshots_own_state_db(home, session_files):
    """Reader N10: with ``session_files`` emptied the restore answered True and left ``state.db`` naming heat 1
    beside the file of heat 2."""
    snapshot = _two_heats_of_one_block(home)
    manifest = home / "state-snapshots" / snapshot / "manifest.json"
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    meta["session_files"] = session_files
    manifest.write_text(json.dumps(meta), encoding="utf-8")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _opened(home)[1].fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "only in heat 2"]


def test_a_snapshot_is_not_sealed_over_the_file_of_another_heat_of_the_same_block(home, capsys):
    before = _state_copy(home, "state.before")
    _heated(home, "in heat 1")
    in_heat_1 = _state_copy(home, "state.during")
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _put_back(home, before)
    _heated(home, "only in heat 2")
    _put_back(home, in_heat_1)  # names heat 1; the file at the path is heat 2's, of the same block
    snapshot = create_quick_snapshot(hermes_home=home)
    manifest = json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text(encoding="utf-8"))
    assert "state.db" not in manifest["files"] and "state.db" in manifest["failed_dbs"]
    assert "NOT captured" in capsys.readouterr().out


def _damage_a_message_page(path: Path) -> None:
    data = bytearray(path.read_bytes())
    middle = (len(data) // 4096 // 2) * 4096
    data[middle:middle + 4096] = os.urandom(4096)
    path.write_bytes(data)


def test_a_damaged_session_file_in_the_snapshot_is_found_before_state_db_is_replaced(home):
    """Reader N6: the preflight read the file's block, heat and size only. ``state.db`` was replaced first and
    the file refused after: the turns folded into the live ``state.db`` since were gone."""
    _opened(home)[1].heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        conn.executemany(INSERT, [(f"bulk {index} " + "y" * 500, f"bulk-{index}") for index in range(400)])
        conn.commit()
    persistence_assembly.close_all_stores()
    snapshot = create_quick_snapshot(hermes_home=home)
    assert _opened(home)[1].fold_session("one").status == "folded"
    persistence_assembly.close_all_stores()
    _damage_a_message_page(home / "state-snapshots" / snapshot / session_file.path_for(home, "one").relative_to(home))
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert len(_texts(home)) == 401 and _opened(home)[1].sessions_in_files() == []


def test_a_restore_whose_second_look_at_the_snapshot_fails_is_a_failure(home, monkeypatch, caplog):
    """Reader N7: the restore reads the snapshot's registry again after ``state.db`` is in place and dropped why
    that reading failed: nothing was restored or set aside and the answer was True with no line."""
    from hermes_cli import backup_restore as backup

    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    unit_files = backup.snapshot_unit_files

    def after_the_file_went(*args, **kwargs):  # a rotation in another process, a read that fails once
        (home / "state-snapshots" / snapshot / session_file.path_for(home, "one").relative_to(home)).unlink()
        return unit_files(*args, **kwargs)

    monkeypatch.setattr(backup, "snapshot_unit_files", after_the_file_went)
    with caplog.at_level(logging.ERROR):
        assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert any("were not restored" in record.getMessage() for record in caplog.records)


def test_a_restore_makes_the_trash_it_keeps_another_heats_file_in_when_the_home_has_none(home):
    """A home an import made has no ``sessions/.trash`` (a zip holds no empty directory): the restore then has
    to make it, or it could only refuse, or write over the other heat's file."""
    snapshot = _two_heats_of_one_block(home)
    shutil.rmtree(home / "sessions" / ".trash")
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    replaced = _trash(home, ".replaced")
    assert len(replaced) == 1 and _texts_of(replaced[0]) == ["before the heat", "only in heat 2"]
    assert _file_texts(home) == ["before the heat", "in heat 1"]


def test_a_restore_moves_a_live_file_it_cannot_read_aside_too(home):
    """It may be all that is left of another heat's turns: not being able to tell is not "the same file"."""
    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    path = session_file.path_for(home, "one")
    for side in ("-wal", "-shm"):
        Path(f"{path}{side}").unlink(missing_ok=True)
    path.write_bytes(b"what is left of a file" * 400)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    replaced = _trash(home, ".replaced")
    assert len(replaced) == 1 and replaced[0].read_bytes().startswith(b"what is left of a file")
    assert _file_texts(home) == ["before the heat", "in heat 1"]


def _full_zip(home, name: str = "full.zip"):
    from hermes_cli.backup import _write_full_zip_backup

    persistence_assembly.close_all_stores()
    return _write_full_zip_backup(home.parent / name, home)


def _imported(home, archive, monkeypatch) -> None:
    from hermes_cli import backup

    monkeypatch.setattr(backup, "_revive_gateway_after_import", lambda root: None)  # never the host's services
    persistence_assembly.close_all_stores()
    backup.run_import(types.SimpleNamespace(zipfile=str(archive), force=True, keep_host=False))
    persistence_assembly.close_all_stores()


def test_an_import_moves_the_file_of_a_later_heat_aside_before_it_puts_the_archives_in_place(home, monkeypatch, capsys):
    """Reader N1: a full backup restored over a later heat's file wrote over it in place; the only word was a row
    count."""
    _heated(home, "in heat 1")
    archive = _full_zip(home)
    assert archive is not None
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _heated(home, "only in heat 2")
    _imported(home, archive, monkeypatch)
    replaced = _trash(home, ".replaced")
    assert len(replaced) == 1 and _texts_of(replaced[0]) == ["before the heat", "in heat 1", "only in heat 2"]
    assert "another heat" in capsys.readouterr().out
    assert _file_texts(home) == ["before the heat", "in heat 1"] and _record(home) is not None


def test_an_import_over_a_later_version_of_the_same_heats_file_sets_it_aside(home, monkeypatch):
    """Operator rule R-A: nothing is written in place over a live session file. The archive's older version of
    the heat took the place of the live one by a page copy, and the turn since the backup was in no file."""
    _heated(home, "in heat 1")
    archive = _full_zip(home)
    _written(home, "after the backup")
    _imported(home, archive, monkeypatch)
    assert _file_texts(home) == ["before the heat", "in heat 1"]
    assert [_texts_of(path) for path in _trash(home, ".replaced")] == [["before the heat", "in heat 1", "after the backup"]]


def test_an_import_over_the_very_file_it_brings_moves_nothing(home, monkeypatch):
    _heated(home, "in heat 1")
    archive = _full_zip(home)
    live = os.stat(session_file.path_for(home, "one")).st_ino
    _imported(home, archive, monkeypatch)
    assert _trash(home, ".replaced") == [] and os.stat(session_file.path_for(home, "one")).st_ino == live
    assert _file_texts(home) == ["before the heat", "in heat 1"]


def test_an_import_whose_state_db_cannot_be_staged_leaves_the_session_files_it_names_as_they_were(
        home, monkeypatch, capsys):
    """Prism f3a6607199b8: with no room to stage ``state.db`` the unit was not marked as left out, and its session
    file, a small one, was then written over the live file: the turns since the backup were in no file."""
    from hermes_cli import backup_restore

    _heated(home, "in heat 1")
    archive = _full_zip(home)
    _written(home, "after the backup")
    staged_member = backup_restore._staged_member

    def no_room_for_state_db(zf, member, target, suffix):
        if suffix == ".dbimport":
            raise OSError(28, "No space left on device")
        return staged_member(zf, member, target, suffix)

    monkeypatch.setattr(backup_restore, "_staged_member", no_room_for_state_db)
    _imported(home, archive, monkeypatch)
    assert _file_texts(home) == ["before the heat", "in heat 1", "after the backup"]
    assert _trash(home, ".replaced") == [] and "its state.db was not imported" in capsys.readouterr().out


def test_an_import_whose_state_db_was_stopped_before_it_was_begun_leaves_its_session_files_out(
        home, monkeypatch, capsys):
    """The same unit, stopped at a place that knows nothing of units (the count of the live rows): left out is
    what its session files are until ``state.db`` was published, not what each way to fail has to say."""
    from hermes_cli import backup

    _heated(home, "in heat 1")
    archive = _full_zip(home)
    _written(home, "after the backup")
    count = backup._count_session_rows

    def unreadable(path):
        if path.name == "state.db":
            raise OSError(5, "Input/output error")
        return count(path)

    monkeypatch.setattr(backup, "_count_session_rows", unreadable)
    _imported(home, archive, monkeypatch)
    assert _file_texts(home) == ["before the heat", "in heat 1", "after the backup"]
    assert _trash(home, ".replaced") == [] and "its state.db was not imported" in capsys.readouterr().out


def test_an_import_does_not_move_a_later_heats_file_aside_for_a_damaged_one(home, monkeypatch, capsys):
    """Prism 2c5d9f3ea9e5: with the live file moved aside the archive's member was extracted as it was, and a
    zip's CRC says nothing of the database in it: a damaged file took the place of a whole one."""
    _heated(home, *(f"in heat 1, {index} " + "y" * 500 for index in range(400)))
    archive = _full_zip(home)
    rel = _rel(home)
    damaged = home.parent / "damaged.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(damaged, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == rel:
                (home.parent / "member.db").write_bytes(data)
                _damage_a_message_page(home.parent / "member.db")
                data = (home.parent / "member.db").read_bytes()
            target.writestr(name, data)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _heated(home, "only in heat 2")
    _imported(home, damaged, monkeypatch)
    assert _trash(home, ".replaced") == [] and _file_texts(home)[-1] == "only in heat 2"
    assert "integrity check" in capsys.readouterr().out
    # Prism b5b75939d816: the archive's state.db was imported before its session file was refused, and named a
    # heat whose file the home did not have: the fold of the live heat was refused.
    assert _opened(home)[1].fold_session("one").status == "folded" and _texts(home)[-1] == "only in heat 2"


def test_a_full_backup_says_that_a_named_session_file_is_not_in_it_and_is_not_published_as_whole(home, caplog):
    """Reader N8: the zip was published with ``state.db`` and nothing was said; imported, ``state.db`` named a
    missing file."""
    _heated(home, "in heat 1")
    path = session_file.path_for(home, "one")
    for side in ("-wal", "-shm"):
        Path(f"{path}{side}").unlink(missing_ok=True)
    path.rename(home.parent / "aside.db")
    with caplog.at_level(logging.WARNING):
        assert _full_zip(home) is None
    assert not (home.parent / "full.zip").exists()
    assert any("session one is in a file of its own that is NOT in this backup" in record.getMessage()
               for record in caplog.records)


def test_a_full_backup_copied_across_a_fold_and_a_new_heat_is_not_published_as_whole(home, monkeypatch, caplog):
    from hermes_cli import backup

    _heated(home, "in heat 1")
    snapshot_db = backup._snapshot_db

    def then_a_new_heat(src, dst):
        done = snapshot_db(src, dst)
        if src.name == "state.db":
            door = _opened(home)[1]
            assert door.fold_session("one").status == "folded" and door.heat_session("one").status == "heated"
            persistence_assembly.close_all_stores()
        return done

    monkeypatch.setattr(backup, "_snapshot_db", then_a_new_heat)
    with caplog.at_level(logging.WARNING):
        assert _full_zip(home) is None
    assert any("not the one the archived state.db names" in record.getMessage() for record in caplog.records)


def test_a_full_backup_of_a_whole_unit_is_published(home):
    _heated(home, "in heat 1")
    archive = _full_zip(home)
    with zipfile.ZipFile(archive) as zf:
        assert {"state.db", session_file.path_for(home, "one").relative_to(home).as_posix()} <= set(zf.namelist())


def test_the_update_guard_puts_the_session_files_back_with_state_db(home, capsys):
    """Reader N9: the guard restored ``state.db`` alone; the registry then named a file that was only in the
    snapshot folder beside it."""
    from hermes_cli.update_cmd_maint import _keep_and_restore_state_db

    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    persistence_assembly.close_all_stores()
    assert not session_file.path_for(home, "one").exists()
    assert _keep_and_restore_state_db(home / "state.db", home / "state-snapshots" / snapshot / "state.db") is True
    door = _opened(home)[1]
    assert door.sessions_in_files() == ["one"] and door.fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "in heat 1"]


def test_the_update_guard_leaves_a_whole_live_file_of_the_same_heat_with_the_turns_since(home):
    """Prism c6a299e9b70e: the guard restores for a damaged ``state.db``, and nobody asked it to roll a session
    back. It wrote the snapshot's copy over the live file of the same heat: the turns since were in no file."""
    from hermes_cli.update_cmd_maint import _keep_and_restore_state_db

    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    _written(home, "after the snapshot")
    assert _keep_and_restore_state_db(home / "state.db", home / "state-snapshots" / snapshot / "state.db") is True
    assert _file_texts(home) == ["before the heat", "in heat 1", "after the snapshot"]
    assert _opened(home)[1].fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "in heat 1", "after the snapshot"]


# ── Review round 2 (card t_7a997dfd): nothing kept, certified or installed on its heat and a header alone; the
#    registry published last; a refused import leaves the home as it was ──


def _guard(home, snapshot: str) -> bool:
    from hermes_cli.update_cmd_maint import _keep_and_restore_state_db

    persistence_assembly.close_all_stores()
    return _keep_and_restore_state_db(home / "state.db", home / "state-snapshots" / snapshot / "state.db")


def test_the_update_guard_does_not_keep_an_older_copy_of_the_same_heat_for_the_snapshots(home):
    """Prism d3cd3ba81ec4, 452af8211071: the guard kept any live file of the snapshot's heat that read whole. A
    file put back from an OLDER snapshot is that, and lacks the turn this snapshot has."""
    _heated(home, "in heat 1")
    older = create_quick_snapshot(hermes_home=home, label="older")
    _written(home, "after the older snapshot")
    newer = create_quick_snapshot(hermes_home=home, label="newer")
    assert restore_quick_snapshot(older, hermes_home=home) is True
    assert _file_texts(home) == ["before the heat", "in heat 1"]
    assert _guard(home, newer) is True
    assert _file_texts(home) == ["before the heat", "in heat 1", "after the older snapshot"]
    # The older restore set the live, later version aside too (nothing is written over in place): both are kept.
    assert sorted(map(_texts_of, _trash(home, ".replaced")), key=len) == [
        ["before the heat", "in heat 1"], ["before the heat", "in heat 1", "after the older snapshot"]]


def test_the_update_guard_keeps_both_when_the_live_file_was_written_again_after_an_older_restore(home):
    """The live file is past the snapshot's version and is not a later version OF it: each holds a turn the
    other lacks, so neither is written over."""
    _heated(home, "in heat 1")
    older = create_quick_snapshot(hermes_home=home, label="older")
    _written(home, "only in the snapshot")
    newer = create_quick_snapshot(hermes_home=home, label="newer")
    assert restore_quick_snapshot(older, hermes_home=home) is True
    _written(home, *(f"written again {index}" for index in range(4)))
    assert _guard(home, newer) is True
    assert _file_texts(home) == ["before the heat", "in heat 1", "only in the snapshot"]
    assert sorted(texts[-1] for texts in map(_texts_of, _trash(home, ".replaced"))) == ["only in the snapshot", "written again 3"]


def test_the_update_guard_asks_the_snapshots_state_db_when_its_manifest_cannot_be_read(home):
    """Prism 6388b1acc961: an unreadable manifest lists nothing, the guard restored ``state.db`` all the same,
    and the registry named a file that was not put back."""
    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    (home / "state-snapshots" / snapshot / "manifest.json").unlink()
    assert _guard(home, snapshot) is False
    assert _opened(home)[1].sessions_in_files() == [] and _texts(home) == ["before the heat", "in heat 1"]


def _in_another_shard(home) -> Path:
    """The session's whole file, moved under its own name into a shard its id does not give."""
    persistence_assembly.close_all_stores()
    path = session_file.path_for(home, "one")
    for side in ("-wal", "-shm"):
        Path(f"{path}{side}").unlink(missing_ok=True)
    other = home / "sessions" / ("00" if path.parent.name != "00" else "01") / path.name
    path.rename(other)
    return other


def test_a_snapshot_is_not_sealed_over_a_named_file_that_lies_in_another_shard(home, capsys):
    """Prism f2c691904c56: the file was looked up by its name alone. A session's file is opened from the one
    shard its id gives, so restored, the registry named a file that was not there."""
    _heated(home, "in heat 1")
    _in_another_shard(home)
    manifest = _manifest(home, create_quick_snapshot(hermes_home=home))
    assert "state.db" not in manifest["files"] and manifest["failed_dbs"] == ["state.db"]
    assert "NOT captured" in capsys.readouterr().out


def test_a_full_backup_with_a_named_file_in_another_shard_is_not_published_as_whole(home, caplog):
    _heated(home, "in heat 1")
    _in_another_shard(home)
    with caplog.at_level(logging.WARNING):
        assert _full_zip(home) is None
    assert any("NOT in this backup" in record.getMessage() for record in caplog.records)


def test_a_restore_is_refused_when_the_snapshot_holds_a_named_file_in_another_shard(home):
    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    staged, rel = home / "state-snapshots" / snapshot, _rel(home)
    moved = f"sessions/{'00' if not rel.startswith('sessions/00/') else '01'}/one.db"
    (staged / moved).parent.mkdir(parents=True, exist_ok=True)
    (staged / rel).rename(staged / moved)
    meta = json.loads((staged / "manifest.json").read_text(encoding="utf-8"))
    meta["files"][moved] = meta["files"].pop(rel)
    meta["session_files"][0]["path"] = moved
    (staged / "manifest.json").write_text(json.dumps(meta), encoding="utf-8")
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    persistence_assembly.close_all_stores()
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _opened(home)[1].sessions_in_files() == [] and not (home / moved).exists()


@pytest.fixture
def every_file_is_over_the_integrity_size_cap(monkeypatch):
    """``verify_sqlite_integrity`` answers valid after a header and schema probe above its size cap (2 GiB): the
    cap is lowered for the test instead of a 2 GiB file being written."""
    from hermes_cli import backup_integrity

    monkeypatch.setitem(backup_integrity.verify_sqlite_integrity.__kwdefaults__, "max_bytes", 1)


def _bulk(home) -> None:
    _opened(home)[1].heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        conn.executemany(INSERT, [(f"bulk {index} " + "y" * 500, f"bulk-{index}") for index in range(400)])
        conn.commit()
    persistence_assembly.close_all_stores()


def test_a_damaged_session_file_over_the_integrity_size_cap_is_found_before_state_db_is_replaced(
        home, every_file_is_over_the_integrity_size_cap):
    """Prism e9f0022b653a: above the cap the preflight took a header and schema probe for a verdict, which a
    damaged message page passes; ``state.db`` was replaced before the file was found unreadable."""
    _bulk(home)
    snapshot = create_quick_snapshot(hermes_home=home)
    assert _opened(home)[1].fold_session("one").status == "folded"
    persistence_assembly.close_all_stores()
    _damage_a_message_page(home / "state-snapshots" / snapshot / _rel(home))
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert len(_texts(home)) == 401 and _opened(home)[1].sessions_in_files() == []


def _with_a_damaged_member(home, archive: Path) -> Path:
    damaged = home.parent / "damaged.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(damaged, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == _rel(home):
                (home.parent / "member.db").write_bytes(data)
                _damage_a_message_page(home.parent / "member.db")
                data = (home.parent / "member.db").read_bytes()
            target.writestr(name, data)
    return damaged


def test_an_import_does_not_write_a_damaged_file_over_the_cap_into_the_live_file_of_its_heat(
        home, monkeypatch, every_file_is_over_the_integrity_size_cap):
    """The same probe on the import: the archive's file is the live heat's, so it is written into the live file
    page by page, damaged page and all."""
    _bulk(home)
    damaged = _with_a_damaged_member(home, _full_zip(home))
    _written(home, "after the backup")
    _imported(home, damaged, monkeypatch)
    assert _file_texts(home)[-1] == "after the backup" and len(_file_texts(home)) == 402
    assert _opened(home)[1].fold_session("one").status == "folded" and _texts(home)[-1] == "after the backup"


def _archive_of_heat_1_under_heat_2(home) -> tuple[Path, object]:
    _heated(home, "in heat 1")
    archive = _full_zip(home)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _heated(home, "only in heat 2")
    return archive, _record(home)


@pytest.mark.platforms("linux")
def test_an_import_does_not_move_a_live_file_another_process_has_open(home, monkeypatch, capsys):
    """Prism 66af9cb03b05: the live file of another heat was moved into the trash BEFORE the import looked for
    processes that have it open; that process went on writing the moved file."""
    import subprocess
    import sys

    archive, second = _archive_of_heat_1_under_heat_2(home)
    persistence_assembly.close_all_stores()
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys; held = open(sys.argv[1], 'rb'); print('held', flush=True); sys.stdin.read()",
         str(session_file.path_for(home, "one"))], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        _imported(home, archive, monkeypatch)
    finally:
        holder.communicate("")
    assert _trash(home, ".replaced") == [] and _record(home).heat == second.heat
    assert "is open in PID(s)" in capsys.readouterr().out
    # the home is as it was: state.db still names heat 2, whose file is at its place
    assert _opened(home)[1].fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "in heat 1", "only in heat 2"]


def test_an_import_into_a_home_without_a_trash_keeps_the_other_heats_file_and_names_the_archives(home, monkeypatch):
    """Prism 72709e3266c6: a home a full import made has no ``sessions/.trash``. The next import put the
    archive's ``state.db`` in, could not move the other heat's file aside, and left a registry that names a heat
    whose file is not the one at its place."""
    archive, _second = _archive_of_heat_1_under_heat_2(home)
    persistence_assembly.close_all_stores()
    shutil.rmtree(home / "sessions" / ".trash")
    _imported(home, archive, monkeypatch)
    replaced = _trash(home, ".replaced")
    assert len(replaced) == 1 and _texts_of(replaced[0]) == ["before the heat", "in heat 1", "only in heat 2"]
    assert _opened(home)[1].fold_session("one").status == "folded" and _texts(home) == ["before the heat", "in heat 1"]


def test_an_import_whose_state_db_names_a_file_the_archive_lacks_leaves_the_home_as_it_was(home, monkeypatch, capsys):
    """The archived registry is read before ``state.db`` is written: a ``state.db`` that names a file the archive
    does not hold at its place is not imported, and no session file of that home is."""
    archive, second = _archive_of_heat_1_under_heat_2(home)
    without = home.parent / "without.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(without, "w") as target:
        for name in source.namelist():
            if name != _rel(home):
                target.writestr(name, source.read(name))
    _imported(home, without, monkeypatch)
    assert "one unit and were not imported" in capsys.readouterr().out
    assert _record(home).heat == second.heat and _trash(home, ".replaced") == []
    assert _opened(home)[1].fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "in heat 1", "only in heat 2"]


@pytest.mark.platforms("linux")
def test_a_restore_does_not_move_a_live_file_another_process_has_open(home):
    """The same guard on the quick restore: refused before ``state.db`` or any file changes."""
    import subprocess
    import sys

    snapshot = _two_heats_of_one_block(home)
    second = _record(home)
    persistence_assembly.close_all_stores()
    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys; held = open(sys.argv[1], 'rb'); print('held', flush=True); sys.stdin.read()",
         str(session_file.path_for(home, "one"))], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    finally:
        holder.communicate("")
    assert _trash(home, ".replaced") == [] and _file_texts(home) == ["before the heat", "only in heat 2"]
    assert _opened(home)[1].session_file_registry()[0].heat == second.heat  # state.db was not replaced either


def test_a_session_file_archived_before_its_state_db_waits_for_the_unit_all_the_same(home, monkeypatch):
    """An archive lists its members in any order. A session file that came before the ``state.db`` of its home
    was installed on its own, and the ``state.db`` then refused left the home changed."""
    store, door = _opened(home)
    seed_session(store, "two", "telegram")
    seed_messages(store, "two", {"role": "user", "content": "of two"})
    door.heat_session("two")
    archive, second = _archive_of_heat_1_under_heat_2(home)
    lacking = session_file.path_for(home, "two").relative_to(home).as_posix()
    reordered = home.parent / "reordered.zip"
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(reordered, "w") as target:
        for name in sorted(source.namelist(), key=lambda name: name == "state.db"):  # state.db last
            if name != lacking:
                target.writestr(name, source.read(name))
    _imported(home, reordered, monkeypatch)
    assert _record(home).heat == second.heat and _trash(home, ".replaced") == []
    assert _opened(home)[1].fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "in heat 1", "only in heat 2"]


# ── Review round 4 (card t_7a997dfd; the reader of #2001 at 559e5561, operator rules R-A and R-B): a session file
#    is installed only with the state.db that names it, never written over in place; import, snapshot restore and
#    the update guard change a home through ``change_unit``, which a later run finishes or undoes ──


def _zip_without(archive: Path, *left_out: str) -> Path:
    smaller = archive.with_name("without-" + archive.name)
    with zipfile.ZipFile(archive) as source, zipfile.ZipFile(smaller, "w") as target:
        for info in source.infolist():
            if info.filename not in left_out:
                target.writestr(info, source.read(info.filename))
    return smaller


def _whole(home) -> bool:
    """Whether the file at the session's path is the one the registry names."""
    (named,) = _opened(home)[1].session_file_registry()
    found = _record(home)
    return found is not None and (named.generation, named.heat) == (found.generation, found.heat)


def _unfinished(home):
    from hermes_cli.backup_restore import unfinished_unit

    return unfinished_unit(home)


def test_an_import_leaves_out_a_session_file_whose_state_db_is_not_in_the_archive(home, monkeypatch, capsys):
    """Reader faults 1 and 8: an archive that holds session files and no ``state.db`` (kept as incomplete when
    the copy of ``state.db`` failed). Imported, the old file was written over the live one of its heat, or took
    the place of a later heat's, under a ``state.db`` that knew nothing of it; the import said complete."""
    _heated(home, "in heat 1")
    archive = _zip_without(_full_zip(home), "state.db")
    _written(home, "after the backup")
    _imported(home, archive, monkeypatch)
    out = capsys.readouterr().out
    assert _file_texts(home) == ["before the heat", "in heat 1", "after the backup"] and _trash(home) == []
    assert f"left out: {_rel(home)}, its state.db is not in the archive" in out and "Import incomplete" in out


def test_an_import_leaves_out_a_session_file_the_archived_state_db_does_not_name(home, monkeypatch, capsys):
    """Reader fault 2: the backup copied ``state.db``, a heat ran, then the backup copied the session file. The
    archive is whole to look at, its ``state.db`` does not name the file, and the import wrote that copy over
    the live file of the same heat."""
    from hermes_cli import backup

    door = _opened(home)[1]
    door.heat_session("one")
    door.fold_session("one")  # a file lies at the place, so the scan lists it
    persistence_assembly.close_all_stores()
    snapshot_db = backup._snapshot_db

    def then_a_heat(src, dst):
        done = snapshot_db(src, dst)
        if src.name == "state.db":
            _heated(home, "during the backup")
        return done

    monkeypatch.setattr(backup, "_snapshot_db", then_a_heat)
    archive = _full_zip(home)
    monkeypatch.setattr(backup, "_snapshot_db", snapshot_db)
    assert archive is not None and _rel(home) in zipfile.ZipFile(archive).namelist()
    _written(home, "after the backup")
    _imported(home, archive, monkeypatch)
    out = capsys.readouterr().out
    assert _file_texts(home) == ["before the heat", "during the backup", "after the backup"]
    assert f"left out: {_rel(home)}, the imported state.db does not name it" in out and "Import complete" in out


def test_a_backup_whose_copy_of_state_db_failed_holds_no_session_file(home, monkeypatch):
    """Reader fault 1 at its source: ``hermes backup`` kept the archive with the session files in it."""
    from hermes_cli import backup

    _heated(home, "in heat 1")
    snapshot_db = backup._snapshot_db
    monkeypatch.setattr(backup, "_snapshot_db", lambda src, dst: src.name != "state.db" and snapshot_db(src, dst))
    out_path, failed = home.parent / "incomplete.zip", []
    with zipfile.ZipFile(out_path, "w") as archive:  # as ``run_backup`` writes its entries
        backup._write_zip_entries(
            archive, list(backup._iter_backup_files(home, out_path)), out_path, track_bytes=False,
            on_db_failure=lambda rel: failed.append(str(rel)), on_error=lambda rel, exc: failed.append(str(rel)),
            on_progress=lambda done: None, unit=(unit := backup.ZipSessionUnit()))
    assert failed == ["state.db"] and "config.yaml" in zipfile.ZipFile(out_path).namelist()
    assert not [name for name in zipfile.ZipFile(out_path).namelist() if name.startswith("sessions/")]
    assert any("the 1 session file(s) of that home were left out" in line for line in unit.why(print))


def _heat_2_over_an_archive_of_heat_1(home):
    _heated(home, "in heat 1")
    archive = _full_zip(home)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _heated(home, "only in heat 2")
    return archive


def test_an_import_interrupted_after_state_db_was_replaced_leaves_the_unit_whole(home, monkeypatch, capsys):
    """Reader fault 6: any exception after ``state.db`` was published (a Ctrl-C while the rows are counted) put
    the OLD session files back under the NEW ``state.db``."""
    from hermes_cli import backup

    archive = _heat_2_over_an_archive_of_heat_1(home)
    count = backup._count_session_rows

    def ctrl_c(path):
        if path.name.endswith(".dbimport"):
            raise KeyboardInterrupt
        return count(path)

    monkeypatch.setattr(backup, "_count_session_rows", ctrl_c)
    with pytest.raises(KeyboardInterrupt):
        _imported(home, archive, monkeypatch)
    persistence_assembly.close_all_stores()
    assert _whole(home) and _file_texts(home) == ["before the heat", "in heat 1"] and _unfinished(home) is None
    assert [_texts_of(path)[-1] for path in _trash(home, ".replaced")] == ["only in heat 2"]
    assert "finished: state.db holds exactly what it brought, and its session files are in place" in capsys.readouterr().out


def test_an_import_whose_restore_step_fails_after_it_replaced_state_db_does_not_say_untouched(home, monkeypatch, capsys):
    """Reader fault 6, the other way in (``restore_from`` answers False for an error raised after it published):
    the import undid the session files and said the database was left untouched, which was false."""
    from hermes_cli import backup_restore

    archive = _heat_2_over_an_archive_of_heat_1(home)
    restore = backup_restore._safe_restore_db
    monkeypatch.setattr(backup_restore, "_safe_restore_db",
                        lambda src, dst: restore(src, dst) and dst.name != "state.db")
    _imported(home, archive, monkeypatch)
    out = capsys.readouterr().out
    assert _whole(home) and _file_texts(home) == ["before the heat", "in heat 1"] and _unfinished(home) is None
    assert "state.db WAS replaced" in out and "left untouched" not in out and "as they were" not in out


def test_an_import_that_is_refused_puts_the_session_files_back_and_says_so_after_a_look(home, monkeypatch, capsys):
    from hermes_cli import backup_restore

    archive = _heat_2_over_an_archive_of_heat_1(home)
    monkeypatch.setattr(backup_restore, "_safe_restore_db", lambda src, dst: False)
    _imported(home, archive, monkeypatch)
    out = capsys.readouterr().out
    assert _whole(home) and _file_texts(home) == ["before the heat", "in heat 1", "only in heat 2"]
    assert [_texts_of(path)[-1] for path in _trash(home, ".replaced")] == ["in heat 1"] and _unfinished(home) is None
    assert "Checked afterwards by content: state.db holds exactly what it held before and the session files are back" in out


def _import_killed_before_state_db(home, archive) -> None:
    """An import of ``archive`` killed after it gave the session files their places and before ``state.db``."""
    from hermes_cli import backup, backup_restore

    persistence_assembly.close_all_stores()
    pid = os.fork()
    if pid == 0:
        try:
            backup._revive_gateway_after_import = lambda root: None
            backup_restore._publish_db_member = lambda *args: os._exit(9)
            backup.run_import(types.SimpleNamespace(zipfile=str(archive), force=True, keep_host=False))
        finally:
            os._exit(8)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    assert not _whole(home) and _unfinished(home)["what"] == "import"  # the home says it is half-changed
    assert _opened(home)[1].kept_session_files()["unfinished"] == 1
    persistence_assembly.close_all_stores()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("second", ["refused", "without state.db"])
def test_an_import_killed_between_the_session_files_and_state_db_is_undone_by_the_next_one(
        home, monkeypatch, capsys, second):
    """Reader fault 7: killed after the session files were installed and before ``state.db``, the home named one
    heat and held another's file, nothing said so, and a second import that was refused left it so and said the
    live session files were as they were. The next import undoes it first, also one that brings no ``state.db``."""
    from hermes_cli import backup_restore

    archive = _heat_2_over_an_archive_of_heat_1(home)
    _import_killed_before_state_db(home, archive)
    monkeypatch.setattr(backup_restore, "_safe_restore_db", lambda src, dst: False)
    _imported(home, archive if second == "refused" else _zip_without(archive, "state.db", _rel(home)), monkeypatch)
    out = capsys.readouterr().out
    assert "nothing was written since; it was undone" in out and _unfinished(home) is None
    assert _whole(home) and _file_texts(home) == ["before the heat", "in heat 1", "only in heat 2"]
    # The archive's file, each time one was put in place and taken out again: set aside, never unlinked.
    assert [_texts_of(path)[-1] for path in _trash(home, ".replaced")] == ["in heat 1"] * (2 if second == "refused" else 1)


@pytest.mark.platforms("posix")
def test_a_snapshot_restore_undoes_what_a_killed_import_left_before_it_looks_at_the_home(home, monkeypatch):
    """One of the three finishes what another began: the restore's preflight judges the home after that."""
    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    archive = _full_zip(home)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _heated(home, "only in heat 2")
    _import_killed_before_state_db(home, archive)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    assert _whole(home) and _file_texts(home) == ["before the heat", "in heat 1"] and _unfinished(home) is None
    assert sorted(_texts_of(path)[-1] for path in _trash(home, ".replaced")) == ["in heat 1", "only in heat 2"]


def test_a_restore_that_cannot_write_a_session_file_changes_nothing(home, monkeypatch):
    """Reader fault 9: the snapshot restore (and the update guard, by the same function) replaced ``state.db``
    first; a session file that then could not be written left the registry naming a file that was not there."""
    from hermes_cli import backup_restore

    snapshot = _two_heats_of_one_block(home)
    pages = backup_restore._restore_db_pages

    def no_room_for_a_session_file(src, dst):
        if "sessions" in dst.parts:
            raise OSError(28, "No space left on device")
        return pages(src, dst)

    monkeypatch.setattr(backup_restore, "_restore_db_pages", no_room_for_a_session_file)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    persistence_assembly.close_all_stores()
    assert _whole(home) and _file_texts(home) == ["before the heat", "only in heat 2"]
    assert _trash(home, ".replaced") == [] and _unfinished(home) is None


def test_a_restore_whose_state_db_is_refused_puts_the_session_files_back(home, monkeypatch):
    from hermes_cli import backup_restore

    snapshot = _two_heats_of_one_block(home)
    monkeypatch.setattr(backup_restore, "_safe_restore_db", lambda src, dst: False)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    persistence_assembly.close_all_stores()
    assert _whole(home) and _file_texts(home) == ["before the heat", "only in heat 2"]
    # The snapshot's file, which the restore had put in place, is set aside: nothing is unlinked.
    assert len(_trash(home, ".replaced")) == 1 and _unfinished(home) is None


# --- Round 5 (operator rulings S2, S3 on the second reader's N4 to N8) ---


def _heat_2_over_a_snapshot_and_an_archive_of_heat_1(home):
    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    archive = _full_zip(home)
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_GRACE_S)["trashed"] == 1
    _heated(home, "only in heat 2")
    return snapshot, archive


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("take_archive", [False, True])
def test_a_half_changed_home_written_since_is_refused_by_all_three_and_settled_by_one_command(
        home, monkeypatch, capsys, caplog, take_archive):
    """Reader N4: after a killed import and ONE message written since, import, snapshot restore and the update
    guard each refused for good and said to run the same command again. They refuse with one message that names
    ``hermes sessions settle``, and either way of it leaves a whole home and deletes nothing."""
    from hermes_cli import backup_restore
    from hermes_cli.sessions_settle import settle_unit

    snapshot, archive = _heat_2_over_a_snapshot_and_an_archive_of_heat_1(home)
    _import_killed_before_state_db(home, archive)
    seed_session(_opened(home)[0], "late", "cli")  # written since the kill
    _imported(home, archive, monkeypatch)
    out = capsys.readouterr().out
    with caplog.at_level(logging.ERROR):
        assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    with pytest.raises(OSError) as guard:
        backup_restore.change_unit(home, None, [], lambda: True, keep_live=True, what="update restore")
    for said in (out, caplog.text, str(guard.value)):
        assert "HALF-CHANGED" in said and "hermes sessions settle --keep-current" in said and "--take-archive" in said
        assert "Run the same" not in said
    persistence_assembly.close_all_stores()
    assert not _whole(home) and _unfinished(home) is not None
    persistence_assembly.close_all_stores()
    settle_unit(home, take_archive=take_archive)
    persistence_assembly.close_all_stores()
    assert _unfinished(home) is None and _whole(home)
    mine, other = (["before the heat", "in heat 1"], "only in heat 2") if take_archive else (
        ["before the heat", "in heat 1", "only in heat 2"], "in heat 1")
    assert _file_texts(home) == mine and [_texts_of(path)[-1] for path in _trash(home, ".replaced")] == [other]
    assert not list((home / "sessions").glob("??/.*.restoring"))
    assert settle_unit(home, take_archive=take_archive)[0].endswith("nothing to settle")
    capsys.readouterr()
    _imported(home, archive, monkeypatch)  # and the next import runs
    assert "HALF-CHANGED" not in capsys.readouterr().out and _unfinished(home) is None and _whole(home)


def test_a_failure_after_state_db_was_replaced_is_told_by_what_state_db_holds(home, monkeypatch, capsys):
    """Reader N5: ``state.db`` was told from the one before by the files it names and its row counts. With those
    equal (one row edited since the backup) a replaced ``state.db`` was called "the one from before", and the
    old session file was put back under it."""
    from hermes_cli import backup_restore

    _heated(home, "in heat 1")
    archive = _full_zip(home)
    _written(home, "since the backup")
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE sessions SET title = 'edited since the backup' WHERE id = 'one'")
        conn.commit()
    restore = backup_restore._safe_restore_db
    monkeypatch.setattr(backup_restore, "_safe_restore_db", lambda src, dst: restore(src, dst) and False)
    _imported(home, archive, monkeypatch)
    out = capsys.readouterr().out
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT title FROM sessions WHERE id = 'one'").fetchone()[0] != "edited since the backup"
    assert "WAS replaced" in out and "what it held before" not in out
    assert _whole(home) and _file_texts(home) == ["before the heat", "in heat 1"] and _unfinished(home) is None
    assert [_texts_of(path)[-1] for path in _trash(home, ".replaced")] == ["since the backup"]


def test_an_archived_state_db_that_cannot_say_which_files_it_names_is_not_imported(home, monkeypatch, capsys):
    """Reader N7: with its positions table gone the archived ``state.db`` was read as naming no file and imported
    as complete: the session was registered in a file, and write, fold and release all refused."""
    archive = _heat_2_over_an_archive_of_heat_1(home)
    staged = home.parent / "archived-state.db"
    with zipfile.ZipFile(archive) as source:
        staged.write_bytes(source.read("state.db"))
    with closing(sqlite3.connect(staged)) as conn:
        conn.execute("DROP TABLE session_file_positions")
        conn.commit()
    broken = _zip_without(archive, "state.db")
    with zipfile.ZipFile(broken, "a") as target:
        target.write(staged, "state.db")
    _imported(home, broken, monkeypatch)
    assert "does not say which session files it names" in capsys.readouterr().out
    assert _whole(home) and _file_texts(home)[-1] == "only in heat 2" and _unfinished(home) is None


def test_a_restore_refuses_a_place_whose_file_is_gone_and_whose_wal_is_there(home):
    """Reader N6: the restore linked the snapshot's file beside the WAL of a file that was gone, SQLite read that
    WAL into it, and the restore reported success over a file that no longer read."""
    _heated(home, "in heat 1")
    snapshot = create_quick_snapshot(hermes_home=home)
    persistence_assembly.close_all_stores()
    path = session_file.path_for(home, "one")
    path.unlink()
    Path(f"{path}-wal").write_bytes(b"what a file that is gone had not checkpointed" * 100)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert not path.exists() and _unfinished(home) is None and not list(path.parent.glob(".*.restoring"))


def test_an_archive_member_at_a_session_files_place_but_for_case_is_left_out(home, monkeypatch, capsys):
    """On a volume that folds case ``Sessions/76/one.db`` is the live session file, written over in place."""
    archive = _heat_2_over_an_archive_of_heat_1(home)
    shard, name = _rel(home).split("/")[1:]
    with zipfile.ZipFile(archive) as source:
        data = source.read(_rel(home))
    with zipfile.ZipFile(archive, "a") as target:
        for spelled in (f"Sessions/{shard}/{name}", f"sessions/{shard.upper()}/{name}", f"sessions/{shard}/{name[:-3]}.DB",
                        f"SESSIONS/{shard}/{name}-wal"):
            if spelled != _rel(home):
                target.writestr(spelled, data)
    _imported(home, archive, monkeypatch)
    out = capsys.readouterr().out
    assert out.count("only by case") >= 3, out
    # Nothing of them was written (the import's reservation leaves its lock file in each database's directory).
    assert {path.name for spelled in ("Sessions", "SESSIONS") for path in home.glob(f"{spelled}/*/*")} <= {"gateway.lock"}
    assert not list((home / "sessions").glob("*/*.DB")) and _whole(home)


@pytest.mark.platforms("posix")
def test_a_half_changed_home_is_not_backed_up_as_a_whole_one(home, capsys):
    """Reader N8: a quick snapshot and a full backup of a half-changed home were published as whole, and
    importing the backup said "Import complete" with the older session file under the newer ``state.db``."""
    archive = _heat_2_over_an_archive_of_heat_1(home)
    _import_killed_before_state_db(home, archive)
    snapshot = create_quick_snapshot(hermes_home=home)
    assert "HALF-CHANGED" in capsys.readouterr().out
    if snapshot is not None:
        files = json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text())["files"]
        assert "state.db" not in files and not [rel for rel in files if rel.startswith("sessions/")]
    from hermes_cli.backup_restore import ZipSessionUnit

    unit = ZipSessionUnit(home)
    unit._copied.add("")
    assert any("HALF-CHANGED" in line for line in unit.why(print))


def test_status_and_purge_say_what_is_set_aside(home, capsys):
    from hermes_cli import sessions_cmd_files

    _heat_2_over_an_archive_of_heat_1(home)
    door = _opened(home)[1]
    sessions_cmd_files._status(door, types.SimpleNamespace())
    sessions_cmd_files._purge(door, types.SimpleNamespace(dry_run=True))
    out = capsys.readouterr().out
    assert "set aside in sessions/.trash: 1 file(s)" in out and "half-changed: no" in out
    assert "there because a fold or a newer heat left it behind\twould delete" in out and len(_trash(home)) == 1
    sessions_cmd_files._purge(door, types.SimpleNamespace(dry_run=False))
    assert "1 file(s) set aside: deleted 1" in capsys.readouterr().out and _trash(home) == []


def test_a_home_with_no_session_file_to_bring_gets_the_write_of_state_db_as_it_was_before_session_files(home):
    """Every home goes through ``change_unit``, the default provider's too. With no session file to bring it adds
    nothing: what the write of ``state.db`` answers is passed on, what it raises is raised as it is, and no
    record is written (the differential against main, card t_7a997dfd round 5)."""
    from hermes_cli import backup_restore

    def full():
        assert _unfinished(home) is None
        raise OSError(28, "No space left on device")

    assert backup_restore.change_unit(home, None, [], lambda: False).value is False
    with pytest.raises(OSError) as raised:
        backup_restore.change_unit(home, None, [], full)
    assert not isinstance(raised.value, backup_restore.UnitError) and raised.value.errno == 28
    assert _unfinished(home) is None


def test_the_record_of_a_session_file_equals_the_registry_row_that_names_it(home):
    """The first reader's rig compares the two whole (``fullback f9``): with the file's version and mark made
    part of the record, 19 of 20 whole restores read as "restored over a half unit"."""
    _heated(home, "in heat 1")
    (named,) = _opened(home)[1].session_file_registry()
    assert _record(home) == named and _record(home).version is not None and named.version is None


def _damaged(home, byte: bytes) -> None:
    """The root page of ``messages`` in the home's ``state.db`` is garbage."""
    persistence_assembly.close_all_stores()
    with closing(sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)) as conn:
        page = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = 'messages'").fetchone()[0]
        size = conn.execute("PRAGMA page_size").fetchone()[0]
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    with open(home / "state.db", "r+b") as handle:
        handle.seek((page - 1) * size)
        handle.write(byte * size)


@pytest.mark.platforms("posix")
def test_a_state_db_that_cannot_be_read_is_never_taken_for_the_one_a_restore_brought(home):
    from hermes_cli import backup_restore

    _import_killed_before_state_db(home, _heat_2_over_an_archive_of_heat_1(home))
    path = home / backup_restore.UNIT_RECORD
    path.write_text(json.dumps({**json.loads(path.read_text()), "hash_incoming": backup_restore.UNREADABLE}))
    _damaged(home, b"\xff")
    with pytest.raises(backup_restore.UnitError, match="HALF-CHANGED"):
        backup_restore.finish_unit(home)
    assert _unfinished(home) is not None


def test_an_update_restore_that_failed_over_a_damaged_state_db_is_undone_and_the_next_one_runs(home, monkeypatch, capsys):
    """The update guard replaces a ``state.db`` that cannot be read. When its write failed (a full disk) the
    restore's own cleanup changed bytes of that file, and the home stayed half-changed for good: no digest of a
    damaged file equals another. Two unreadable ``state.db`` are the same side."""
    from hermes_cli import backup_restore, update_cmd_maint

    _heated(home, "in heat 1")
    snap_state = home / "state-snapshots" / create_quick_snapshot(hermes_home=home) / "state.db"
    assert _opened(home)[1].fold_session("one").status == "folded"
    _heated(home, "only in heat 2")  # another heat is live: the restore moves its file aside
    _damaged(home, b"\xff")
    assert backup_restore._state_hash(home / "state.db") == backup_restore.UNREADABLE

    def full(src, dst):
        _damaged(home, b"\xfe")  # what the failed write's cleanup does: other bytes, as unreadable
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(backup_restore, "_safe_restore_db", full)
        assert update_cmd_maint._restore_state_db_from_snapshot(home / "state.db", snap_state) is False
    assert "cannot be read as a store, as before" in capsys.readouterr().out and _unfinished(home) is None
    assert _file_texts(home)[-1] == "only in heat 2"  # back at its place
    assert update_cmd_maint._restore_state_db_from_snapshot(home / "state.db", snap_state) is True
    persistence_assembly.close_all_stores()
    assert _whole(home) and _file_texts(home) == ["before the heat", "in heat 1"] and _unfinished(home) is None
    assert sorted(_texts_of(path)[-1] for path in _trash(home, ".replaced"))[-1] == "only in heat 2"

