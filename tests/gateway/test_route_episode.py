"""One chat line when replies leave the expected route, one when they are back (gateway/route_episode.py)."""

import asyncio
import re
import time
from datetime import datetime
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent import fallback_policy, fallback_wiring
from gateway import route_episode
from gateway.config import GatewayConfig, Platform
from gateway.run import TurnRunner
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.turn_context import TurnContext
from tests.gateway.test_route_change_turn_contract import (
    RecordingAdapter, _drain_scheduled_sends, make_agent, make_turn_owner, response)

KEY = "test-session-key"
A, B, C = "openrouter/primary/model", "openrouter/fallback/one", "openrouter/fallback/two"
CLOCK = r"[A-Z][a-z]{2} \d\d:\d\d \S+"


def refusal(status, message, **headers):
    request = httpx.Request("POST", "https://primary.example/v1/chat/completions")
    body = {"error": message}
    return openai.APIStatusError(f"Error code: {status} - {body}", body=message, response=httpx.Response(
        status, request=request, json=body, headers={k.replace("_", "-"): v for k, v in headers.items()}))


def weekly_limit(retry_after="7200"):
    return refusal(429, "weekly limit reached", x_relay_error_class="quota_model", retry_after=retry_after)


def drained():
    return refusal(503, "pinned sub unavailable: drain; a pinned request is never re-routed")


class Chat:
    """Real turns of one chat: real agent, turn runner, session store, outbox; a scripted provider."""

    def __init__(self, monkeypatch, tmp_path, pinned):
        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        self.monkeypatch, self.tmp_path = monkeypatch, tmp_path
        self.down, self.adapter = {}, RecordingAdapter()
        self.store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
        self.store._db = None
        self.new_agent()
        now = datetime.now()
        self.store._ensure_loaded()
        self.store._entries[KEY] = SessionEntry(
            session_key=KEY, session_id=self.agent.session_id, created_at=now, updated_at=now)
        if pinned:
            pin = {"provider": "openrouter", "model": "primary/model"}
            monkeypatch.setattr(self.store, "get_chat_model_pin", lambda key: (True, dict(pin)))
            monkeypatch.setattr(SessionStore, "lookup_chat_model_pin", lambda store, source: (True, dict(pin)))

    def new_agent(self):
        """What a gateway restart or a cache eviction leaves: nothing of the old agent."""
        self.agent = make_agent(self.monkeypatch)
        self.agent.reasoning_config = {"effort": "medium"}  # the turn owner's: no effort line
        self.agent._primary_runtime["reasoning_config"] = {"effort": "medium"}
        # The Studio's setting: both per-hop lines off.
        self.monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: {
            "model": {"announce_route_change": False, "announce_recovery": False}})

        def call(*_a, **_kw):
            time.sleep(0.05)
            if error := self.down.get(self.agent.model):
                raise error
            return response()

        self.monkeypatch.setattr(self.agent, "_interruptible_api_call", call)
        self.monkeypatch.setattr(self.agent, "_interruptible_streaming_api_call", call)

    def reopen(self):
        """The expected route answers again and every gate lets the session back."""
        self.down.clear()
        self.monkeypatch.setattr(fallback_wiring, "restore_allowed",
                                 lambda *a, **kw: fallback_policy.Decision(True, None, "test"))

    def turn(self, *, kind=None, config=None):
        """One turn; returns the lines it put in the chat."""
        owner = make_turn_owner(self.agent, None)
        owner.session_store = self.store
        before = len(self.adapter.messages)

        async def run():
            ctx = TurnContext(
                source=SessionSource(platform=Platform.DISCORD, chat_id="test-chat", user_id="test-user"),
                message="hello", history=[], session_id=self.agent.session_id, session_key=KEY,
                user_config=config or {}, AIAgent=lambda **kw: self.agent, persist_user_display_kind=kind,
                resolve_display_setting=lambda *a: False, _run_still_current=lambda: True,
                _hooks_ref=SimpleNamespace(loaded_hooks=False), _status_adapter_resolver=lambda: self.adapter,
                _status_chat_id="test-chat", _loop_for_step=asyncio.get_running_loop())
            runner = TurnRunner(owner, ctx)
            ctx._status_callback_sync = runner._status_callback_sync
            result = await asyncio.to_thread(runner.run_sync)
            await _drain_scheduled_sends()
            assert result["final_response"] == "Recovered"

        asyncio.run(run())
        return [text for _, text, _ in self.adapter.messages[before:]]

    def next_refusal_waits(self, minutes):
        """The next refusal of the expected route benches it for this long (None: no time known)."""
        self.monkeypatch.setattr(fallback_wiring, "_notice_times", lambda *a: (
            {} if minutes is None else {"retry_at": time.time() + minutes * 60}))


