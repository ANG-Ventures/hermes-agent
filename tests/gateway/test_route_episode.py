"""One chat line when replies leave the expected route, one when they are back (gateway/route_episode.py)."""

import asyncio
import re
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import httpx
import openai
import pytest

from agent import fallback_policy, fallback_wiring
from agent.fallback_notice import announce_fallback_switch, fallback_notice_hidden, lane_name
from gateway import route_episode
from gateway.config import GatewayConfig, Platform
from gateway.run import TurnRunner
from gateway.route_notice_outbox import chat_key, default_outbox
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.turn_context import TurnContext
from hermes_cli.auth import AuthError
from hermes_cli.auth_constants import MODEL_RATE_LIMITED_CODE
from tests.gateway.test_pre_agent_fallback_notice import _RecordingAgent, _runner_with_real_runtime_resolution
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
        self.down, self.adapter, self.reply, self.switches = {}, RecordingAdapter(), "Recovered", {}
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
        # Nothing set: what a new install shows.
        self.monkeypatch.setattr("hermes_cli.config.read_raw_config", lambda: {"model": self.switches})

        def call(*_a, **_kw):
            asyncio.run_coroutine_threadsafe(_drain_scheduled_sends(), self.loop).result()
            return self.answer()

        self.monkeypatch.setattr(self.agent, "_interruptible_api_call", call)
        self.monkeypatch.setattr(self.agent, "_interruptible_streaming_api_call", call)

    def answer(self):
        if error := self.down.get(self.agent.model):
            raise error
        answer = response()
        answer.choices[0].message.content = self.reply
        return answer

    def reopen(self):
        """The expected route answers again and every gate lets the session back."""
        self.down.clear()
        self.monkeypatch.setattr(fallback_wiring, "restore_allowed",
                                 lambda *a, **kw: fallback_policy.Decision(True, None, "test"))

    def failed_turn(self, **kw):
        """One turn that fails: its one message; it puts no line beside it."""
        assert self.turn(reply=None, **kw) == []
        assert self.result["failed"]
        return self.result["final_response"]

    def turn(self, *, kind=None, config=None, reply="Recovered", muted=False):
        """One turn; returns the lines it put in the chat."""
        self.reply = reply
        owner = make_turn_owner(self.agent, None)
        owner.session_store = self.store
        before = len(self.adapter.messages)

        async def run():
            self.loop = asyncio.get_running_loop()
            ctx = TurnContext(
                source=SessionSource(platform=Platform.DISCORD, chat_id="test-chat", user_id="test-user"),
                message="hello", history=[], session_id=self.agent.session_id, session_key=KEY,
                user_config=config or {}, AIAgent=lambda **kw: self.agent, persist_user_display_kind=kind,
                mute_notification_reply=muted,
                resolve_display_setting=lambda *a: False, _run_still_current=lambda: True,
                _hooks_ref=SimpleNamespace(loaded_hooks=False), _status_adapter_resolver=lambda: self.adapter,
                _status_chat_id="test-chat", _loop_for_step=self.loop)
            runner = TurnRunner(owner, ctx)
            ctx._status_callback_sync = runner._status_callback_sync
            result = await asyncio.to_thread(runner.run_sync)
            await _drain_scheduled_sends()
            assert reply is None or result["final_response"] == reply
            self.result = result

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


def test_the_per_hop_lines_come_back_only_when_switched_on(chat):
    chat.switches.update(announce_route_change=True, announce_recovery=True)
    chat.down["primary/model"] = drained()
    hop, left = chat.turn()
    assert hop.startswith("🔄 Model fallback (") and left.startswith(f"⚠️ replying on {B}, not {A} — ")
    chat.reopen()
    hop, back = chat.turn()
    assert hop.startswith("🔄 Model recovery (") and back == f"✅ back on {A}"


