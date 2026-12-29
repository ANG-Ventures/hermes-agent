"""A quick snapshot takes each session's own SQLite file with ``state.db`` (card t_9efd679a, reader F1b): while a
session is in its file, ``state.db`` lacks every turn since it went there."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli.backup import create_quick_snapshot, restore_quick_snapshot
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home, session_files_lab  # noqa: F401 -- autouse here too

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
