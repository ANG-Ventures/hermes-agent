"""/retry keeps the notices that arrived after the last typed message (t_77da7011).

Real handler, session store and state.db, with and without a session authority; only the turn itself is replaced.
"""
import asyncio

import pytest

from gateway.platforms.event import MessageEvent, MessageType
from persistence.conversation.messages import NewMessage
from tests.gateway import test_retry_authority_refusal as refusal, test_session_note as notes
from tests.gateway.test_retry_authority_refusal import _admitting_exchange, _queued_texts, _retry
from tests.gateway.test_retry_replacement import ALL_ROWS, _composite_carrier
from tests.gateway.test_session_note import LINE, _save, _write_owed
from tests.waiting import async_wait_until

env, served = notes.env, refusal.served  # fixtures
ASK, CALL = "start the job", [{"id": "c1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]


def _add(env, *rows):
    for role, content, *more in rows:
        env.store.persistence.messages.append(
            env.chat.session_id, NewMessage(role=role, content=content, **(more[0] if more else {})))


def _archived(store, session_id):
    messages = store._persistence_for_session_id(session_id).messages
    live = {m.id for m in messages.read_transcript(session_id)}
    return [m.content for m in messages.read_transcript(session_id, ALL_ROWS) if m.id not in live]


def _ask_note(env, text, ask_id="1"):
    return env.store.persistence.messages.append_completion_note(
        env.chat.session_id, f"session-ask:{ask_id}", text, "internal_notification", {})


def _stored(env):
    return [(m["role"], m["content"]) for m in env.store.load_transcript_rows(env.chat.session_id)]


def _sent_by_retry(env):
    """Run /retry; the text it re-sends. The re-sent turn stores its message and an answer, as a real one does."""
    sent = []

    async def turn(event):
        sent.append(event.text)
        sent.append([m["content"] for m in env.store.load_transcript(env.chat.session_id)])
        _add(env, ("user", event.text), ("assistant", "again"))
        return "ok"

    env.runner._handle_message = turn
    event = MessageEvent(text="/retry", message_type=MessageType.TEXT, source=env.source)
    assert asyncio.run(env.runner._handle_retry_command(event)) == "ok"
    return sent


def test_a_control_note_stays_and_is_in_the_retry_request(env):
    _save(env)
    _write_owed(env)
    text, history = _sent_by_retry(env)
    assert text == ASK and history == [LINE]
    assert _stored(env) == [("user", LINE), ("user", ASK), ("assistant", "again")]


def test_a_second_retry_does_not_send_the_note_as_the_persons_words(env):
    _ask_note(env, LINE)
    _sent_by_retry(env)
    text, history = _sent_by_retry(env)
    assert text == ASK and history == [LINE]
    assert _stored(env) == [("user", LINE), ("user", ASK), ("assistant", "again")]


def test_a_kept_note_worded_like_a_process_notice_does_not_hide_the_question(env):
    line = "[IMPORTANT: Background process proc_1 finished]"
    _ask_note(env, line)
    assert [_sent_by_retry(env) for _ in range(2)] == [[ASK, [line]]] * 2
    assert _stored(env) == [("user", line), ("user", ASK), ("assistant", "again")]


def test_notes_keep_their_order_and_identity(env):
    _ask_note(env, "first", "1")
    _ask_note(env, "second", "2")
    _sent_by_retry(env)
    assert _stored(env)[:2] == [("user", "first"), ("user", "second")]
    _ask_note(env, "second", "2")   # the writer's repeat after a crash still finds its row
    assert [text for _role, text in _stored(env)].count("second") == 1


@pytest.mark.parametrize("meta", [False, True], ids=["later turn", "behind the first answer's session_meta"])
def test_a_notice_that_had_its_own_turn_stays_with_its_answer(env, meta):
    notice = {"display_kind": "process_complete"}
    if meta:
        _add(env, ("session_meta", ""))
    _add(env, ("user", "job done", notice), ("assistant", "", {"tool_calls": CALL}),
         ("tool", "merged", {"tool_call_id": "c1", "tool_name": "terminal"}), ("assistant", "I merged it"))
    assert _sent_by_retry(env)[0] == ASK
    assert _stored(env)[:4] == [("user", "job done"), ("assistant", ""), ("tool", "merged"), ("assistant", "I merged it")]


def test_the_rest_of_an_unfinished_answer_still_goes(env):
    _add(env, ("user", "second ask"), ("assistant", "", {"tool_calls": CALL}),
         ("tool", "out", {"tool_call_id": "c1", "tool_name": "terminal"}))
    _ask_note(env, LINE)
    _add(env, ("assistant", "old answer"))
    assert _sent_by_retry(env)[0] == "second ask"
    assert _stored(env) == [("user", ASK), ("assistant", "started"), ("user", LINE),
                            ("user", "second ask"), ("assistant", "again")]


def test_a_note_behind_an_unanswered_message_is_kept_once(env):
    _add(env, ("user", "second ask"))
    _ask_note(env, LINE)
    assert _sent_by_retry(env)[0] == "second ask"
    assert [text for _role, text in _stored(env)] == [ASK, "started", LINE, "second ask", "again"]


def test_a_compacted_chat_keeps_its_summary_and_the_note(env):
    _add(env, ("user", _composite_carrier()["content"]), ("assistant", "failed answer"))
    _ask_note(env, LINE)
    assert _sent_by_retry(env)[0] == "REAL ASK"
    rows = env.store.load_transcript_rows(env.chat.session_id)[2:]
    assert [m["content"] for m in rows[1:]] == [LINE, "REAL ASK", "again"]
    assert rows[0]["display_kind"] == "hidden" and "old task" in rows[0]["content"]
    assert "REAL ASK" not in rows[0]["content"]
    assert "failed answer" in _archived(env.store, env.chat.session_id)


@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_chat_queue")
@pytest.mark.parametrize("ask, text", [("retry me", "retry me"), (_composite_carrier()["content"], "REAL ASK")],
                         ids=["plain", "compacted"])
async def test_a_rewrite_committed_by_the_admission_keeps_the_note(served, ask, text):
    runner, root = served
    source, sid, authority = await _admitting_exchange(
        runner, root, [{"role": "user", "content": ask}, {"role": "assistant", "content": "old answer"}])
    runner.session_store._persistence_for_session_id(sid).messages.append_completion_note(
        sid, "control-note:1", LINE, "internal_notification", {})
    retry = asyncio.ensure_future(_retry(runner, root, source))     # its admitted turn is held, so it never returns
    await async_wait_until(lambda: _queued_texts(authority, sid))
    assert _queued_texts(authority, sid) == [text]
    stored = [m["content"] for m in runner.session_store.load_transcript_rows(sid)]
    assert stored[-1] == LINE and "old answer" not in stored and len(stored) == (1 if ask == text else 2)
    assert ("old answer" in _archived(runner.session_store, sid)) == (ask != text)   # a carrier's exchange is archived
    retry.cancel()