@pytest.mark.parametrize("host", ["primary", "elsewhere"], ids=["entry", "entry-moved"])
def test_a_providers_lane_is_called_by_its_configured_name(chat, host):
    """A ``providers:`` entry runs as provider ``custom``; every line names the entry (t_33a8862a)."""
    (chat.tmp_path / "config.yaml").write_text(
        f"providers:\n  lane-a:\n    base_url: https://{host}.example/v1\n    api_key: k\n")
    chat.agent.provider, chat.agent.requested_provider = "custom", "lane-a"
    chat.agent._primary_runtime.update(provider="custom", requested_provider="lane-a")
    if chat.store.get_chat_model_pin(KEY)[1]:  # pinned in another session: this one only runs the pin
        chat.monkeypatch.setattr(chat.store, "get_chat_model_pin", lambda key: (False, None))
        chat.monkeypatch.setattr(SessionStore, "lookup_chat_model_pin", lambda store, source: (
            True, {"provider": "lane-a", "model": "primary/model"}))
    chat.switches.update(announce_route_change=True, announce_recovery=True)
    lane = "lane-a/primary/model"
    assert chat.turn() == []
    chat.down["primary/model"] = refusal(503, {"message": "Service temporarily unavailable: overloaded"})
    hop, left = chat.turn()
    assert f": {lane} → {B} — " in hop and "lane-a 503 said" in hop and "custom" not in hop, hop
    assert left.startswith(f"⚠️ replying on {B}, not {lane} — provider overloaded; lane-a 503 said "), left
    assert chat.turn() == []
    chat.reopen()
    hop, back = chat.turn()
    assert f": {B} → {lane}" in hop and back == f"✅ back on {lane}", hop


