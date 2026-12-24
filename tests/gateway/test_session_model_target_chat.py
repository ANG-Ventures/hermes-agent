"""session_model with ``target``: the owner, in one chat, switches ANOTHER chat of the same gateway (t_7f192f9d).

Real tool, real adapter session tasks, real ``/model`` and ``/reasoning`` handlers, real SessionStore and
chat-model-pins.sqlite3, real admin list check; only ``switch_model`` (the catalogue lookup) is stubbed.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource
from tests.gateway.test_model_switch_reply_first import _Harness, _drained, _switched
from tests.gateway.test_turn_lease_flush_window import _wait_for as _wait_5s

OWNER, LOOPER = "u1", "-100777"
ASK = f"put the looper channel {LOOPER} on gpt-5.5 at high effort"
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
        self.admins([OWNER])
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
                runner._running_agents[key] = SimpleNamespace(_turn_sender_words=(event.text,))
                runner._gateway_loop = asyncio.get_running_loop()
                self.outs.append(await asyncio.to_thread(self._tool, key, event.source.user_id))
                runner._running_agents.pop(key, None)
            model, _runtime = runner._resolve_session_agent_runtime(source=event.source, session_key=key)
            effort = (runner._resolve_session_reasoning_config(source=event.source, session_key=key) or {}).get("effort")
            self.turns.append((event.text, model, effort))
            return f"answer {event.text}"

        self.adapter.set_message_handler(handler)
        self.adapter.gateway_runner = runner  # as start() wires it

        async def admitted(source):  # the real answers: test_chat_refusal_* (Discord, Telegram)
            return None

        self.adapter.chat_refusal = admitted

    def admins(self, group, dm=(OWNER,)):
        extra = {"group_allow_admin_from": group, "allow_admin_from": list(dm)}
        self.runner.config = GatewayConfig(platforms={
            p: PlatformConfig(enabled=True, extra=extra) for p in (Platform.TELEGRAM, Platform.DISCORD)})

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
    assert out["model"] == {"requested": "gpt-5.5", "provider": "openrouter", "model": "gpt-5.5", "landed": True}
    assert out["effort"]["landed"] is True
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
@pytest.mark.parametrize("action", ["get", "set"])
async def test_only_a_listed_admin_reaches_another_chat(tmp_path, monkeypatch, action):
    """Allowed users who share the chat are refused, and so is everyone while no admin list is set."""
    h = _Rig(tmp_path, monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", f"{OWNER},u2")
    looper = await h.chat(_src(LOOPER))
    theirs = await h.chat(_src(LOOPER, user_id="u2"))
    for admins, user in (([OWNER], "u2"), ([], OWNER), (["u2"], OWNER)):  # a DM admin is not a group admin
        h.admins(admins)
        out = await h.ask(target=theirs if user == "u2" else looper, user_id=user, action=action)
        assert "only an admin listed in telegram group_allow_admin_from" in out["error"], (admins, user)
        assert "now" not in out and "model" not in out and "\n" not in out["error"]
    await _drained(h, 60.0)
    h.assert_nothing_written(looper, theirs)


@pytest.mark.asyncio
async def test_another_users_session_is_refused_to_an_admin_too(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", f"{OWNER},u2")
    other_dm = await h.chat(_src("999", chat_type="dm", user_id="u2"))
    looper = await h.chat(_src(LOOPER, user_id="u2"))
    for target in (other_dm, looper):
        assert "another user's session" in (await h.ask(target=target))["error"]
    await _drained(h, 60.0)
    h.assert_nothing_written(looper, other_dm)


@pytest.mark.asyncio
async def test_a_busy_target_is_refused_and_nothing_lands_when_its_turn_ends(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    await h.adapter.handle_message(_event("long turn", _src(LOOPER), internal=True))
    await _wait_for(lambda: h.hold is not None, "the target's running turn")
    h.adapter._active_sessions[looper]._hermes_run_generation = 1  # as the real turn start binds it
    out = await h.ask(target=looper)
    assert "that chat is mid-turn; nothing changed, ask again when it is idle" in out["error"], out
    h.hold.set()
    await _drained(h, 60.0)
    assert next(t for t in h.turns if t[0] == "long turn")[1] == "old-model"
    h.assert_nothing_written(looper)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,ok", [
    ("switch <#777123> to gpt-5.5 at high effort", True),
    ("switch this chat to gpt-5.5 at high effort", False),
    ("switch <#7771234> to gpt-5.5 at high effort", False),
    ("switch this chat to gpt-5.5 at high effort, not <#777123>", False),
])
async def test_the_owners_message_must_name_the_target(tmp_path, monkeypatch, text, ok):
    h = _Rig(tmp_path, monkeypatch)
    chat = await h.chat(_src("777123"))
    out = await h.ask(text=text, target=chat)
    await _drained(h, 60.0)
    if ok:
        assert out["status"] == "applied" and h.pinned(chat) == "gpt-5.5", out
    else:
        assert "does not name chat 777123" in out["error"] and "\n" not in out["error"]
        h.assert_nothing_written(chat, h.runner._session_key_for_source(_src()))


@pytest.mark.asyncio
async def test_a_steer_that_changes_the_setting_must_name_the_target_too(tmp_path, monkeypatch):
    """The setting is read from the steer, so the opener's mention of the target does not carry over."""
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    monkeypatch.setattr("gateway.run_busy.turn_steer_texts", lambda *_a: ["actually medium effort for this chat"])
    out = await h.ask(target=looper, effort="medium")
    assert "does not name chat" in out["error"]
    await _drained(h, 60.0)
    h.assert_nothing_written(looper)


