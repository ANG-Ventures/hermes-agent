"""t_42fb9f29: the chat line of a wake whose helper gave no result says lost only when the wake was not delivered.
t_14c4efd2: and not while its turn can still run or is retried beside a later wake of the card. A wake whose text reached
no session always gets its line."""

import asyncio
import time

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_home_route as hr
from gateway.config import Platform
from gateway.session import SessionSource
from hermes_cli import kanban_db as kb
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.gateway import test_kanban_boomerang_wake_dispatch as boom

env = boom.env   # the fixture


@pytest.mark.parametrize("stop_file", [False, True])
@pytest.mark.parametrize("failed_part", ["turn", None])
def test_lost_resurface_failed_send_is_queued_and_delivered_once_by_reconcile(env, failed_part, stop_file):
    """t_525de3f0 item 1 + 3: a lost re-surface whose first send fails stays in the pending-handback
    queue; the next reconcile delivers it exactly once, also with the kill switch on (every wake
    surfaces, no new child)."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    env["adapter"].fail_turns = int(failed_part == "turn")
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    state = ah.BoomerangWakeState()
    assert [h["parts"] for h in state.handbacks().values()] == [["turn"] if failed_part else ["line"]]
    if stop_file:
        boom._config(False)
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    boom._ran(env)
    assert asyncio.run(ah.reconcile(env["runner"])) == 0
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"]
    assert env["adapter"].sent == ([   # posted once, for what was true then
        f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); the wake was NOT delivered"]
        if failed_part == "turn" else [])
    assert state.handbacks() == {}
    assert state.get_claim(entry["key"])["resurface_delivered"] is True
    assert len(env["dispatched"]) == 1


@pytest.mark.parametrize("reason, delivered, lines", [
    ("gateway restart, retry spent", True, []),
    ("gateway restart, redispatch failed", False,
     ["⚠️ boomerang-wake lost {tid} (reason: gateway restart, redispatch failed); the wake was NOT delivered"]),
    ("timeout", True, []),
    ("timeout", False, ["⚠️ boomerang-wake lost {tid} (reason: timeout)"]),
])
def test_lost_line_only_when_the_wake_was_not_delivered(env, caplog, reason, delivered, lines):
    """The log line, which scripts read, is the same in both cases."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    env["adapter"].fail_turns = 0 if delivered else 1
    with caplog.at_level("INFO"):
        asyncio.run(ah._lost(env["runner"], entry, reason, ah.BoomerangWakeState()))
    assert env["adapter"].sent == [line.format(tid=tid) for line in lines]
    assert [t.text for t in env["adapter"].handled] == ([f"Task {tid} wake"] if delivered else [])
    assert (f"kanban boomerang-wake: {tid} lost reason={reason} resurfaced delivered={delivered} "
            f"delegation={entry['delegation_id']}") in caplog.messages
    assert (f"kanban boomerang-wake: {tid} no lost line in chat: the wake was delivered "
            f"delegation={entry['delegation_id']}" in caplog.messages) is delivered


def _two_wakes(env):
    """One card with the claims of two events, both children running."""
    tid = boom._card(env)
    boom._worker_close(tid)
    first = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "completed", {})
    return tid, first, boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)


@pytest.mark.parametrize("turn_refused", [False, True])
def test_the_recorded_restart_posts_nothing(env, caplog, turn_refused):
    """2026-12-30 03:48, t_2c73d6d7: a restart cut two helpers of one card. The first wake got the card's one retry and
    waited in the queue, so the second was `retry spent` and re-surfaced (delivered=True); 0.3 s later the retry
    started. The chat was told `lost`. Also with the re-surfaced turn refused: the retry has the card."""
    tid, first, second = _two_wakes(env)
    boom._kill(env, first)
    boom._kill(env, second)
    env["adapter"].fail_turns = int(turn_refused)
    with caplog.at_level("INFO"):
        assert boom._reconcile(env) == 2
    retry = env["dispatched"][-1]
    assert len(env["dispatched"]) == 3 and retry["key"] == f"{first['key']}#restart1"
    assert (f"kanban boomerang-wake: {tid} lost reason=gateway restart, retry spent "
            f"resurfaced delivered={not turn_refused} delegation={second['delegation_id']}") in caplog.messages
    assert env["adapter"].sent == []
    why = (f"a later wake has the card (delegation={retry['delegation_id']} state=claimed)" if turn_refused
           else "the wake was delivered")
    assert f"kanban boomerang-wake: {tid} no lost line in chat: {why} delegation={second['delegation_id']}" in caplog.messages
    boom._reconcile(env)   # a refused turn is still owed
    assert [t.text for t in env["adapter"].handled] == [f"Task {tid} wake"] and env["adapter"].sent == []


