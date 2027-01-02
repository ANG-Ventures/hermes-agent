"""The control-socket verb ``note`` (t_56947415): one line in a chat's record, between its turns, no turn started.

Real: the handler, session store and state.db, a ``BasePlatformAdapter``'s session tasks and guard, the host pin and
placed files. What the model is sent is proved in ``tests/e2e/core/chaos/test_gateway_note.py``.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
import run_agent  # noqa: F401 -- bootstrap recovery before the per-test home-I/O guard

from gateway import host_pin
from gateway import session_note as sn
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource, SessionStore
from persistence.conversation.messages import NewMessage
from tests.waiting import async_wait_until

HOST, LINE = "host-a", "[job ok] land-1: merged"


class Adapter(BasePlatformAdapter):
    def __init__(self):
        super().__init__(config=PlatformConfig(enabled=True), platform=Platform.DISCORD)

    async def connect(self, *, is_reconnect=False):
        return True

    async def disconnect(self):
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=True, message_id="1")

    async def get_chat_info(self, chat_id):
        return {"name": chat_id, "type": "group"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr("gateway.run._hermes_home", home)
    monkeypatch.setattr(sn, "RETRY_S", 0.02)
    store = SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())
    source = SessionSource(platform=Platform.DISCORD, chat_id="100", chat_type="group", user_id="7")
    chat = store.get_or_create_session(source)
    store.persistence.messages.append(chat.session_id, NewMessage(role="user", content="start the job"))
    store.persistence.messages.append(chat.session_id, NewMessage(role="assistant", content="started"))
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig()
    adapter = Adapter()
    adapter.gateway_runner = runner
    runner.adapters = {Platform.DISCORD: adapter}
    runner.session_store = store
    runner._active_profile_name = lambda: "default"
    runner._agent_cache_lock = threading.Lock()
    agent = SimpleNamespace(session_id=chat.session_id)
    count = store.persistence.sessions.get(chat.session_id).message_count
    runner._agent_cache = {chat.session_key: (agent, "sig", count, chat.session_id)}
    out = SimpleNamespace(home=home, store=store, source=source, chat=chat, runner=runner, adapter=adapter, agent=agent,
                          state=sn.new_state())
    _config(out)
    yield out
    store.close_all_db_handles()


def _config(env, extra=""):
    (env.home / "config.yaml").write_text(f"gateway:\n  control_note: true\n{extra}", encoding="utf-8")


def _params(**kw):
    return {"platform": "discord", "chat_id": "100", "chat_type": "group", "user_id": "7", "text": LINE, **kw}


def _rows(env):
    return [(r.role, r.content) for r in env.store.persistence.messages.read_transcript(env.chat.session_id)]


def _place(env, where):
    (env.home / host_pin.PLACED_FILE).write_text(json.dumps({env.chat.session_id: where}), encoding="utf-8")


def _save(env, note_id="n1", text=LINE, age=0.0):
    env.state.put_handback(note_id, {"session_key": env.chat.session_key, "text": text, "created_at": time.time() - age})


def _write_owed(env):
    return asyncio.run(sn.write_owed(env.runner, env.state))


def _with_verb(env, body):
    """Run ``body(send)`` beside the real loop; ``send(**params)`` is one request on a socket executor's thread."""
    async def go():
        handler = sn.verb(env.runner, asyncio.get_running_loop())
        await asyncio.sleep(0)   # the writing loop starts: an answer that is already there does not yield to it
        try:
            return await body(lambda **kw: asyncio.to_thread(handler, _params(**kw)))
        finally:
            tasks = list(env.runner._background_tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    return asyncio.run(go())


def test_an_idle_chat_gets_the_line_as_a_user_row_and_keeps_its_cached_agent(env):
    async def body(send):
        assert await send() == {"written": True}
        await async_wait_until(lambda: env.state.handbacks() == {})
    _with_verb(env, body)
    assert _rows(env)[-1] == ("user", LINE)
    cached = env.runner._agent_cache[env.chat.session_key]
    assert cached[0] is env.agent
    assert cached[2] == env.store.persistence.sessions.get(env.chat.session_id).message_count


@pytest.mark.parametrize("params, reason", [
    ({"text": "x" * 401}, "over 400 characters"),
    ({"text": "  "}, "text are required"),
    ({"chat_id": "999"}, "no session for that chat"),
    ({"chat_type": ""}, "chat_type is required"),
    ({"platform": "telegram"}, "no connected telegram adapter"),
])
def test_a_refusal_names_its_reason_and_saves_nothing(env, params, reason):
    async def body(send):
        return await send(**params)
    answer = _with_verb(env, body)
    assert answer["written"] is False and reason in answer["error"]
    assert env.state.handbacks() == {} and len(_rows(env)) == 2


def test_it_ships_off(env):
    (env.home / "config.yaml").write_text("{}\n", encoding="utf-8")

    async def body(send):
        return await send()
    assert _with_verb(env, body) == {"written": False, "error": "gateway.control_note is off"}


def test_a_request_the_gateway_was_too_slow_for_is_never_written(env, monkeypatch):
    monkeypatch.setattr("gateway.control_socket.WAKE_SERVER_TIMEOUT", 0.05)

    async def body(send):
        hold = asyncio.Event()

        async def slow(*_a):
            await hold.wait()
        monkeypatch.setattr(sn, "accept", slow)
        answer = await send()
        hold.set()
        await asyncio.sleep(0)
        return answer
    assert _with_verb(env, body)["written"] is False
    assert env.state.handbacks() == {}


@pytest.mark.parametrize("arrange, named", [
    (lambda env: _place(env, HOST), HOST),
    (lambda env: _place(env, host_pin.LEFT), "a pool computer"),
    (lambda env: (_config(env, "placement:\n  sessions: fabric\n"),
                  host_pin.set_session_pin(env.store, env.chat.session_key, HOST)), HOST),
])
def test_a_chat_on_or_pinned_to_a_pool_computer_is_refused_by_name(env, arrange, named):
    arrange(env)

    async def body(send):
        return await send()
    answer = _with_verb(env, body)
    assert answer["written"] is False and f"runs on {named}" in answer["error"]
    assert env.state.handbacks() == {} and len(_rows(env)) == 2


def test_a_chat_placed_after_the_line_was_accepted_is_told_it_is_unseen(env):
    _save(env)
    _place(env, HOST)
    assert _write_owed(env) is False
    assert _rows(env)[-1] == ("user", LINE)
    assert [host for _id, host in host_pin.unseen(env.home, env.chat.session_id)] == [HOST]


def test_a_chat_pinned_after_the_line_was_accepted_keeps_it_waiting(env):
    _save(env)
    _config(env, "placement:\n  sessions: fabric\n")
    host_pin.set_session_pin(env.store, env.chat.session_key, HOST)
    assert _write_owed(env) is True and len(_rows(env)) == 2
    host_pin.clear(env.store, env.chat.session_key)
    assert _write_owed(env) is False and _rows(env)[-1] == ("user", LINE)


def _resume_in_another_chat(env, monkeypatch):
    """An admin's ``/resume --all`` of the chat's session in chat 200; returns that chat's entry."""
    there = replace(env.source, chat_id="200")
    env.store.get_or_create_session(there)
    monkeypatch.setattr(env.runner, "_resume_caller_is_admin", lambda _source: True)
    text = f"/resume --all {env.chat.session_id}"
    asyncio.run(env.runner._handle_resume_command(MessageEvent(text=text, source=there)))
    other = env.store.get_or_create_session(there)
    assert other.session_id == env.chat.session_id
    return other


def test_a_line_saved_before_its_session_was_resumed_in_another_chat_is_not_written_there(env, monkeypatch):
    _save(env)
    other = _resume_in_another_chat(env, monkeypatch)
    assert _write_owed(env) is True and len(_rows(env)) == 2
    env.store.reset_session(other.session_key)      # /new there: the session is the first chat's alone again
    assert _write_owed(env) is False and _rows(env)[-1] == ("user", LINE)


def test_a_line_follows_its_own_chat_out_of_a_shared_session(env, monkeypatch):
    _save(env)
    _resume_in_another_chat(env, monkeypatch)
    fresh = env.store.reset_session(env.chat.session_key)
    assert _write_owed(env) is False and len(_rows(env)) == 2
    assert [r.content for r in env.store.persistence.messages.read_transcript(fresh.session_id)] == [LINE]


def test_a_chat_whose_session_another_chat_runs_too_is_refused(env, monkeypatch):
    _resume_in_another_chat(env, monkeypatch)

    async def body(send):
        return await send()
    answer = _with_verb(env, body)
    assert answer == {"written": False, "error": "another chat runs that chat's session too"}
    assert env.state.handbacks() == {} and len(_rows(env)) == 2


def _message(env, text):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=env.source, message_id=text)


