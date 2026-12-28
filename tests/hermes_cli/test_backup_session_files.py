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
        assert door.sweep_session_files(now=time.time() + days * session_file.TRASH_KEEP_S) == {"trashed": 0, "deleted": 0}
    assert path.exists() and door.heat_session("one").status == "adopted" and door.fold_session("one").status == "folded"
    assert _texts(home) == ["before the heat", "since the heat 0", "since the heat 1"]
