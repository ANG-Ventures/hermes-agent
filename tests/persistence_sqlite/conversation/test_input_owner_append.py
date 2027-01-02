"""The look for an accepted input's row and its insert are one step (t_424b3ad8): a row another writer commits after the
read that comes before the writer is taken is still found, and when that read fails the insert's transaction reads all."""
import sqlite3

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import input_owner
from persistence.sqlite.conversation._store.messages import append_message
from persistence.sqlite.conversation._store.sessions import create_session, end_session


def _write(db, session="child", mark="m1"):
    return append_message(db, session, "user", "x", display_metadata={"gateway_input_owner": mark},
                          unless=input_owner.input_owner_check(db, session, mark, False))


@pytest.fixture
def db(tmp_path):
    db = StoreHolder(tmp_path / "state.db")
    create_session(db, "parent", "cli")
    yield db
    db.close()


def _compressed(db):
    end_session(db, "parent", "compression")
    create_session(db, "child", "cli", parent_session_id="parent")


def test_a_row_committed_after_the_read_is_found_by_the_insert(db, tmp_path):
    _compressed(db)
    other = StoreHolder(tmp_path / "state.db")
    try:
        check = input_owner.input_owner_check(db, "child", "m1", False)
        assert _write(other)
        assert append_message(db, "child", "user", "x", display_metadata={"gateway_input_owner": "m1"}, unless=check) == 0
    finally:
        other.close()


def test_when_the_read_fails_the_insert_reads_the_sessions_it_continues(db, monkeypatch):
    assert _write(db, "parent")
    _compressed(db)

    def refused(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(input_owner, "_precheck_lineage", refused)
    assert _write(db) == 0
    assert _write(db, mark="m2")