def test_a_line_that_arrives_while_a_turn_is_starting_waits_for_it(env):
    """The turn has the chat's guard but no runner slot and no lease yet, and has not read its history."""
    async def body(send):
        release = asyncio.Event()

        async def turn(_event):
            await release.wait()
            assert not env.runner._is_session_running(env.chat.session_key)
            env.store.persistence.messages.append(env.chat.session_id, NewMessage(role="assistant", content="the turn"))

        env.adapter.set_message_handler(turn)
        await env.adapter.handle_message(_message(env, "go"))
        assert await send() == {"written": True}
        for _ in range(5):
            assert await sn.write_owed(env.runner, env.state) is True
        assert len(_rows(env)) == 2
        release.set()
        await async_wait_until(lambda: env.state.handbacks() == {})
    _with_verb(env, body)
    assert [text for _role, text in _rows(env)][2:] == ["the turn", LINE]


def test_a_message_that_arrives_while_the_line_is_written_reads_it(env, monkeypatch):
    async def go():
        seen, writing, real = [], threading.Event(), sn._append
        release = threading.Event()

        def slow(*args):
            writing.set()
            assert release.wait(10)
            return real(*args)

        async def turn(_event):
            seen.append(_rows(env)[-1])

        monkeypatch.setattr(sn, "_append", slow)
        env.adapter.set_message_handler(turn)
        _save(env)
        task = asyncio.create_task(sn.write_owed(env.runner, env.state))
        await asyncio.to_thread(writing.wait, 10)
        await env.adapter.handle_message(_message(env, "go"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert seen == []       # its turn did not start beside the write
        release.set()
        await task
        await async_wait_until(lambda: seen)
        return seen
    assert asyncio.run(go()) == [("user", LINE)]


def test_a_line_waits_while_a_message_is_queued(env):
    _save(env)
    queued = env.runner._session_state(env.chat.session_key).conversation.queued_events
    queued.append(_message(env, "next"))
    assert _write_owed(env) is True and len(_rows(env)) == 2
    queued.clear()
    assert _write_owed(env) is False and _rows(env)[-1] == ("user", LINE)


def test_a_message_queued_while_the_profile_is_bound_keeps_the_line_waiting(env, monkeypatch):
    """Binding the chat's profile awaits; a message queued meanwhile must still be seen."""
    _save(env)
    queued = env.runner._session_state(env.chat.session_key).conversation.queued_events

    @contextlib.asynccontextmanager
    async def binding(_source):
        queued.append(_message(env, "next"))
        yield

    monkeypatch.setattr(env.runner, "_async_profile_scope_for_source", binding)
    assert _write_owed(env) is True and len(_rows(env)) == 2


def test_the_saved_line_is_made_durable_before_the_answer(env, monkeypatch):
    synced = []
    monkeypatch.setattr(sn, "fsync_directory", lambda path: synced.append((path, env.state.path.exists())))

    async def body(send):
        assert await send() == {"written": True}
        assert synced == [(env.state.path.parent, True)]
    _with_verb(env, body)


def test_a_crash_between_the_row_and_the_state_write_does_not_repeat_the_line(env, monkeypatch):
    _save(env, "n1", "first", age=2)
    _save(env, "n2", "second", age=1)
    monkeypatch.setattr(env.state, "drop_handback", lambda _id: (_ for _ in ()).throw(OSError(28, "no space")))
    with pytest.raises(OSError):
        _write_owed(env)
    env.state = sn.new_state()      # the next process reads the file
    assert set(env.state.handbacks()) == {"n1", "n2"}
    assert _write_owed(env) is False
    assert [text for _role, text in _rows(env)][2:] == ["first", "second"]


def test_a_line_nobody_could_take_is_kept_as_a_dead_letter(env):
    env.state.put_handback("n1", {"session_key": "gone", "text": LINE, "created_at": time.time() - sn.GIVE_UP_S - 1})
    assert _write_owed(env) is False
    assert env.state.handbacks() == {} and env.state.dead_letters()["n1"]["text"] == LINE


def test_a_line_that_cannot_be_written_is_looked_at_less_often_until_a_new_line_comes(env, monkeypatch):
    fast, slow, clock, pauses, real = 0.021, 0.031, [0.0], [], asyncio.wait_for
    monkeypatch.setattr(sn, "RETRY_S", fast)
    monkeypatch.setattr(sn, "SLOW_RETRY_S", slow)
    monkeypatch.setattr(sn, "time", SimpleNamespace(time=time.time, monotonic=lambda: clock[0]))

    async def wait_for(awaitable, timeout):
        if timeout in (fast, slow):
            pauses.append(timeout)
        return await real(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    env.state.put_handback("gone", {"session_key": "gone", "text": LINE, "created_at": time.time()})

    async def body(send):
        await async_wait_until(lambda: len(pauses) >= 3)
        assert set(pauses) == {fast}
        clock[0] = sn.FAST_FOR_S + 1
        await async_wait_until(lambda: pauses[-1] == slow)
        assert await send() == {"written": True}
        await async_wait_until(lambda: pauses[-1] == fast)
        await async_wait_until(lambda: set(env.state.handbacks()) == {"gone"})
    _with_verb(env, body)
    assert _rows(env)[-1] == ("user", LINE)
