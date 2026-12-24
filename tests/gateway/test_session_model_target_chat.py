"""session_model with ``target``: the owner, in one chat, switches ANOTHER chat of the same gateway (t_7f192f9d).

Real tool, real adapter session tasks, real ``/model`` and ``/reasoning`` handlers, real SessionStore and
chat-model-pins.sqlite3, real allowlist check; only ``switch_model`` (the catalogue lookup) is stubbed.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.config import Platform
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.gateway.test_model_switch_reply_first import _Harness, _drained, _switched
from tests.gateway.test_turn_lease_flush_window import _wait_for as _wait_5s

OWNER, LOOPER = "u1", "-100777"
ASK = "put the looper channel on gpt-5.5 at high effort"
SET = {"action": "set", "model": "gpt-5.5", "effort": "high"}


async def _wait_for(predicate, what):
    await _wait_5s(predicate, what, timeout=60.0)  # a real /model takes seconds on a loaded host


def _src(chat_id="12345", user_id=OWNER, **kw):
    kw.setdefault("chat_type", "dm" if chat_id == "12345" else "group")
    return SessionSource(platform=Platform.TELEGRAM, chat_id=chat_id, user_id=user_id, **kw)


def _event(text, source, **kw):
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id=text, **kw)


class _Rig(_Harness):
    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
        monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", OWNER)
        self.db.release.set()
        runner = self.runner
        self.args, self.outs, self.hold = SET, [], None
        self.pins = tmp_path / "sessions" / "chat-model-pins.sqlite3"

        async def handler(event):
            if event.get_command() == "model":
                return await runner._handle_model_command(event)
            if event.get_command() == "reasoning":
                return await runner._handle_reasoning_command(event)
            key = runner._session_key_for_source(event.source)
            if event.text == "long turn":
                self.hold = asyncio.Event()
                await self.hold.wait()
            elif event.source.chat_id == "12345":
                runner._running_agents[key] = SimpleNamespace(_turn_user_row={"content": event.text})
                runner._gateway_loop = asyncio.get_running_loop()
                self.outs.append(await asyncio.to_thread(self._tool, key, event.source.user_id))
                runner._running_agents.pop(key, None)
            model, _runtime = runner._resolve_session_agent_runtime(source=event.source, session_key=key)
            effort = (runner._resolve_session_reasoning_config(source=event.source, session_key=key) or {}).get("effort")
            self.turns.append((event.text, model, effort))
            return f"answer {event.text}"

        self.adapter.set_message_handler(handler)
        self.adapter.gateway_runner = runner  # as start() wires it: the adapter drains kept settings through it

    def _tool(self, key, user_id):
        from gateway.session_context import clear_session_vars, set_session_vars
        from tools.registry import registry
        import tools.session_model_tool  # registers the tool

        tokens = set_session_vars(session_key=key, cron_session="", user_id=user_id, platform="telegram")
        try:
            with patch("gateway.run._gateway_runner_ref", return_value=self.runner):
                return json.loads(registry.dispatch("session_model", self.args))
        finally:
            clear_session_vars(tokens)

    async def chat(self, source):
        return (await self.runner.async_session_store.get_or_create_session(source)).session_key

    async def ask(self, text=ASK, user_id=OWNER, **args):
        """One turn in the calling chat whose agent calls the tool; returns the tool's result."""
        self.args = {**SET, **args}
        n = len(self.outs)
        await self.chat(_src(user_id=user_id))
        await self.adapter.handle_message(_event(text, _src(user_id=user_id)))
        await _wait_for(lambda: len(self.outs) > n, "the tool result")
        return self.outs[-1]

    def pinned(self, key):
        return (self.runner.session_store.get_model_override(key) or {}).get("model")

    def assert_nothing_written(self, *keys):
        assert not self.pins.exists()
        for key in keys:
            assert self.pinned(key) is None and key not in self.runner._session_model_overrides


