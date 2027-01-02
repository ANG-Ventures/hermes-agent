"""A queued follow-up runs inside the turn it waited behind. When it ends in an error, the error reply records that
follow-up, not only the message the turn was opened with (2 follow-ups were lost so on 2026-12-27)."""
import asyncio
import sqlite3
import time

import pytest

import gateway.run_turn_setup_guard as setup_guard
from agent.turn_failure_copy import FAILED_TURN_NOTICE, PARTIAL_FAILED_TURN_NOTICE
from gateway.config import GatewayConfig
from gateway.platforms.base import MessageEvent
from gateway.run_turn_persistence import FOLLOWUP_ROW_WAIT_S
from gateway.session import AsyncSessionStore, SessionStore, build_session_context
from gateway.session_transcript import TranscriptReadError
from persistence.core.errors import StoreContention
from persistence_assembly import close_stores_under, store_location
from tests.fixtures.storage_read import transcript_rows
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.test_queued_followup_processing_hooks import (
    HookRecordingAdapter, _install_fake_agent, _make_runner, _source,
)

CONTENTION = StoreContention("database is locked")
REFUSAL = RuntimeError("refused")


def _turn(tmp_path, monkeypatch, texts, *, fails, began=False, error=CONTENTION, look=None,
          locked=False, unresolved=False, opener_id=True, handle=True):
    """The turn *texts[0]* opens, with the others queued behind it; the one that reads *fails* ends in *error*, before
    its agent was made or (*began*) after that wrote its row. *look* replaces the error reply's look for a row.
    *locked*: another writer holds the database from the error until the reply is there. *unresolved*: the error is
    raised where the turn's model and credentials are resolved, which makes it a failed result. *opener_id* false: the
    opening message has no platform id, as a wake has none. *handle* false: the runner and its agents hold no session
    database, so no agent writes a row; the store can. Returns the ``(role, text, platform id)`` of each row the model
    reads next, the reply, and how long it took from the error."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    source = _source()
    entry = store.get_or_create_session(source)
    sid, key = entry.session_id, entry.session_key
    db = store._persistence_for_session_id(sid)
    seed_session(db, sid, "telegram")

    class Agent:
        def __init__(self, **_kwargs):
            self.tools = []

        def run_conversation(self, message, **kwargs):
            if not handle:
                return {"final_response": f"re: {message}", "messages": [], "api_calls": 1}
            seed_messages(db, sid, {"role": "user", "content": message, "platform_message_id": f"id-{message}",
                                    "display_metadata": kwargs.get("persist_user_display_metadata")})
            if message == fails:
                raise error
            seed_messages(db, sid, {"role": "assistant", "content": f"re: {message}"})
            return {"final_response": f"re: {message}", "messages": [], "api_calls": 1}

    _install_fake_agent(monkeypatch, tmp_path, Agent)
    adapter = HookRecordingAdapter()
    runner = _make_runner(adapter)
    runner.session_store, runner._async_session_store = store, AsyncSessionStore(store)
    runner._session_db = db if handle else None     # as in the gateway: the store's own handle

    async def emit(*_args, **_kwargs):
        return None
    runner.hooks.emit = emit
    runner._take_steer_before_eviction = runner._queue_steer_after_eviction = lambda *_a, **_k: None
    runner._evict_cached_agent = lambda *_a, **_k: None
    opener, *queued = (MessageEvent(text=text, source=source, message_id=f"id-{text}") for text in texts)
    if not opener_id:
        opener.message_id = None
    if queued:
        adapter._pending_messages[key] = queued[0]
    runner._session_state(key).conversation.queued_events.extend(queued[1:])
    runner._background_tasks = set()
    build = runner._run_agent_build_turn_context
    lock = sqlite3.connect(store_location(db.scope), isolation_level=None)
    failed_at = []

    def built(*args, **kwargs):
        if kwargs["message"] == fails:
            failed_at.append(time.monotonic())
            if locked:
                lock.execute("BEGIN IMMEDIATE")
            if look:
                monkeypatch.setattr(store, "has_input_owner", look)
            if unresolved:
                def resolve(**_kwargs):
                    raise error
                runner._resolve_session_agent_runtime = resolve
            elif not began:
                raise error
        return build(*args, **kwargs)
    runner._run_agent_build_turn_context = built
    monkeypatch.setattr("gateway.run_turn_context_overflow.is_content_policy_exception",
                        lambda raised, *_a: raised is REFUSAL)

    async def setup(*_args):
        prepared = runner._PreparedTurn([], "", opener.text, None, None, None, sid, "opener")
        tokens = runner._set_session_env(build_session_context(source, GatewayConfig(), entry, opener))
        return (source, entry, key, prepared, tokens, {}, (None, source)), None
    monkeypatch.setattr(setup_guard, "run_preagent_setup", setup)

    async def run():
        reply = await runner._handle_message_with_agent_admitted(opener, source, key, 0)
        took = time.monotonic() - failed_at[0]
        lock.close()
        await asyncio.gather(*runner._background_tasks)
        return reply, took
    reply, took = asyncio.run(run())
    rows = [(row["role"], row["content"], row["platform_message_id"]) for row in transcript_rows(db, sid)]
    close_stores_under(db.scope.profile_dir)
    return rows, reply, took


def _answered(text):
    return [("user", text, f"id-{text}"), ("assistant", f"re: {text}", None)]


def _failed(text, notice=PARTIAL_FAILED_TURN_NOTICE):
    return [("user", text, f"id-{text}"), ("assistant", notice, None)]


@pytest.mark.parametrize("began", [False, True], ids=["before it began", "after its row was written"])
@pytest.mark.parametrize("texts", [["one", "two"], ["one", "two", "three"]], ids=["one queued", "two queued"])
def test_a_follow_up_that_ends_in_an_error_is_one_row(tmp_path, monkeypatch, texts, began):
    rows, reply, _took = _turn(tmp_path, monkeypatch, texts, fails=texts[-1], began=began)
    assert rows == [row for text in texts[:-1] for row in _answered(text)] + _failed(texts[-1])
    assert PARTIAL_FAILED_TURN_NOTICE in reply


@pytest.mark.parametrize("began", [False, True], ids=["before it began", "after its row was written"])
def test_a_follow_up_is_one_row_when_the_look_for_it_fails(tmp_path, monkeypatch, began):
    """The contention that failed the follow-up fails the error reply's look too: the write looks again."""
    def look(session_id, *_args, **_kwargs):
        raise TranscriptReadError(session_id)
    rows, *_ = _turn(tmp_path, monkeypatch, ["one", "two"], fails="two", look=look, began=began)
    assert rows == _answered("one") + _failed("two")