@pytest.fixture(params=[True, False], ids=["pinned", "unpinned"])
def chat(request, monkeypatch, tmp_path):
    return Chat(monkeypatch, tmp_path, request.param)


def test_leave_stay_return_is_exactly_two_lines(chat):
    assert chat.turn() == []
    chat.down["primary/model"] = weekly_limit()
    [left] = chat.turn()
    assert re.fullmatch(rf"⚠️ replying on {B}, not {A} — .*(limit|quota).*; (its limit resets|next try after) {CLOCK}",
                        left), left
    assert chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY)["back_at"] - time.time() == (
        pytest.approx(7200, rel=0.12))
    assert chat.turn() == [] == chat.turn()
    chat.reopen()
    assert chat.turn() == [f"✅ back on {A}"]
    assert chat.turn() == []


def test_a_drain_without_a_time_promises_none(chat):
    chat.down["primary/model"] = drained()
    assert chat.turn() == [f"⚠️ replying on {B}, not {A} — pinned seat drained; back when it is available"]


def test_a_reserved_seat_states_the_relays_own_reset(chat):
    chat.down["primary/model"] = refusal(
        503, "pinned sub unavailable: fable_reserved; a pinned request is never re-routed", retry_after="3000")
    [left] = chat.turn()
    assert re.fullmatch(rf"⚠️ .* — pinned seat is keeping the rest of its week for Fable; its limit resets {CLOCK}", left), left


def test_two_hops_keep_the_first_reason(chat):
    chat.down.update({"primary/model": drained(), "fallback/one": weekly_limit()})
    [left] = chat.turn()
    assert left.startswith(f"⚠️ replying on {C}, not {A} — pinned seat drained; "), left


def test_the_episode_survives_an_agent_rebuild(chat):
    chat.down["primary/model"] = weekly_limit()
    assert len(chat.turn()) == 1
    chat.down.clear()
    chat.new_agent()
    assert chat.turn() == [f"✅ back on {A}"]


def test_a_departure_only_a_wake_turn_saw_gives_no_line(chat):
    chat.down["primary/model"] = weekly_limit()
    assert chat.turn(kind="internal_notification") == []
    chat.reopen()
    assert chat.turn() == []


def test_a_departure_during_a_wake_is_told_on_the_next_human_turn(chat):
    chat.down["primary/model"] = drained()
    assert chat.turn(kind="internal_notification") == []
    [left] = chat.turn()
    assert "pinned seat drained" in left


class DownAdapter(RecordingAdapter):
    def __init__(self, fail):
        super().__init__()
        self.fail, self.attempts = fail, []

    async def send(self, chat_id, content, metadata=None):
        self.attempts.append(content)
        if self.fail:
            self.fail -= 1
            return SimpleNamespace(success=False, error="network down")
        return await super().send(chat_id, content, metadata)


