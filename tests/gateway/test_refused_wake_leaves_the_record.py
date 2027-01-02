"""A wake the provider refused is taken out of the conversation by its own row, never by "the newest user turn":
that skips notifications, so it took out an earlier message of the user and its answer, or found none at all."""
import asyncio
import logging
from types import SimpleNamespace

import pytest

from agent.conversation_loop import _content_policy_blocked_result
from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.run_turn_runner import TurnRunner
from gateway.session import AsyncSessionStore, SessionSource, SessionStore
from gateway.turn_context import TurnContext
from persistence_assembly import close_stores_under
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages
from tests.gateway.test_local_viewer_events_submit import _gateway_runner, _RecordingAgent

WAKE = {"role": "user", "content": "a wake", "display_kind": "internal_notification"}
REFUSED = {"role": "user", "content": "the refused wake", "display_kind": "internal_notification"}
ANSWER = {"role": "assistant", "content": "an answer"}


@pytest.mark.parametrize("named", [True, False], ids=["the agent names the row", "no row is named"])
@pytest.mark.parametrize("earlier", [{"role": "user", "content": "a question"}, WAKE], ids=["a user's", "a wake's"])
def test_a_refused_wake_is_taken_out_and_the_turn_before_it_stays(tmp_path, caplog, earlier, named):
    store = SessionStore(tmp_path / "sessions", GatewayConfig())
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="c", user_id="u")
    entry = store.get_or_create_session(source)
    sid = entry.session_id
    db = store._persistence_for_session_id(sid)
    seed_messages(db, sid, earlier, ANSWER)

    class Refused(_RecordingAgent):
        _session_db = object()      # it writes its own rows

        def run_conversation(self, message, **_kwargs):
            [row] = seed_messages(db, sid, REFUSED)
            return _content_policy_blocked_result(
                [], 1, final_response="refused", error_detail="x", boundary_row_id=row if named else None)

    result = TurnRunner(_gateway_runner(), TurnContext(
        source=source, message=REFUSED["content"], history=[], session_id=sid, session_key=entry.session_key,
        user_config={}, AIAgent=Refused, resolve_display_setting=lambda *_a: False, _run_still_current=lambda: True,
        _hooks_ref=SimpleNamespace(loaded_hooks=False))).run_sync()

    async def nothing(*_a, **_k):
        return None
    writer = object.__new__(GatewayRunner)
    writer.session_store, writer._session_db = store, object()
    writer._async_session_store = AsyncSessionStore(store)
    writer._refresh_agent_cache_message_count = nothing
    writer._evict_cached_agent = writer._take_steer_before_eviction = writer._queue_steer_after_eviction = (
        lambda *_a, **_k: None)
    with caplog.at_level(logging.WARNING, "gateway.run"):
        asyncio.run(writer._hmwa_persist_turn_transcript(
            event=MessageEvent(text=REFUSED["content"], source=source, internal=True), source=source,
            session_entry=entry, session_key=entry.session_key, agent_result=result, agent_messages=result["messages"],
            prepared=writer._PreparedTurn([], "", REFUSED["content"], None, None, None, sid, "o"),
            response="refused", agent_failed_early=True, hidden_reasoning_incomplete=False,
            is_context_overflow_failure=False))
    left = [m["content"] for m in conversation(db, sid) if m["role"] != "session_meta"]
    close_stores_under(db.scope.profile_dir)
    if named:
        assert left == [earlier["content"], ANSWER["content"]]
        assert not caplog.records
    else:
        assert "names no row" in caplog.text, "a guess at the refused turn is not silent"