def test_the_same_model_on_another_custom_endpoint_is_another_route(monkeypatch, tmp_path):
    """Both entries run as provider ``custom``; the endpoint tells them apart."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("providers:\n" + "".join(
        f"  lane-{x}:\n    base_url: https://{x}.example/v1\n    api_key: k\n" for x in "ab"))
    a, b, bare = ({"provider": "custom", "model": "m", **url} for url in (
        {"base_url": "https://a.example/v1"}, {"base_url": "https://b.example/v1"}, {}))
    assert not route_episode._same_route(a, b)
    assert route_episode._same_route(a, {**a, "base_url": "https://a.example/v1/"})
    assert route_episode._same_route(a, {"provider": "lane-a", "model": "m"})
    assert [lane_name(r) for r in (a, b, {"provider": "custom:lane-a"})] == ["lane-a", "lane-b", "lane-a"]
    assert route_episode._same_route(a, bare)  # a pin saved without its endpoint


def test_a_turn_that_names_its_own_route_is_told_when_another_one_answers(monkeypatch, tmp_path):
    """An API request's model or ``/model --once``: its own line, and the session's open episode stays."""
    chat, session_episode = Chat(monkeypatch, tmp_path, pinned=False), {"expected": {"provider": "x", "model": "y"}}
    chat.store.set_session_metadata(KEY, route_episode.METADATA_KEY, session_episode)
    monkeypatch.setattr("gateway.session_cli_turn.turn_selects_route", lambda turn: True)
    assert chat.turn() == []
    chat.down["primary/model"] = weekly_limit()
    [left] = chat.turn()
    assert left.startswith(f"⚠️ replying on {B}, not {A} — "), left
    assert chat.turn() == []
    chat.reopen()
    assert chat.turn() == [f"✅ back on {A}"]
    assert chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY) == session_episode


def test_a_drain_without_a_time_promises_none(chat):
    chat.down["primary/model"] = drained()
    assert chat.turn() == [f"⚠️ replying on {B}, not {A} — pinned seat is set aside for maintenance; back when it is available"]


def test_a_reserved_seat_states_the_relays_own_reset(chat):
    chat.down["primary/model"] = refusal(
        503, "pinned sub unavailable: fable_reserved; a pinned request is never re-routed", retry_after="3000")
    [left] = chat.turn()
    assert re.fullmatch(rf"⚠️ .* — pinned seat is keeping the rest of its week for Fable; its limit resets {CLOCK}", left), left


def test_two_hops_keep_the_first_reason(chat):
    chat.down.update({"primary/model": drained(), "fallback/one": weekly_limit()})
    [left] = chat.turn()
    assert left.startswith(f"⚠️ replying on {C}, not {A} — pinned seat is set aside for maintenance; "), left


def test_the_episode_survives_an_agent_rebuild(chat):
    chat.down["primary/model"] = weekly_limit()
    assert len(chat.turn()) == 1
    chat.down.clear()
    chat.new_agent()
    assert chat.turn() == [f"✅ back on {A}"]


WAKE = "internal_notification"


def test_a_wake_whose_reply_is_posted_tells_the_leave_and_the_return(chat):
    chat.down["primary/model"] = weekly_limit()
    [left] = chat.turn(kind=WAKE)
    assert left.startswith(f"⚠️ replying on {B}, not {A} — "), left
    assert chat.turn(kind=WAKE) == [] == chat.turn()
    chat.reopen()
    assert chat.turn(kind=WAKE) == [f"✅ back on {A}"]
    assert chat.turn(kind=WAKE) == [] == chat.turn()


@pytest.mark.parametrize("cooldown, later_wakes", [(7461, 3), (7753, 2), (7567, 3), (7163, 2), (7193, 0)])
def test_the_five_chats_of_december_31_each_get_one_leave_line(monkeypatch, tmp_path, cooldown, later_wakes):
    """fallback_events rows 104332, 104333, 104335, 104336, 104340: a wake left the pinned seat, its reply
    and those of the next wakes were delivered from the fallback, and the chat was told nothing. All five chats are pinned."""
    chat = Chat(monkeypatch, tmp_path, pinned=True)
    chat.down["primary/model"] = refusal(
        503, "pinned sub unavailable: quota_model; a pinned request is never re-routed", retry_after=str(cooldown))
    [left] = chat.turn(kind=WAKE)
    assert re.fullmatch(rf"⚠️ replying on {B}, not {A} — .+; (its limit resets|next try after) {CLOCK}", left), left
    assert [chat.turn(kind=WAKE) for _ in range(later_wakes)] == [[]] * later_wakes


def test_a_wake_tells_the_still_line_once(chat):
    chat.down["primary/model"] = drained()
    chat.next_refusal_waits(2)
    assert len(chat.turn(kind=WAKE)) == 1
    chat.next_refusal_waits(20)
    [still] = chat.turn(kind=WAKE)
    assert still.startswith(f"⚠️ still replying on {B}, not {A} — "), still
    assert chat.turn(kind=WAKE) == [] == chat.turn()


@pytest.mark.parametrize("quiet, next_kind", [
    ({"reply": "NO_REPLY"}, None), ({"reply": "Already reported.\n\nNO_REPLY"}, WAKE), ({"muted": True}, None),
    ({"reply": "Operation interrupted: retrying API call after error"}, WAKE),
], ids=["marker", "short-note", "muted", "cut"])
def test_a_wake_that_posts_nothing_leaves_the_line_to_the_next_posted_turn(chat, quiet, next_kind):
    chat.down["primary/model"] = weekly_limit()
    assert chat.turn(kind=WAKE, **quiet) == []
    [left] = chat.turn(kind=next_kind)
    assert left.startswith(f"⚠️ replying on {B}, not {A} — "), left
    chat.reopen()
    assert chat.turn(kind=WAKE, **quiet) == []
    assert chat.turn(kind=next_kind) == [f"✅ back on {A}"]


def test_a_departure_only_silent_wakes_saw_gives_no_line(chat):
    chat.down["primary/model"] = weekly_limit()
    assert chat.turn(kind=WAKE, reply="NO_REPLY") == []
    chat.reopen()
    assert chat.turn() == []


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
    chat.adapter = DownAdapter(fail=2)  # the line, and its redelivery on the next turn off the route
    chat.down["primary/model"] = weekly_limit()
    assert chat.turn() == [] == chat.turn()
    chat.reopen()
    assert chat.turn() == []
    assert len(chat.adapter.attempts) == 2
    assert chat.turn() == []


def test_a_queued_departure_waits_for_a_turn_that_is_still_off_the_route(chat):
    """The platform is back, but a silent wake or a return must not replay "replying on B"."""
    chat.adapter = DownAdapter(fail=1)
    chat.down["primary/model"] = drained()
    assert chat.turn() == []
    assert chat.turn(kind=WAKE, reply="NO_REPLY") == []
    chat.reopen()
    assert chat.turn() == [] == chat.turn()
    assert len(chat.adapter.attempts) == 1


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
        assert re.fullmatch(rf"⚠️ still replying on {B}, not {A} — pinned seat is set aside for maintenance; next try after {CLOCK}", extra[0])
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


def resolved_chat(monkeypatch, tmp_path, error, *, spelling="claude", suppress=False, fail=0):
    """An unpinned chat whose primary is refused with ``error`` while the route is resolved, before any agent
    exists: the production resolver, turn runner, notice path, store and outbox; a scripted agent answers."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    chat = SimpleNamespace(error=error, store=SessionStore(sessions_dir=tmp_path, config=GatewayConfig()),
                           adapter=DownAdapter(fail=fail), moved=None)
    chat.adapter.send_or_update_status = lambda chat_id, _key, content, metadata=None: chat.adapter.send(
        chat_id, content, metadata)  # the pre-turn line is an ordinary status line
    chat.store._db = None
    chat.store._ensure_loaded()
    now = datetime.now()
    chat.store._entries[KEY] = SessionEntry(session_key=KEY, session_id="sid", created_at=now, updated_at=now)
    runner = _runner_with_real_runtime_resolution()
    runner.session_store = chat.store
    runner._reply_anchor_for_event.return_value = None
    config = {"display": {"suppress_warning_notifications": suppress}}

    class Agent(_RecordingAgent):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.provider, self.requested_provider, self.base_url = kw["provider"], kw.get("requested_provider"), kw["base_url"]
            self._primary_runtime = {k: getattr(self, k) for k in ("provider", "requested_provider", "base_url", "model")}

        def run_conversation(self, _message, **_kw):
            self._turn_display_kind = chat.kind  # agent/turn_context.py: a wake holds the line back
            if (notice := getattr(self, "_pending_fallback_notice", None)) and not fallback_notice_hidden(self):
                self._pending_fallback_notice = None
                announce_fallback_switch(self, notice)
            if chat.moved:  # the backup failed over in this run
                self.provider, self.model, self._provider_fallback_active = "openrouter", "backup-two", True
                self._last_fallback_event = {"away": chat.moved}
            asyncio.run_coroutine_threadsafe(_drain_scheduled_sends(), chat.loop).result()
            return {"final_response": "ok", "messages": []}

        def _emit_status_kind(self, kind, message, *, origin):
            self.status_callback(kind, message)

    def resolve(**kw):
        if kw.get("requested") is None:
            if chat.error:
                raise chat.error
            return {"provider": "anthropic", "api_key": "primary-key", "base_url": "https://api.anthropic.com"}
        return {"provider": "openrouter", "api_key": "backup-key", "base_url": "https://openrouter.ai/api/v1"}

    monkeypatch.setattr("hermes_cli.runtime_provider.resolve_runtime_provider", resolve)
    monkeypatch.setattr("hermes_cli.runtime_provider._get_model_config",
                        lambda: {"provider": spelling, "default": "claude-opus-4-6"})
    monkeypatch.setattr("gateway.run._load_gateway_config",
                        lambda: {"fallback_providers": [{"provider": "openrouter", "model": "backup"}]})
    monkeypatch.setattr("gateway.run._resolve_gateway_model", lambda *a: "claude-opus-4-6")
    monkeypatch.setattr("gateway.run._get_channel_override", lambda *a, **kw: None)

    def turn(kind=None):
        chat.kind, before = kind, len(chat.adapter.messages)

        async def run():
            chat.loop = asyncio.get_running_loop()
            ctx = TurnContext(
                source=SessionSource(platform=Platform.DISCORD, chat_id="test-chat", user_id="u"), message="hi",
                history=[], session_id="sid", session_key=KEY, user_config=config, AIAgent=Agent, persist_user_display_kind=kind,
                resolve_display_setting=lambda *a: False, _run_still_current=lambda: True,
                _hooks_ref=SimpleNamespace(loaded_hooks=False), _status_adapter_resolver=lambda: chat.adapter,
                _status_chat_id="test-chat", _loop_for_step=chat.loop)
            turn_runner = TurnRunner(runner, ctx)
            ctx._status_callback_sync = turn_runner._status_callback_sync
            assert (await asyncio.to_thread(turn_runner.run_sync))["final_response"] == "ok"
            await _drain_scheduled_sends()

        asyncio.run(run())
        return [text for _, text, _ in chat.adapter.messages[before:]]

    chat.turn, chat.runner = turn, runner
    return chat