def test_a_locked_database_does_not_hold_the_error_reply(tmp_path, monkeypatch):
    """The chat's next message waits for this reply. The row is written behind it, once the lock is gone."""
    rows, reply, took = _turn(tmp_path, monkeypatch, ["one", "two"], fails="two", locked=True)
    assert PARTIAL_FAILED_TURN_NOTICE in reply
    assert took < FOLLOWUP_ROW_WAIT_S + 2, f"the reply took {took:.1f} s: it waited for the database"
    assert rows == _answered("one") + _failed("two")


def test_a_refused_follow_up_takes_out_itself_and_not_the_turn_before_it(tmp_path, monkeypatch):
    rows, *_ = _turn(tmp_path, monkeypatch, ["one", "two"], fails="two", error=REFUSAL)
    assert rows == _answered("one")


def test_an_opening_message_that_fails_is_recorded_as_before(tmp_path, monkeypatch):
    rows, *_ = _turn(tmp_path, monkeypatch, ["one", "two"], fails="one")
    assert rows == _failed("one")


@pytest.mark.parametrize("texts", [["one"], ["one", "two"], ["one", "two", "three"]],
                         ids=["the opening message", "one queued", "two queued"])
def test_a_turn_whose_provider_cannot_be_resolved_is_one_row(tmp_path, monkeypatch, caplog, texts):
    """Nothing ran and no agent was made, so nobody but the gateway can write the message (t_ad308aa4)."""
    rows, reply, _took = _turn(tmp_path, monkeypatch, texts, fails=texts[-1], unresolved=True,
                               error=RuntimeError("no credentials"))
    spoken = [row for row in rows if row[0] != "session_meta"]
    assert spoken == [row for text in texts[:-1] for row in _answered(text)] + _failed(texts[-1], FAILED_TURN_NOTICE)
    assert FAILED_TURN_NOTICE in reply
    assert not [record for record in caplog.records if record.levelname == "ERROR"], "the turn ends as a failed result"
    warned = [record.getMessage() for record in caplog.records
              if record.name.startswith("gateway") and record.levelname == "WARNING"]
    assert len(warned) == 1 and warned[0].startswith("Model resolution failed for session")


def test_an_answered_wake_is_not_written_again_for_the_follow_up_behind_it(tmp_path, monkeypatch):
    """A wake has no platform id to be found by: writing "the turn's message" for the follow-up would repeat it."""
    rows, *_ = _turn(tmp_path, monkeypatch, ["one", "two"], fails="two", unresolved=True, opener_id=False)
    assert [row for row in rows if row[0] != "session_meta"] == _answered("one") + _failed("two", FAILED_TURN_NOTICE)


@pytest.mark.parametrize("opener_id", [True, False], ids=["a message", "a wake"])
@pytest.mark.parametrize("handle", [False, True], ids=["its agent wrote no row", "its agent wrote its row"])
def test_the_turn_before_an_unresolved_follow_up_is_one_row(tmp_path, monkeypatch, handle, opener_id):
    """An agent without a session database answers and writes nothing: the gateway then writes the opening message too,
    before the follow-up. One that wrote its row gets no second one."""
    rows, *_ = _turn(tmp_path, monkeypatch, ["one", "two"], fails="two", unresolved=True, error=RuntimeError("no credentials"),
                     handle=handle, opener_id=opener_id)
    opener = _answered("one") if handle else [("user", "one", "id-one" if opener_id else None)]
    assert [row for row in rows if row[0] != "session_meta"] == opener + _failed("two", FAILED_TURN_NOTICE)