@pytest.mark.parametrize("lost, other, silent", [
    ("first", {"state": "running"}, True),
    ("first", {"state": "terminal", "outcome": "surfaced"}, True),
    ("first", {"state": "terminal", "outcome": "lost", "resurface_delivered": True}, True),
    ("first", {"state": "terminal", "outcome": "lost", "resurface_delivered": False}, False),
    ("first", {"state": "terminal", "outcome": "dropped"}, False),
    ("second", {"state": "running"}, False),   # the other wake is the older one
    ("second", {"state": "terminal", "outcome": "surfaced", "resurface_delivered": True}, False),
])
def test_a_refused_wake_has_no_line_yet_while_a_later_one_has_the_card(env, lost, other, silent):
    tid, first, second = _two_wakes(env)
    entry, rest = (first, second) if lost == "first" else (second, first)
    state = ah.BoomerangWakeState()
    state.update_claim(rest["key"], **other)
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], entry, "timeout", state))
    assert env["adapter"].sent == ([] if silent else [f"⚠️ boomerang-wake lost {tid} (reason: timeout)"])


def test_another_cards_wake_or_an_unread_state_does_not_hide_a_lost_wake(env, monkeypatch):
    tid, first, second = _two_wakes(env)
    state = ah.BoomerangWakeState()
    state.update_claim(second["key"], state="terminal", outcome="dropped")
    other = boom._card(env, title="other")
    boom._worker_close(other)
    boom._claimed_entry(env, other, state=ah.STATE_RUNNING)
    line = f"⚠️ boomerang-wake lost {tid} (reason: timeout)"
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], first, "timeout", state))
    assert env["adapter"].sent == [line]

    def unread(*_a):
        raise OSError("state file unread")

    monkeypatch.setattr(ah.wake_queue, "_later_wake", unread)
    env["adapter"].fail_turns = 1
    asyncio.run(ah._lost(env["runner"], second, "timeout", state))
    assert env["adapter"].sent == [line, line]


def test_a_subscribed_chat_that_is_not_the_owners_gets_nothing(env):
    """The wake goes to the card's home; the claim's route is only subscribed, and nothing was lost."""
    owner = env["runner"].session_store.get_or_create_session(
        SessionSource(platform=Platform.DISCORD, chat_id="1553876718639390763", chat_type="group", user_id=boom.HUMAN))
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING, home_sid=owner.session_key)
    ah.BoomerangWakeState().bump_restart_retry(tid)
    boom._kill(env, entry)
    assert asyncio.run(ah.reconcile(env["runner"])) == 1
    assert [(t.text, t.source.chat_id) for t in env["adapter"].handled] == [(f"Task {tid} wake", owner.origin.chat_id)]
    boom._ran(env)
    asyncio.run(ah.reconcile(env["runner"]))
    assert env["adapter"].sent == [] and ah.BoomerangWakeState().handbacks() == {}


# --- a wake whose text reached nobody always leaves a line (the reader's cases on #2669) --------------------------------

def _event(tid, kind):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, kind, {})


def _claim(env, tid, kind, text, **extra):
    _event(tid, kind)
    entry = boom._claimed_entry(env, tid, row=kind, kind=kind)
    return ah.BoomerangWakeState().update_claim(entry["key"], wake_text=text, **extra)


def _end_home(env):
    """The card's home session ended; the subscribed chat (the claim's route) is still there."""
    sid, read = "20261230_ended", hr.read_session_row
    env["monkeypatch"].setattr(hr, "read_session_row", lambda s: {
        "ended_at": 1.0, "end_reason": "new", "session_key": None} if s == sid else read(s))
    return sid


def _told(env, text):
    return any("lost" in s for s in env["adapter"].sent) or any(text in t.text for t in env["adapter"].handled)


def _job_and_review(env):
    """A review card with a running job report (its restart retry spent) whose home session has ended."""
    tid = boom._review_card(env, pr=71)
    boom._dirty(env, 71)
    sid = _end_home(env)
    return tid, sid, _claim(env, tid, "mechanical_wake", "JOB FAILED rc=7", state="running", home_sid=sid)


def _queued(env, tid, kind, **extra):
    _event(tid, kind)
    entry = boom._claimed_entry(env, tid, row=kind, kind=kind)
    env["alive"].discard(entry["key"])
    return ah.BoomerangWakeState().update_claim(entry["key"], state="claimed", queued_at=time.time(), slot_at=None, **extra)