BACKUP, CLAUDE = "openrouter/backup", "claude/claude-opus-4-6"


def test_a_sign_in_fallback_keeps_its_own_line_and_its_return_survives_an_alias(monkeypatch, tmp_path):
    """The config says ``claude``; the agent that is back runs ``anthropic``: the same route."""
    chat = resolved_chat(monkeypatch, tmp_path, AuthError("login expired", provider="anthropic"))
    assert chat.turn() == [f"⚠️ Provider fallback: {CLAUDE} unavailable (login failed); using {BACKUP} for this response."]
    chat.error = None
    assert chat.turn() == [f"✅ back on {CLAUDE}"]


def test_a_sign_in_fallback_a_wake_told_is_not_told_again_to_the_person(monkeypatch, tmp_path):
    chat = resolved_chat(monkeypatch, tmp_path, AuthError("login expired", provider="anthropic"))
    chat.runner._agent_cache_lock = threading.Lock()  # a real cache: the next turn runs on the wake's agent
    assert chat.turn(WAKE) == [f"⚠️ replying on {BACKUP}, not {CLAUDE} — login failed; back when it is available"]
    assert chat.turn() == []
    chat.error = None
    chat.runner._agent_cache.clear()  # another route is another cache signature
    assert chat.turn(WAKE) == [f"✅ back on {CLAUDE}"]