def test_a_resent_line_still_states_the_right_time(chat):
    chat.adapter = DownAdapter(fail=1)
    chat.down["primary/model"] = weekly_limit()
    assert chat.turn() == []
    [resent] = chat.turn()
    assert resent.startswith(f"{chat.adapter.attempts[0]} (delayed: ")
    assert re.search(rf"(resets|after) {CLOCK} \(delayed", resent) and "about" not in resent


def test_a_departure_the_chat_never_got_gives_no_return_line(chat):
    chat.adapter = DownAdapter(fail=2)  # the line, and its redelivery at the start of the return turn
    chat.down["primary/model"] = weekly_limit()
    assert chat.turn() == []
    chat.reopen()
    assert chat.turn() == []
    assert len(chat.adapter.attempts) == 2
    assert chat.turn() == []


@pytest.mark.parametrize("shown, later, lines", [
    (20, 20, 0),    # the same return time
    (2, 20, 1),     # a repeat refusal extended the wait
    (2, 11, 0),     # moved by 9 minutes
    (None, 20, 1),  # no time was stated, now there is a real wait
    (20, 5, 0),     # earlier
])
def test_one_more_line_only_when_the_return_moves_later(chat, shown, later, lines):
    # A drained seat is asked again on every turn, so each turn is one more refusal.
    chat.down["primary/model"] = drained()
    chat.next_refusal_waits(shown)
    assert len(chat.turn()) == 1
    chat.next_refusal_waits(later)
    extra = chat.turn()
    assert len(extra) == lines, extra
    if lines:
        assert re.fullmatch(rf"⚠️ still replying on {B}, not {A} — pinned seat drained; next try after {CLOCK}", extra[0])
    assert chat.turn() == []
    chat.reopen()
    assert chat.turn() == [f"✅ back on {A}"]


def test_a_short_cooldown_refused_again_and_again_stays_quiet(chat):
    chat.down["primary/model"] = drained()
    assert len(chat.turn()) == 1
    chat.agent._route_episode["back_at"] = time.time() - 3600
    chat.store.set_session_metadata(KEY, route_episode.METADATA_KEY, chat.agent._route_episode)
    chat.next_refusal_waits(5)
    assert chat.turn() == []


def test_the_switch_turns_every_line_off(chat):
    off = {"model": {"announce_route_episodes": False}}
    chat.down["primary/model"] = weekly_limit()
    assert chat.turn(config=off) == []
    chat.reopen()
    assert chat.turn(config=off) == []


def test_a_sign_in_fallback_keeps_its_own_line_and_gets_a_return_line(chat):
    """The "A unavailable; using B" line of primary_auth_fallback already told the departure."""
    posted = []
    agent = SimpleNamespace(_pre_agent_fallback=True, _primary_runtime={"provider": "openrouter", "model": "fallback/one"},
                            _pre_agent_primary_route={"provider": "openrouter", "model": "primary/model"})
    turn = SimpleNamespace(
        _ctx=SimpleNamespace(session_key=KEY, user_config={}, source=None),
        _status_callback_sync=lambda _event, text: posted.append(str(text)) or True, _route_notice_chat_key=lambda: "k")

    def reply(route):
        route_episode._Episode(turn, chat.store, agent, route_episode._own_route(agent), pinned=False).step(route)

    reply({"provider": "openrouter", "model": "fallback/one"})
    assert posted == []
    agent._pre_agent_fallback, agent._primary_runtime = False, {"provider": "openrouter", "model": "primary/model"}
    reply(agent._primary_runtime)
    assert posted == [f"✅ back on {A}"]


def test_an_identical_refusal_after_a_return_tells_the_twenty_minute_bench(chat):
    """The real bench, nothing patched: a drained seat asked again is benched for 20 minutes."""
    chat.down["primary/model"] = drained()
    assert len(chat.turn()) == 1
    [still] = chat.turn()
    assert still.startswith(f"⚠️ still replying on {B}, not {A} — pinned seat drained; next try after ")
    back_at = chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY)["back_at"]
    assert back_at - time.time() == pytest.approx(1200, abs=30)