@pytest.mark.asyncio
async def test_effort_never_lands_without_the_model_it_was_asked_with(tmp_path, monkeypatch):
    """The switch waits for a confirmation: /reasoning must not change the old route."""
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))

    async def confirm(_event):
        return "confirm this switch?"

    h.runner._handle_model_command = confirm
    out = await h.ask(target=looper)
    assert "nothing landed" in out["error"] and "confirm this switch?" in out["error"]
    await _wait_for(lambda: h.sent_with("Not applied: /reasoning"), "the stop line")
    await _drained(h, 60.0)
    state = h.runner._peek_session_state(looper)
    assert state is None or state.conversation.reasoning_override is None
    h.assert_nothing_written(looper)


@pytest.mark.asyncio
async def test_a_message_during_the_switch_waits_and_runs_on_the_new_model(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    real, entered, release = h.runner._handle_model_command, asyncio.Event(), asyncio.Event()

    async def slow(event):
        entered.set()
        await release.wait()
        return await real(event)

    h.runner._handle_model_command = slow
    from gateway.session_ingress import executing_admission
    seen, handle = [], h.adapter._message_handler

    async def spy(event):
        seen.append((event.text, executing_admission.get()))
        return await handle(event)

    h.adapter.set_message_handler(spy)
    token = executing_admission.set(True)  # the caller's turn is an admission the authority is executing
    asking = asyncio.create_task(h.ask(target=looper))
    await asyncio.sleep(0)
    executing_admission.reset(token)
    await asyncio.wait_for(entered.wait(), 60)
    await h.adapter.handle_message(_event("tick", _src(LOOPER), internal=True))
    release.set()
    assert (await asking)["status"] == "applied"
    await _wait_for(lambda: any(t[0] == "tick" for t in h.turns), "the held turn")
    assert next(t for t in h.turns if t[0] == "tick") == ("tick", "gpt-5.5", "high")
    assert (ASK, True) in seen and ("tick", False) in seen
    await _drained(h, 60.0)
    assert looper not in h.adapter._active_sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("already", [False, True])
async def test_each_setting_reports_whether_it_landed(tmp_path, monkeypatch, already):
    """``already``: the level was the wanted one before the failed command, which is still not a landing."""
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    if already:
        h.runner._set_session_reasoning_override(looper, {"enabled": True, "effort": "high"})

    async def broken(_event):
        raise RuntimeError("no")

    h.runner._handle_reasoning_command = broken
    out = await h.ask(target=looper)
    assert out["status"] == "partly applied" and out["model"]["landed"] is True, out
    assert out["effort"]["landed"] is False and any("/reasoning failed" in r for r in out["replies"])
    await _drained(h, 60.0)


@pytest.mark.asyncio
async def test_speed_is_not_set_from_another_chat(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))
    out = await h.ask(text=ASK + " and ultrafast speed", target=looper, speed="ultrafast")
    assert "speed is set in that chat" in out["error"]
    await _drained(h, 60.0)
    h.assert_nothing_written(looper)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["get", "set"])
async def test_get_and_set_refuse_a_chat_the_adapter_does_not_serve(tmp_path, monkeypatch, action):
    h = _Rig(tmp_path, monkeypatch)
    looper = await h.chat(_src(LOOPER))

    async def ignored(source):
        return "channel in DISCORD_IGNORED_CHANNELS"

    h.adapter.chat_refusal = ignored
    out = await h.ask(target=looper, action=action)
    assert "DISCORD_IGNORED_CHANNELS" in out["error"] and "now" not in out
    h.adapter.chat_refusal = None  # an adapter that cannot answer
    assert "cannot be switched from another chat" in (await h.ask(target=looper, action=action))["error"]
    await _drained(h, 60.0)
    h.assert_nothing_written(looper)


@pytest.mark.asyncio
async def test_the_short_form_is_the_exact_chat_address(tmp_path, monkeypatch):
    h = _Rig(tmp_path, monkeypatch)
    topic = await h.chat(_src(LOOPER, thread_id="42"))
    assert "no session for it" in (await h.ask(target="telegram:42"))["error"]        # a topic id is no chat id
    assert "no session for it" in (await h.ask(target=f"telegram:{LOOPER}"))["error"]  # nor is the chat its topic
    await _drained(h, 60.0)
    h.assert_nothing_written(topic)
    assert (await h.ask(text=ASK + " topic 42", target=topic))["status"] == "applied"
    await _drained(h, 60.0)

    def resolve(target):
        return h.runner._agent_route_target("agent:main:discord:group:1:u1", target, platform="discord", user_id=OWNER)

    thread = await h.chat(SessionSource(platform=Platform.DISCORD, chat_id="777", thread_id="777", chat_type="thread",
                                        parent_chat_id="555", user_id=OWNER))
    assert resolve("discord:777")[0] == thread
    assert "no session for it" in resolve("discord:555")[2]