@pytest.mark.parametrize("later", [True, False])
def test_a_later_queued_wake_that_is_dropped_at_its_start_hides_nothing(env, later):
    tid, sid, job = _job_and_review(env)
    state = ah.BoomerangWakeState()
    state.bump_restart_retry(tid)
    other = _queued(env, tid, "review_requested", home_sid=sid) if later else None
    boom._kill(env, job)
    boom._worker_close(tid)
    for _ in range(3):
        boom._reconcile(env)
    assert not later or state.get_claim(other["key"])["outcome"] == "dropped"
    assert state.handbacks() == {} and _told(env, "JOB FAILED")


@pytest.mark.parametrize("reason", ["timeout", "deferred deadman page, dispatch failed"])
@pytest.mark.parametrize("closed", [{"outcome": "acknowledge"}, {"outcome": "superseded"}, {"outcome": "stale"},
                                    {"outcome": "surfaced", "resurface_delivered": False}])
def test_a_later_closed_wake_does_not_hide_a_dead_lettered_one(env, closed, reason):
    tid, sid, job = _job_and_review(env)
    _claim(env, tid, "review_deadman", "review page", state="terminal", **closed)
    asyncio.run(ah._lost(env["runner"], job, reason, ah.BoomerangWakeState()))
    assert ah.BoomerangWakeState().handbacks() == {} and _told(env, "JOB FAILED")


def test_a_refused_finding_is_not_hidden_by_a_queued_wake(env):
    tid = boom._card(env)
    boom._worker_close(tid)
    sid = _end_home(env)
    entry = boom._claimed_entry(env, tid, state="running", home_sid=sid)
    ah.record_surface(entry, "FINDING: the deploy is broken")
    _queued(env, tid, "review_deadman", status="review", home_sid=sid)
    boom._kill(env, entry)
    for _ in range(3):
        boom._reconcile(env)
    assert ah.BoomerangWakeState().handbacks() == {} and _told(env, "FINDING")


@pytest.mark.parametrize("ends", ["dead-lettered", "later wake dropped"])
def test_a_held_line_is_posted_when_the_wait_ends_without_a_turn(env, ends):
    """The home is live and refuses the turn. Nothing is said while a later wake has the card."""
    tid = boom._review_card(env, pr=71)
    boom._dirty(env, 71)
    job = _claim(env, tid, "mechanical_wake", "JOB FAILED rc=7", state="running")
    state = ah.BoomerangWakeState()
    state.bump_restart_retry(tid)
    later = _queued(env, tid, "review_requested")
    env["adapter"].fail_turns = 99
    asyncio.run(ah._lost(env["runner"], job, "timeout", state))
    (did, row), = state.handbacks().items()
    assert row["parts"] == ["turn", "line"] and env["adapter"].sent == []
    if ends == "dead-lettered":
        state.update_handback(did, created_at=time.time() - ah.DEAD_LETTER_AFTER_S - 1)
    else:
        state.update_claim(later["key"], state="terminal", outcome="dropped")
    asyncio.run(ah.deliver_handbacks(env["runner"], state))
    assert env["adapter"].sent == [f"⚠️ boomerang-wake lost {tid} (reason: timeout)"]
    assert [h["parts"] for h in state.handbacks().values()] == ([] if ends == "dead-lettered" else [["turn"]])


def test_a_later_wake_that_is_lost_too_has_its_own_line(env):
    tid, sid, job = _job_and_review(env)
    page = _claim(env, tid, "review_deadman", "page", state="running", home_sid=sid)
    for entry in (job, page):
        asyncio.run(ah._lost(env["runner"], entry, "timeout", ah.BoomerangWakeState()))
    assert env["adapter"].sent == [f"⚠️ boomerang-wake lost {tid} (reason: timeout)"] * 2


@pytest.mark.parametrize("read", ["get_claim", "claims"])
def test_unreadable_claims_post_the_line(env, read):
    tid, first, _second = _two_wakes(env)
    env["adapter"].fail_turns = 1
    real = ah.wake_queue._later_wake

    def broken(state, handback):
        def unread(*_a):
            raise OSError("unread")
        with env["monkeypatch"].context() as m:
            m.setattr(type(state), read, unread)
            return real(state, handback)

    env["monkeypatch"].setattr(ah.wake_queue, "_later_wake", broken)
    asyncio.run(ah._lost(env["runner"], first, "timeout", ah.BoomerangWakeState()))
    assert env["adapter"].sent == [f"⚠️ boomerang-wake lost {tid} (reason: timeout)"]


# --- a turn the session took is not a turn that ran ---------------------------------------------------------------------

def _taken(env, *, age=600.0):
    """A cut wake whose turn the home session took ``age`` seconds ago; no transcript has it."""
    tid = boom._card(env)
    boom._worker_close(tid)
    entry = boom._claimed_entry(env, tid, state=ah.STATE_RUNNING)
    state = ah.BoomerangWakeState()
    asyncio.run(ah._lost(env["runner"], entry, "gateway restart, retry spent", state))
    (did, row), = state.handbacks().items()
    assert row["parts"] == ["line"] and env["adapter"].sent == []   # not known yet: owed
    state.update_handback(did, taken={**row["taken"], "at": row["taken"]["at"] - age})
    return tid, state


