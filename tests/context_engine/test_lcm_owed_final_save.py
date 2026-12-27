"""The last save of a session that a held lock refused is stored by the next engine start (t_18e89bb6)."""

import json
import sqlite3

import pytest

from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.session_end_save import settle_owed_saves

_TURN = [{"role": "user", "content": "question"}, {"role": "assistant", "content": "answer"}]
_LAST = [{"role": "user", "content": "last question"}, {"role": "assistant", "content": "last answer"}]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


def _start(home, session_id):
    engine = LCMEngine(config=LCMConfig(database_path=str(home / "lcm.db")), hermes_home=str(home))
    engine.on_session_start(session_id, platform="cli", context_length=100_000)
    return engine


def _end_while_locked(home, messages):
    engine = _start(home, "ended")
    engine.ingest(_TURN)
    holder = sqlite3.connect(home / "lcm.db")
    holder.execute("BEGIN IMMEDIATE")
    engine.on_session_end("ended", messages)
    return engine, holder


def _stored(engine, session_id="ended"):
    return [row["content"] for row in engine._store.get_range(session_id)]


_ALL = ["question", "answer", "last question", "last answer"]


@pytest.mark.parametrize("next_session", ["ended", "another"])
def test_the_next_engine_start_stores_what_the_held_lock_refused(home, next_session):
    ended, holder = _end_while_locked(home, _TURN + _LAST)
    assert _stored(ended) == ["question", "answer"]
    ended.shutdown()
    holder.rollback()
    engine = _start(home, next_session)
    assert _stored(engine) == _ALL
    assert not list((home / "lcm.db.owed").iterdir())
    engine.shutdown()


def test_it_stays_owed_while_the_lock_is_still_held(home):
    waiting = _start(home, "waiting")
    ended, holder = _end_while_locked(home, _TURN + _LAST)
    settle_owed_saves(waiting._store)
    assert _stored(waiting) == ["question", "answer"]
    assert len(list((home / "lcm.db.owed").iterdir())) == 1
    holder.rollback()
    settle_owed_saves(waiting._store)
    assert _stored(waiting) == _ALL
    waiting.shutdown()
    ended.shutdown()


def test_a_session_that_went_on_does_not_get_the_rows_twice(home):
    ended, holder = _end_while_locked(home, _TURN + _LAST)
    holder.rollback()
    ended.ingest(_TURN + _LAST + [{"role": "user", "content": "still here"}])
    ended.shutdown()
    again = _start(home, "ended")
    again.ingest(_TURN + _LAST + [{"role": "user", "content": "still here"}])
    assert _stored(again) == [*_ALL, "still here"]
    again.shutdown()


def test_the_same_engine_going_on_after_another_one_settled_does_not_store_twice(home):
    ended, holder = _end_while_locked(home, _TURN + _LAST)
    holder.rollback()
    _start(home, "another").shutdown()
    ended.ingest(_TURN + _LAST + [{"role": "user", "content": "still here"}])
    assert _stored(ended) == [*_ALL, "still here"]
    ended.shutdown()


def test_a_deleted_session_is_not_brought_back(home):
    ended, holder = _end_while_locked(home, _TURN + _LAST)
    holder.rollback()
    ended._store.delete_session_messages("ended")
    ended.shutdown()
    engine = _start(home, "another")
    assert _stored(engine) == []
    engine.shutdown()


def test_the_owed_file_is_private(home):
    ended, holder = _end_while_locked(home, _TURN + _LAST)
    (mark,) = (home / "lcm.db.owed").iterdir()
    assert mark.stat().st_mode & 0o077 == 0 and mark.parent.stat().st_mode & 0o077 == 0
    assert [m["content"] for m in json.loads(mark.read_text())["messages"]] == _ALL[2:]
    holder.rollback()
    ended.shutdown()