def test_the_backups_own_failure_is_not_why_the_primary_is_away(monkeypatch, tmp_path):
    """Built on a sign-in fallback, the agent then leaves the backup too: the primary's reason stands."""
    chat = resolved_chat(monkeypatch, tmp_path, AuthError("login expired", provider="anthropic"))
    assert len(chat.turn()) == 1
    chat.moved = {"why": "weekly limit reached", "reset_at": time.time() + 7200, "retry_at": None}
    assert not [line for line in chat.turn() if "weekly" in line or "still" in line]


def test_a_quota_fallback_at_resolution_says_why_and_until_when(monkeypatch, tmp_path):
    chat = resolved_chat(monkeypatch, tmp_path, AuthError(
        "pool benched", provider="anthropic", code=MODEL_RATE_LIMITED_CODE, retry_after=7200))
    [left] = chat.turn()
    assert re.fullmatch(rf"⚠️ Provider fallback: {CLAUDE} unavailable \(rate or usage limit reached; "
                        rf"next try after {CLOCK}\); using {BACKUP} for this response\.", left), left
    back_at = chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY)["back_at"]
    assert back_at - time.time() == pytest.approx(7200, abs=30)


def test_a_benched_pool_states_its_wait(monkeypatch):
    """The real pool read: the time a benched credential is tried again reaches the resolver's error."""
    from agent.primary_auth_fallback import resolution_away
    from hermes_cli.runtime_provider import _require_selected_provider
    monkeypatch.setattr("hermes_cli.auth.read_credential_pool", lambda provider: [{
        "id": "a", "label": "a", "auth_type": "api_key", "access_token": "k", "last_status": "exhausted",
        "last_error_code": 429, "last_error_reset_at": time.time() + 5400}])
    with pytest.raises(AuthError) as refused:
        _require_selected_provider("anthropic", SimpleNamespace(inference_base_url=""), None, None)
    assert resolution_away(refused.value)["retry_at"] - time.time() == pytest.approx(5400, abs=30)


@pytest.mark.parametrize("suppress, fail", [(True, 0), (False, 1)], ids=["muted", "send-failed"])
def test_a_sign_in_line_the_chat_never_got_is_told_by_the_episode(monkeypatch, tmp_path, suppress, fail):
    """A return line never stands alone: when the pre-turn line did not reach the chat, the episode's does."""
    chat = resolved_chat(monkeypatch, tmp_path, AuthError("login expired", provider="anthropic"),
                         suppress=suppress, fail=fail)
    assert chat.turn() == [f"⚠️ replying on {BACKUP}, not {CLAUDE} — login failed; back when it is available"]
    chat.error = None
    assert chat.turn() == [f"✅ back on {CLAUDE}"]


