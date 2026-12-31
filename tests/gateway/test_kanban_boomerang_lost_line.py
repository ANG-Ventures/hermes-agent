"""t_42fb9f29: the chat line of a wake whose helper gave no result says lost only when the wake was not delivered.
t_14c4efd2: it also says when a later wake of the card is open, and is posted at once whatever that wake does.
t_b43bcc62: "delivered" needs a turn that ran on the wake; the session's acceptance alone is "handed over"."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_wake_freshness as fresh
from gateway import kanban_wake_queue as wq
from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.run import SessionRouteUnavailableError
from gateway.session import SessionSource
from gateway.session_context import _SESSION_TURN_EVENT
from gateway.session_results import run_as_claimed
from hermes_cli import kanban_db as kb
from tests.gateway import test_kanban_boomerang_wake_dispatch as boom
from tests.gateway import test_queued_followup_processing_hooks as followup

env = boom.env   # the fixture


@pytest.mark.parametrize("stop_file", [False, True])
@pytest.mark.parametrize("failed_part", ["turn", "line"])
def test_lost_resurface_failed_send_is_queued_and_delivered_once_by_reconcile(env, failed_part, stop_file):
    """t_525de3f0 item 1 + 3: a lost re-surface whose first send fails stays in the pending-handback
    queue; the next reconcile delivers it exactly once, also with the kill switch on (every wake
    surfaces, no new child)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    setattr(env["adapter"], "fail_turns" if failed_part == "turn" else "fail_sends", 1)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    state = ah.BoomerangWakeState()
    assert state.handbacks()[entry["delegation_id"]]["parts"] == [failed_part]
    if stop_file:
        boom._config(False)
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"]
    assert env["adapter"].sent == [   # the line is posted once, and says what was true when it was posted
        f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered"
        if failed_part == "turn" else
        f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"]
    assert state.handbacks() == {}
    assert state.get_claim(entry["key"])["resurface_delivered"] is True
    assert len(env["dispatched"]) == 1


@pytest.mark.parametrize("reason, delivered, line", [
    ("gateway restart, retry spent", True,
     "boomerang-wake {tid}: helper cut by a gateway restart (retry spent); " + boom.HANDED_OVER),
    ("gateway restart, redispatch failed", False,
     "⚠️ boomerang-wake lost {tid} (reason: gateway restart, redispatch failed); the wake was NOT delivered"),
    ("timeout", True, "boomerang-wake {tid}: no helper result (timeout); " + boom.HANDED_OVER),
    ("timeout", False, "⚠️ boomerang-wake lost {tid} (reason: timeout)"),
])
def test_lost_line_says_whether_the_wake_was_delivered(env, caplog, reason, delivered, line):
    """t_42fb9f29: "lost" with a warning sign only when the owner session did not get the wake. The log line,
    which scripts read, is the same in both cases."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    env["adapter"].fail_turns = 0 if delivered else 1
    with caplog.at_level("INFO", logger="gateway.kanban_boomerang_wake"):
        asyncio.run(ah._lost(env["runner"], entry, reason, ah.BoomerangWakeState()))
    assert env["adapter"].sent == [line.format(tid=tid)]
    assert [t.text for t in env["adapter"].handled] == ([f"Task {tid} wake"] if delivered else [])
    assert (f"kanban boomerang-wake: {tid} lost reason={reason} resurfaced delivered={delivered} "
            f"delegation={entry['delegation_id']}") in caplog.messages


@pytest.mark.parametrize("home_gone", [False, True])
@pytest.mark.parametrize("line_retried", [False, True])
def test_a_subscribed_chat_that_is_not_the_owners_is_not_told_it_has_the_wake(env, monkeypatch, line_retried, home_gone):
    """Prism d7b5cdb7cf11: the line goes to the claim's route, the wake to the card's home. Neither route changes."""
    owner = env["runner"].session_store.get_or_create_session(
        SessionSource(platform=Platform.DISCORD, chat_id="1553876718639390763", chat_type="group", user_id=boom.HUMAN))
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING, home_sid=owner.session_key)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    env["adapter"].fail_sends = int(line_retried)
    chats, send, admit = [], env["adapter"].send, ah.resurface

    async def spy(chat_id, *args, **kw):
        chats.append(chat_id)
        return await send(chat_id, *args, **kw)

    async def turn_then_home_gone(*args, **kw):
        ok = await admit(*args, **kw)
        if home_gone:   # after the turn's receipt
            monkeypatch.setattr(ah, "_entry_home", lambda *_a: None)
        return ok

    monkeypatch.setattr(env["adapter"], "send", spy)
    monkeypatch.setattr(ah, "resurface", turn_then_home_gone)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    asyncio.run(ah.reconcile(env["runner"]))
    assert [(t.text, t.source.chat_id) for t in env["adapter"].handled] == [(f"Task {tid} wake", owner.origin.chat_id)]
    assert env["adapter"].sent == [f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); the wake was "
                                   "handed over to the card's owner session, not to this chat; whether a turn ran on it is not known"]
    assert set(chats) == {boom.CHAT}
    assert ah.BoomerangWakeState().handbacks() == {}


def _two_wakes(env):
    """One card with the claims of two events, both children running."""
    tid = boom._card(env)
    boom._worker_close(tid)
    first = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "completed", {})
    return tid, first, boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)


@pytest.mark.parametrize("turn_refused", [False, True])
def test_the_recorded_restart_says_a_later_wake_is_queued(env, turn_refused):
    """2026-12-30 03:48, t_2c73d6d7: a restart cut two helpers of one card. The first wake got the card's one retry and
    waited in the queue, so the second was `retry spent` and re-surfaced (delivered=True); 0.3 s later the retry
    started. The chat was told `lost` and nothing about the retry."""
    tid, first, second = _two_wakes(env)
    boom._kill(env, first)
    boom._kill(env, second)
    env["adapter"].fail_turns = int(turn_refused)
    assert boom._reconcile(env) == 2
    assert env["dispatched"][-1]["key"] == f"{first['key']}#restart1"
    line = (f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered" if turn_refused
            else f"boomerang-wake {tid}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}")
    assert env["adapter"].sent == [f"{line}; a later wake for this card is queued"]
    boom._reconcile(env)   # a refused turn is still owed; the line is not
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"] and len(env["adapter"].sent) == 1


@pytest.mark.parametrize("lost, other, says", [
    ("first", {"state": "claimed"}, "; a later wake for this card is queued"),
    ("first", {"state": "running"}, "; a later wake for this card has started"),
    ("first", {"state": "terminal", "outcome": "surfaced", "resurface_delivered": True}, ""),
    ("second", {"state": "running"}, ""),   # the other wake is the earlier one
    ("first", None, ""),   # the claims cannot be read
])
def test_another_wake_of_the_card_never_removes_the_line(env, monkeypatch, lost, other, says):
    tid, *pair = _two_wakes(env)
    mine, its = pair if lost == "first" else pair[::-1]
    state = ah.BoomerangWakeState()
    if other:
        state.update_claim(its["key"], **other)
    else:
        monkeypatch.setattr(ah.BoomerangWakeState, "claims", lambda _self: 1 / 0)
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], mine, "timeout", state))
    assert env["adapter"].sent == [f"⚠️ boomerang-wake lost {tid} (reason: timeout){says}"]


def _starts_a_turn(runner, event, result):
    """The real start of a turn on *event* in an idle session; its agent run ends with *result*."""
    key = event.metadata["gateway_session_key"]
    runner.hooks = SimpleNamespace(emit=AsyncMock())
    runner._session_db = None
    runner._running_agents = {}
    runner._hmwa_resolve_session = AsyncMock(return_value=(event.source, runner.session_store.list_sessions()[0], key))
    runner._hmwa_check_persisted_route = AsyncMock(return_value=None)
    runner._hmwa_prepare_turn = AsyncMock(return_value=(
        runner._PreparedTurn([], "", event.text, event.text, None, None), {}))
    runner._pinned_channel_inputs = lambda *_a, **_kw: ("", event.source)
    runner._clear_session_env = lambda _tokens: None

    async def run_agent(message, **_kw):
        agent = SimpleNamespace(run_conversation=lambda _text: result)
        _SESSION_TURN_EVENT.set(event)   # ``_set_session_env``, which the stubbed turn preparation leaves out
        run_as_claimed(agent, message, {})
        raise asyncio.CancelledError   # what the gateway does with the result is not the subject

    runner._run_agent = run_agent
    return runner._handle_message_with_agent_admitted(event, event.source, key, 1)


RESULTS = {   # as the agent reports them; a provider limit counts the call it did not send
    "ran": {"api_calls": 1, "completed": True},
    "no session lease": {"api_calls": 0, "completed": False},
    "provider limit": {"api_calls": 1, "completed": False, "failed": True},
}


@pytest.mark.parametrize("turn, says", [
    ("ran", "boomerang-wake {tid}: helper cut by a gateway restart (retry spent); the wake was delivered to this session"),
    ("never ran", f"boomerang-wake {{tid}}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"),
    ("no session lease", f"boomerang-wake {{tid}}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"),
    ("provider limit", f"boomerang-wake {{tid}}: helper cut by a gateway restart (retry spent); {boom.HANDED_OVER}"),
    ("refused", "⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered"),
])
def test_the_line_says_delivered_only_when_a_turn_ran_on_the_wake(env, monkeypatch, turn, says):
    """The line is posted by the same reconcile in every case; only its words differ."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    adapter, admit = env["adapter"], env["adapter"].handle_message
    adapter.fail_turns = int(turn == "refused")

    async def handle(event):
        await admit(event)
        if result := RESULTS.get(turn):
            with pytest.raises(asyncio.CancelledError):
                await _starts_a_turn(env["runner"], event, result)

    monkeypatch.setattr(adapter, "handle_message", handle)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    assert adapter.sent == [says.format(tid=tid)]


@pytest.mark.asyncio
@pytest.mark.parametrize("ends", ["ran", "stopped", "stopped in preflight", "no model route"])
async def test_a_queued_wake_had_its_turn_only_when_its_followup_ran(monkeypatch, tmp_path, ends):
    """The other start of a turn: a wake that waited behind a running one. The last two are refused by the turn's own
    worker, after the follow-up has started (Prism 285da971e1ed)."""
    class Agent(followup._TwoTurnAgent):
        calls = []

        def run_conversation(self, *args, **kw):
            return {**super().run_conversation(*args, **kw), "completed": True}

    followup._install_fake_agent(monkeypatch, tmp_path, Agent)
    adapter = followup.HookRecordingAdapter()
    runner, did = followup._make_runner(adapter), f"del-{ends}"
    adapter._pending_messages[followup.SESSION_KEY] = MessageEvent(
        text="the wake", source=followup._source(), internal=True,
        metadata={fresh.META_KEY: [fresh.card_entry(None, "t_queued", ["completed"], 1, "the wake", delegation_id=did)]})
    monkeypatch.setattr(fresh, "read_status", lambda *_a: "review")
    resolve, routes, stopped = runner._resolve_session_agent_runtime, [], []

    def resolve_route(*args, **kw):
        if Agent.calls:   # the follow-up's
            routes.append(ends)
            if ends == "no model route":
                raise SessionRouteUnavailableError("no credentials")
            stopped.extend([True] if ends == "stopped in preflight" else [])
        return resolve(*args, **kw)

    monkeypatch.setattr(runner, "_resolve_session_agent_runtime", resolve_route)
    monkeypatch.setattr(runner, "_run_still_current_fn", lambda *_a: lambda: not stopped)
    if ends == "stopped":
        monkeypatch.setattr(runner, "_followup_superseded", lambda *_a: True)
    await runner._run_agent(message="first", context_prompt="", history=[], source=followup._source(),
                            session_id="wake-turn", session_key=followup.SESSION_KEY)
    assert bool(routes) is (ends != "stopped")
    assert Agent.calls == (["first", "the wake"] if ends == "ran" else ["first"])
    assert ("", "t_queued", did) in fresh._RELEASED   # in every case: release is no proof
    assert fresh.was_in_turn(None, "t_queued", did) is (ends == "ran")


@pytest.mark.parametrize("cards", [5, [5], None])
def test_a_malformed_wake_marker_does_not_cost_the_turn_its_result(cards):
    event = SimpleNamespace(metadata={fresh.META_KEY: cards})
    assert fresh.note_in_turn(event, {"completed": True}) is None


@pytest.mark.parametrize("read", ["_route_is_home", "_later_wake"])
def test_a_board_that_does_not_answer_does_not_hold_the_line(env, monkeypatch, read):
    """With ``records.owed_wakes`` on, both reads can ask a board on another computer (ssh, up to 600 s each)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    answer, posted_first, send = threading.Event(), [], env["adapter"].send

    def hangs(*_args):
        answer.wait(30)
        return True if read == "_route_is_home" else "; late"

    async def post(*args, **kw):
        posted_first.append(not answer.is_set())
        answer.set()   # so that the loop can close
        return await send(*args, **kw)

    hangs.__name__ = read
    monkeypatch.setattr(wq, read, hangs)
    monkeypatch.setattr(wq, "WORDING_WAIT_S", 0.05)
    monkeypatch.setattr(env["adapter"], "send", post)
    asyncio.run(ah._lost(env["runner"], entry, "timeout", ah.BoomerangWakeState()))
    where = "" if read == "_route_is_home" else " to this session"   # unread: the line names no session
    assert env["adapter"].sent == [f"boomerang-wake {tid}: no helper result (timeout); the wake was handed over"
                                   f"{where}; whether a turn ran on it is not known"]
    assert posted_first == [True]
