"""An append keeps the session's list recency with work that does not grow with the batch (t_bf71cab6).

Every statement gives up the GIL, and the writer then waits for the process's other busy threads to get it back, with
the state.db writer mutex held. At normal priority beside 6 busy threads (macOS, the gateway's case) one append held it
296 ms on average with this work done per message, 218 ms with it done once.
"""

import sys

import pytest

from persistence.sqlite import _last_active
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._last_active import _expected_effective_last_active
from persistence.sqlite.conversation._store import messages as message_store
from persistence.sqlite.conversation._store.messages import append_messages_batch
from persistence.sqlite.conversation._store.sessions import create_session


@pytest.fixture()
def db(tmp_path):
    handle = StoreHolder(tmp_path / "state.db")
    create_session(handle, "s", "test")
    yield handle
    handle.close()


def _rows(*stamps):
    return [{"role": "user" if i % 2 else "assistant", "content": f"m{at}", "timestamp": at}
            for i, at in enumerate(stamps)]


def _recency(db):
    return db._read_one("SELECT effective_last_active FROM sessions WHERE id = 's'")[0]


def _recency_statements(db, monkeypatch, rows, **kwargs):
    """How many statements ``_last_active.py`` runs during one append of *rows*."""
    connection, count = type(db._conn), [0]
    execute = connection.execute

    def counted(self, *args):
        count[0] += sys._getframe(1).f_code.co_filename == _last_active.__file__
        return execute(self, *args)

    with monkeypatch.context() as patch:
        patch.setattr(connection, "execute", counted)
        append_messages_batch(db, "s", rows, **kwargs)
    return count[0]


@pytest.mark.parametrize("recompute", [False, True])
def test_recency_work_of_an_append_does_not_grow_with_the_batch(db, monkeypatch, recompute):
    append_messages_batch(db, "s", _rows(100.0))
    one = _recency_statements(db, monkeypatch, _rows(200.0), recompute_last_active=recompute)
    many = _recency_statements(db, monkeypatch, _rows(*(300.0 + i for i in range(12))), recompute_last_active=recompute)
    assert one == many <= 5
    assert _recency(db) == _expected_effective_last_active(db._conn, "s") == 311.0


@pytest.mark.parametrize("recompute", [False, True])
@pytest.mark.parametrize("stamps", [(700.0,), (700.0, 800.0), (800.0, 700.0, 750.0)])
def test_a_first_batch_older_than_its_session_row_sets_the_newest_message_time(db, stamps, recompute):
    append_messages_batch(db, "s", _rows(*stamps), recompute_last_active=recompute)
    assert _recency(db) == _expected_effective_last_active(db._conn, "s") == max(stamps)


def test_a_failed_recompute_still_moves_the_recency_forward(db, monkeypatch):
    append_messages_batch(db, "s", _rows(100.0))

    def fail(*_args):
        raise RuntimeError("recompute failed")

    monkeypatch.setattr(message_store, "_recompute_effective_last_active_for_session", fail)
    assert append_messages_batch(db, "s", _rows(200.0, 300.0), recompute_last_active=True) == 2
    assert _recency(db) == 300.0


def test_a_message_is_stored_when_the_recompute_and_its_fallback_both_fail(db):
    """``recompute_last_active=True`` promises that a recency failure never undoes the append."""
    db._conn.execute(
        "CREATE TRIGGER refuse_recency BEFORE UPDATE OF effective_last_active ON sessions WHEN OLD.message_count > 0 "
        "BEGIN SELECT RAISE(ABORT, 'recency refused'); END")
    assert append_messages_batch(db, "s", _rows(100.0), recompute_last_active=True) == 1
    assert [row[0] for row in db._read_all("SELECT content FROM messages WHERE session_id = 's'")] == ["m100.0"]
    assert db._read_one("SELECT message_count FROM sessions WHERE id = 's'")[0] == 1