@pytest.mark.parametrize("error", [
    refusal(503, "pinned sub unavailable: drain; a pinned request is never re-routed", retry_after="1800"),
    refusal(529, "overloaded", retry_after="1800", anthropic_ratelimit_requests_reset="2099-01-01T00:00:00Z"),
    refusal(429, "rate limited, slow down", retry_after="1800"),
    refusal(429, "rate limited, retry after 1800 seconds"),
], ids=["drain", "overloaded", "429-header", "429-text"])
def test_retry_pacing_is_never_called_a_limit_reset(chat, error, monkeypatch):
    monkeypatch.setattr("agent.turn_api_error.interruptible_backoff_sleep", lambda *a, **kw: None)
    chat.down["primary/model"] = error
    [left] = chat.turn()
    assert left.startswith(f"⚠️ replying on {B}, not {A} — ") and "limit resets" not in left, left


def test_a_return_leaves_the_other_sessions_queued_departure(chat):
    """Two sessions of one chat left the same route; the one that is back drops only its own unsent line."""
    chat.adapter = DownAdapter(fail=1)
    chat.down["primary/model"] = drained()
    assert chat.turn() == []
    outbox, key = default_outbox(), chat_key(Platform.DISCORD, "test-chat")
    [mine] = outbox.pending(key)
    assert outbox.enqueue(key, mine["message"], owner="other-session")
    dropped = outbox.discard(key, KEY, lambda text: True)
    assert dropped == [mine["message"]]
    assert [e["owner"] for e in outbox.pending(key)] == ["other-session"]


def test_an_identical_refusal_after_a_return_tells_the_twenty_minute_bench(chat):
    """The real bench, nothing patched: a drained seat asked again is benched for 20 minutes."""
    chat.down["primary/model"] = drained()
    assert len(chat.turn()) == 1
    [still] = chat.turn()
    assert still.startswith(f"⚠️ still replying on {B}, not {A} — pinned seat is set aside for maintenance; next try after ")
    back_at = chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY)["back_at"]
    assert back_at - time.time() == pytest.approx(1200, abs=30)


def test_a_process_without_a_gateway_tells_the_same_two_lines(monkeypatch, tmp_path):
    """``hermes serve`` in legacy mode runs its turns itself (tui_gateway/prompt_turn.py)."""
    chat, lines = Chat(monkeypatch, tmp_path, pinned=False), []
    agent = chat.agent
    monkeypatch.setattr(agent, "_interruptible_api_call", lambda *a, **kw: chat.answer())
    monkeypatch.setattr(agent, "_interruptible_streaming_api_call", lambda *a, **kw: chat.answer())
    agent.status_callback = lambda kind, text: lines.append(text)

    def turn(**fields):
        lines.clear()
        result = agent.run_conversation("hello")
        route_episode.announce_in_process_route(agent, {**result, **fields}, None)
        return list(lines)

    assert turn() == []
    chat.down["primary/model"] = drained()
    [failed] = turn(failed=True, failure_reason="timeout")
    assert failed.startswith(f"⚠️ {A} could not answer (") and f"so {B} was tried in its place and failed too" in failed
    [left] = turn()
    assert left.startswith(f"⚠️ replying on {B}, not {A} — pinned seat is set aside for maintenance; "), left
    chat.reopen()
    assert turn() == [f"✅ back on {A}"]
    assert turn() == []


SPARK, FABLE = "spark-ds41f/deepseek-v4.1-flash", "claude-dtlr/claude-fable-5-2"
FLAGGED = (
    "[safeguard_refusal: the request content was flagged; nothing was sent to another model. Rephrase it, or switch "
    "model on purpose; model=claude-fable-5-2 category=cyber] the model safeguards flagged this turn; nothing was sent "
    "to another model. Rephrase it, or switch model on purpose (API Error: Fable 5.2's safeguards flagged this message "
    "(https://www.anthropic.com/legal/aup). Our intentionally broad safeguards allow us to deliver more capabi)")


class SparkChat(Chat):
    """The chat of fallback_events rows 104490, 104593, 104636: pinned to the Spark, Fable behind it."""

    def new_agent(self):
        super().new_agent()
        provider, model = SPARK.split("/")
        self.agent.provider, self.agent.model = provider, model
        self.agent._primary_runtime.update(provider=provider, model=model)
        provider, model = FABLE.split("/")
        self.agent._fallback_chain = [{"provider": provider, "model": model}]

    def spark_down(self):
        self.down["deepseek-v4.1-flash"] = refusal(
            502, {"message": "ds41f-gate: upstream unreachable: [Errno 111] Connection refused", "type": "upstream"})

    def fable_refuses(self):
        self.down["claude-fable-5-2"] = refusal(
            400, {"type": "invalid_request_error", "code": "safeguard_refusal", "message": FLAGGED})