def _never_ran(tid):
    return [f"⚠️ boomerang-wake lost {tid} (reason: gateway restart, retry spent); "
            "the session took the wake but no turn ran with it"]


def _drain(env, state):
    asyncio.run(ah.deliver_handbacks(env["runner"], state))
    return env["adapter"].sent


@pytest.mark.parametrize("other_text", [False, True])
def test_a_taken_turn_that_never_ran_has_a_line(env, other_text):
    """/new or a crash emptied the queue. A newer turn about the card is not this wake's text."""
    tid, state = _taken(env)
    if other_text:
        env["adapter"].handled[0].text = f"Task {tid} was reviewed"
        boom._ran(env)
    assert _drain(env, state) == _never_ran(tid) and state.handbacks() == {}
    assert [t.metadata["card_id"] for t in env["adapter"].handled] == [tid]   # not sent twice


def test_a_taken_turn_that_ran_has_none(env, caplog):
    tid, state = _taken(env)
    boom._ran(env)
    with caplog.at_level("INFO"):
        assert _drain(env, state) == [] and state.handbacks() == {}
    assert any(f"{tid} no lost line in chat: its turn ran" in m for m in caplog.messages)


def test_a_turn_that_can_still_run_keeps_its_line_owed(env):
    """Waiting behind a busy session, or a boot that has just restored its queue. The wait ends with the row's 24 h."""
    tid, state = _taken(env)
    env["adapter"]._pending_messages = {env["group"].session_key: env["adapter"].handled[0]}
    assert _drain(env, state) == []
    env["adapter"]._pending_messages = {}
    env["runner"]._gateway_started_at = time.time()
    assert _drain(env, state) == []
    did, = state.handbacks()
    state.update_handback(did, created_at=time.time() - ah.DEAD_LETTER_AFTER_S - 1)
    assert _drain(env, state) == _never_ran(tid)


def test_an_unread_transcript_keeps_the_line_owed(env, monkeypatch):
    tid, state = _taken(env)

    def unread(*_a):
        raise OSError("locked")

    with monkeypatch.context() as m:
        m.setattr(ah.wake_queue, "_turn_seen", unread)
        assert _drain(env, state) == [] and len(state.handbacks()) == 1
    assert _drain(env, state) == _never_ran(tid)


@pytest.mark.parametrize("then", ["claimed", "cancelled"])
def test_a_wake_in_the_saved_queue_keeps_its_line_owed(env, then):
    """``gateway.chat_queue_in_process: false``: the wake waits as a row of the store, for as long as a /stop holds it."""
    tid, state = _taken(env)
    group, turn = env["group"], env["adapter"].handled[0]
    with open_persistence(profile_scope()) as db:
        if db.sessions.get(group.session_id) is None:
            db.sessions.create(NewSession(session_id=group.session_id, source="discord"))
        epoch = db.runtime.begin_epoch(instance_id="test")
        row, _ = db.admissions.admit(epoch=epoch, principal_id="automation:" + group.session_key,
                                     session_id=group.session_id, request_id="wake", payload={"text": turn.text})
        assert _drain(env, state) == [] and len(state.handbacks()) == 1
        if then == "claimed":   # started, its user row not written yet
            assert db.admissions.claim(epoch=epoch, session_id=group.session_id)
            assert _drain(env, state) == [] and len(state.handbacks()) == 1
        else:
            db.admissions.cancel(epoch=epoch, admission_id=row.admission_id)
            assert _drain(env, state) == _never_ran(tid)


def test_a_later_wake_whose_turn_never_ran_stops_holding_the_line(env):
    """The later wake was taken, then dropped from the queue. Its own line says so; the earlier one waits no longer."""
    tid, first, second = _two_wakes(env)
    state = ah.BoomerangWakeState()
    asyncio.run(ah._lost(env["runner"], second, "timeout", state))
    env["adapter"].fail_turns = 99
    asyncio.run(ah._lost(env["runner"], first, "timeout", state))
    assert env["adapter"].sent == []
    did, row = next((d, r) for d, r in state.handbacks().items() if r.get("taken"))
    state.update_handback(did, taken={**row["taken"], "at": row["taken"]["at"] - 600.0})
    _drain(env, state)
    line = f"⚠️ boomerang-wake lost {tid} (reason: timeout)"
    assert sorted(_drain(env, state)) == [line, f"{line}; the session took the wake but no turn ran with it"]