@pytest.mark.asyncio
@pytest.mark.parametrize("by_key", [False, True])
async def test_target_is_pinned_its_timer_turn_uses_it_and_the_caller_is_unchanged(tmp_path, monkeypatch, by_key):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    out = await h.ask(target=looper if by_key else f"telegram:{LOOPER}")
    assert out["status"] == "applied" and out["target"] == looper, out
    assert out["model"] == {"requested": "gpt-5.5", "provider": "openrouter", "model": "gpt-5.5"}
    assert out["now"]["model"]["model"] == "gpt-5.5" and out["now"]["effort"]["effort"] == "high"
    await _drained(h, 60.0)
    caller = h.runner._session_key_for_source(_src())
    assert h.turns[0][1] == "old-model"
    assert h.pinned(caller) is None and caller not in h.runner._session_model_overrides
    assert h.pinned(looper) == "gpt-5.5"
    assert h.runner.session_store.get_chat_model_pin(looper)[1]["model"] == "gpt-5.5"  # the durable pin

    # A timer tick in the target: no owner message, the pin decides.
    await h.adapter.handle_message(_event("tick", _src(LOOPER), internal=True))
    await _wait_for(lambda: len(h.turns) == 2, "the timer turn")
    assert h.turns[1] == ("tick", "gpt-5.5", "high")
    assert h.sent_with(_switched("gpt-5.5"))
    h.args = {"action": "get", "target": looper}
    got = await asyncio.to_thread(h._tool, caller, OWNER)
    assert got["target"] == looper and got["model"]["model"] == "gpt-5.5"


@pytest.mark.asyncio
async def test_without_the_owners_words_nothing_is_written(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    out = await h.ask(text="how is the looper channel doing", target=looper)
    assert "not named in the user's message" in out["error"]
    out = await h.ask(text="gpt-5.5 for the looper channel please", target=looper)
    assert "effort 'high' is set only when" in out["error"]  # one refused part refuses the whole call
    await _drained(h, 60.0)
    h.assert_nothing_written(looper)


@pytest.mark.asyncio
@pytest.mark.parametrize("target,why", [
    ("telegram:-100999", "no session for it"),
    ("agent:main:telegram:group:-100999", "no session for it"),
    ("-100777", "<platform>:<chat id>"),
    ("agent:mercury:telegram:group:-100777:u1", "another profile's gateway"),
])
async def test_an_unknown_or_foreign_target_is_refused_by_name(tmp_path, monkeypatch, target, why):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    out = await h.ask(target=target)
    assert f"'{target}'" in out["error"] and why in out["error"] and "\n" not in out["error"]
    await _drained(h, 60.0)
    h.assert_nothing_written(looper)


@pytest.mark.asyncio
async def test_a_sender_who_could_not_type_it_there_is_refused(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", f"{OWNER},u2")
    other_dm = await h.chat(_src("999", chat_type="dm", user_id="u2"))
    looper = await h.chat(_src(LOOPER))
    assert "could not type /model" in (await h.ask(target=other_dm))["error"]            # someone else's DM
    assert "could not type /model" in (await h.ask(target=looper, user_id="u2"))["error"]  # someone else's session
    h.runner._check_slash_access = lambda source, cmd: "admin only" if source.chat_id == LOOPER else None
    assert "admin only" in (await h.ask(target=looper))["error"]                          # the target's own policy
    h.runner._check_slash_access = lambda source, cmd: None
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "u2")                                    # not admitted any more
    assert "could not type /model" in (await h.ask(target=looper))["error"]
    await _drained(h, 60.0)
    h.assert_nothing_written(looper, other_dm)


@pytest.mark.asyncio
async def test_a_busy_target_keeps_its_turn_and_switches_at_its_next_idle_moment(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    await h.adapter.handle_message(_event("long turn", _src(LOOPER), internal=True))
    await _wait_for(lambda: h.hold is not None, "the target's running turn")
    out = await h.ask(target=looper)
    assert out["status"] == "queued" and "mid-turn" in out["applies"], out
    assert out["now"]["queued_for_next_turn"] == ["/model gpt-5.5 --session", "/reasoning high"]
    h.assert_nothing_written(looper)
    h.hold.set()
    await _wait_for(lambda: h.pinned(looper) == "gpt-5.5", "the kept /model to land")
    await _drained(h, 60.0)
    assert next(t for t in h.turns if t[0] == "long turn")[1] == "old-model"
    await h.adapter.handle_message(_event("tick", _src(LOOPER), internal=True))
    await _wait_for(lambda: h.turns[-1][0] == "tick", "the timer turn")
    assert h.turns[-1] == ("tick", "gpt-5.5", "high")