@pytest.fixture
def spark_chat(monkeypatch, tmp_path):
    from agent import refusal_breaker
    refusal_breaker.reset()
    chat = SparkChat(monkeypatch, tmp_path, pinned=False)
    pin = dict(zip(("provider", "model"), SPARK.split("/")))
    monkeypatch.setattr(chat.store, "get_chat_model_pin", lambda key: (True, dict(pin)))
    monkeypatch.setattr(SessionStore, "lookup_chat_model_pin", lambda store, source: (True, dict(pin)))
    chat.spark_down()
    chat.fable_refuses()
    return chat


def test_the_three_refused_turns_of_december_31_name_the_model_that_was_expected(spark_chat):
    for _ in range(3):
        text = spark_chat.failed_turn()
        first, _, rest = text.partition("\n\n")
        assert re.fullmatch(
            rf"⚠️ {SPARK} could not answer \(connection error; (next try after {CLOCK}|back when it is available)\), "
            rf"so {FABLE} was tried in its place and refused this message\.", first), first
        assert rest == (
            "⚠️  The model provider's safety filter blocked this request (not a Hermes/gateway failure).\n\n"
            "Provider message: Fable 5.2's safeguards flagged this message (https://www.anthropic.com/legal/aup). "
            "Our intentionally broad safeguards allow us to deliver more capabi… (category: cyber)\n\n"
            "safeguard_refusal: the request was flagged; no other model was tried after this refusal. "
            "Rephrase it, or switch model on purpose.")
    # A failed turn opens no episode: the first delivered reply does, once.
    assert spark_chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY) is None
    del spark_chat.down["claude-fable-5-2"]
    [left] = spark_chat.turn()
    assert left.startswith(f"⚠️ replying on {FABLE}, not {SPARK} — connection error; "), left
    assert spark_chat.turn() == []
    spark_chat.reopen()
    assert spark_chat.turn() == [f"✅ back on {SPARK}"]


def test_a_failed_turn_inside_an_episode_leaves_it_as_it_was(chat):
    chat.down["primary/model"] = weekly_limit()
    assert len(chat.turn()) == 1
    episode = chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY)
    chat.down.update({"fallback/one": refusal(401, "bad key"), "fallback/two": refusal(401, "bad key")})
    text = chat.failed_turn()
    assert re.match(rf"⚠️ {A} could not answer \(.*(limit|quota).*; (its limit resets|next try after) {CLOCK}\), "
                    rf"so {C} was tried in its place and failed too \(login refused\)\.\n\n", text), text
    assert chat.store.get_session_metadata(KEY, route_episode.METADATA_KEY) == episode
    del chat.down["fallback/one"], chat.down["fallback/two"]
    assert chat.turn() == []
    chat.reopen()
    assert chat.turn() == [f"✅ back on {A}"]


def test_a_turn_that_fails_on_its_expected_route_says_nothing_of_another(chat):
    chat.agent._fallback_chain = []
    chat.down["primary/model"] = refusal(401, "bad key")
    assert "in its place" not in chat.failed_turn()


def test_the_switch_turns_the_failed_turn_sentence_off(spark_chat):
    text = spark_chat.failed_turn(config={"model": {"announce_route_episodes": False}})
    assert "in its place" not in text


def test_a_raw_provider_envelope_stays_hidden_behind_the_sentence(chat):
    """The chat filter knows an envelope by how the text STARTS, so it must run before the sentence goes first."""
    turn = SimpleNamespace(_ctx=SimpleNamespace(source=SimpleNamespace(platform=Platform.DISCORD)))
    raw = "HTTP 500: {'error': 'internal detail'}"
    text = route_episode.with_failed_route(turn, {"failed": True}, raw, "⚠️ A could not answer.")
    assert text.startswith("⚠️ A could not answer.\n\n") and "internal detail" not in text
