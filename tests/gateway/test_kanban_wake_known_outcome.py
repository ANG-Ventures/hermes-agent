"""Three ends of a card event that left no record (t_3df05052): a wake steered into the chat's running turn, a helper's
report refused as stale, and a wake the contention gate sent as a plain line, which now also comes later."""
import asyncio
import json

import pytest

from gateway import kanban_boomerang_wake as bw, kanban_wake_defer as defer, kanban_wake_freshness as fresh
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import build_session_key
from tests.agent.test_steer_turn_closed import _SteerableStub
from tests.gateway import test_kanban_notifier_conversation as conversation_board
from tests.gateway.test_kanban_boomerang_wake_dispatch import REPO, _card, _claimed_entry, _handback, env  # noqa: F401
from tests.gateway.test_kanban_owed_wakes_switch import MODES, chat, gateway, tick, turns
from tests.gateway.test_steer_command import _make_runner, _make_source, _session_entry
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc

rig = conversation_board.rig


@pytest.fixture(autouse=True)
def _memos():
    for memo in (fresh._LOGGED, fresh._HANDED, fresh._RELEASED):
        memo.clear()


def rows(event=None):
    found = [json.loads(line) for path in sorted(fresh.release_log_dir().glob("*.jsonl"))
             for line in path.read_text(encoding="utf-8").splitlines()]
    return [r for r in found if event is None or r.get("event") == event]


# --- a steered wake ----------------------------------------------------------


def wake(*events):
    return MessageEvent(
        text="[kanban] Task t_1 completed", message_type=MessageType.TEXT, source=_make_source(), internal=True,
        metadata={fresh.META_KEY: [fresh.card_entry(None, "t_1", ["completed"], 1, "text", events=events)]})


@pytest.mark.asyncio
async def test_a_steered_wake_has_a_delivered_row_per_event(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, _adapter = _make_runner(_session_entry())
    key = build_session_key(_make_source())
    runner._running_agents[key] = agent = _SteerableStub()
    assert await runner._steer_busy_followup(wake(7, 8), key, agent) == "steered"
    assert [(r["event"], r["card"], r["action"], r["stage"]) for r in rows()] == [
        (7, "t_1", "delivered", "steer"), (8, "t_1", "delivered", "steer")]


@pytest.mark.asyncio
async def test_a_wake_that_is_not_steered_has_no_row_yet(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    runner, _adapter = _make_runner(_session_entry())
    key = build_session_key(_make_source())
    runner._running_agents[key] = agent = _SteerableStub()
    monkeypatch.setattr(runner, "_try_agent_verb", lambda *a, **kw: False)
    assert await runner._steer_busy_followup(wake(7), key, agent) == "unsteerable"
    assert not fresh.release_log_dir().exists()


# --- a helper's report refused as stale --------------------------------------


def test_a_refused_report_says_why(env):  # noqa: F811
    tid = _card(env)
    _handback(tid, 71)
    entry = _claimed_entry(env, tid, row="own_repo_review_human", kind="review_requested")
    state = bw.BoomerangWakeState()
    state.update_claim(entry["key"], state=bw.STATE_TERMINAL, outcome="surfaced", reason="child surfaced it",
                       resurfaced=True, resurface_delivered=False)
    bw.enqueue_handback(entry, {"summary": "ready"}, state=state, turn_text="the report")
    env["health"][(REPO, 71)] = {"state": "merged"}
    assert asyncio.run(bw.deliver_handbacks(env["runner"], state)) == 0 and not env["adapter"].handled
    why = f"summarized PR merged: {REPO}#71"
    row, = rows(entry["event_id"])
    assert (row["action"], row["class"], row["reason"], row["delegation"]) == (
        "dropped", fresh.STALE_SUPERSEDED, why, entry["delegation_id"])
    claim = state.get_claim(entry["key"])
    assert (claim["not_sent"], claim["outcome"], claim["reason"]) == (why, "surfaced", "child surfaced it")


# --- a wake sent as a plain line ---------------------------------------------


@pytest.fixture
def busy(rig, monkeypatch):
    """A worker's card of the chat, its earlier events read. ``go(load)``: one real tick of the gateway; the turns so
    far."""
    rig.sql("UPDATE tasks SET assignee='worker', boomerang_wake=0, "
            f"session_id='{rig.entry.session_key}', home_kind='conversation', home_conversation_id='{rig.cid}'")
    rig.sql("UPDATE kanban_notify_subs SET last_event_id=(SELECT MAX(id) FROM task_events)")
    runner = gateway(rig)

    def go(load):
        runner._kanban_wake_gate._loadavg = lambda: (load,) * 3
        runner._kanban_wake_gate._sampled_at = None
        tick(rig, monkeypatch, runner)
        return len(rig.adapter.handled)

    rig.go, rig.gateway = go, runner
    return rig


def write(busy, event, **payload):
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, busy.tid, event, payload or None)
    return busy.sql("SELECT MAX(id) FROM task_events")[0][0]


def complete(busy):
    with kbc.connect_closing() as conn:
        assert kb.complete_task(conn, busy.tid, summary="all shipped", result="ok", force=True)
    return busy.sql("SELECT MAX(id) FROM task_events WHERE kind='completed'")[0][0]


@MODES
def test_a_downgraded_completion_comes_once_when_the_gate_clears(busy, mode):
    rec.switch(busy.home, owed_wakes=mode)
    event = complete(busy)
    assert busy.go(184.0) == 0 and "(notify: host load 184)" in busy.adapter.sent[-1]
    row, = rows(event)
    assert (row["action"], row["class"], row["reason"]) == ("deferred", fresh.DOWNGRADED, "host load 184")
    assert busy.go(184.0) == 0      # still busy
    assert busy.go(1.0) == 1
    told, = busy.adapter.handled
    assert "all shipped" in told.text and "(deferred 0m under host load 184)" in told.text
    assert told.metadata[fresh.META_KEY][0]["events"] == [event]
    assert busy.go(1.0) == 1 and len(busy.adapter.sent) == 1
    assert not fresh.filter_event(told) and rows(event)[-1]["action"] == "delivered"


def test_a_downgraded_completion_comes_at_the_ceiling(busy, monkeypatch):
    complete(busy)
    assert busy.go(184.0) == 0
    monkeypatch.setattr(defer, "ceiling_seconds", lambda: 0)
    assert busy.go(184.0) == 1 and busy.go(184.0) == 1


@MODES
def test_the_owner_side_and_the_deferral_send_one_turn(busy, mode):
    """A block wakes the card's owner whatever the load: then nothing is left to send when the gate clears."""
    rec.switch(busy.home, owed_wakes=mode)
    busy.sql("UPDATE tasks SET status='blocked'")
    write(busy, "blocked", reason="which key?", kind="needs_input")
    assert busy.go(184.0) == 1
    assert busy.go(1.0) == 1 and turns(busy) == ["chat-1"]
    assert not defer._state(busy.gateway).rows


def test_a_subscriber_that_is_not_the_home_gets_its_own_turn(busy):
    """The owner side wakes the card's home only."""
    entry, other = chat(busy, "chat-2")
    busy.sql(f"UPDATE tasks SET status='blocked', session_id='{entry.session_key}', home_conversation_id='{other}'")
    write(busy, "blocked", reason="which key?", kind="needs_input")
    busy.go(184.0)
    assert turns(busy) == ["chat-2"]
    busy.go(1.0)
    assert sorted(turns(busy)) == ["chat-1", "chat-2"]


def test_a_later_event_takes_the_place_of_a_waiting_one(busy):
    busy.sql("UPDATE tasks SET status='ready'")
    first = write(busy, "changes_requested", reason="tests are red")
    assert busy.go(184.0) == 0
    last = complete(busy)
    assert busy.go(184.0) == 0
    assert [r["action"] for r in rows(first)] == ["deferred", "replaced"]
    assert busy.go(1.0) == 1
    assert busy.adapter.handled[0].metadata[fresh.META_KEY][0]["events"] == [last]


def test_a_waiting_wake_whose_card_moved_on_says_so(busy):
    busy.sql("UPDATE tasks SET status='review'")
    event = write(busy, "review_requested", summary="ready")
    assert busy.go(184.0) == 0
    busy.sql("UPDATE tasks SET status='archived'")
    assert busy.go(1.0) == 0
    assert [(r["action"], r["reason"]) for r in rows(event)] == [
        ("deferred", "host load 184"), ("dropped", "card is archived")]


@MODES
def test_a_block_the_owner_side_leaves_alone_still_gets_its_turn(busy, mode):
    """An ordinary block asks nobody, so the owner side sends nothing for it (Prism 88d4ad3ed495)."""
    rec.switch(busy.home, owed_wakes=mode)
    busy.sql("UPDATE tasks SET status='blocked'")
    write(busy, "blocked", reason="the fixture is broken")
    assert busy.go(184.0) == 0
    assert busy.go(1.0) == 1 and busy.go(1.0) == 1


@MODES
def test_a_foreign_subscriber_gets_its_turn_beside_the_home(busy, mode):
    rec.switch(busy.home, owed_wakes=mode)
    entry, other = chat(busy, "chat-2")
    busy.sql(f"UPDATE tasks SET status='blocked', session_id='{entry.session_key}', home_conversation_id='{other}'")
    write(busy, "blocked", reason="which key?", kind="needs_input")
    busy.go(184.0)
    busy.go(1.0)
    assert sorted(turns(busy)) == ["chat-1", "chat-2"]


def test_a_comment_of_another_person_does_not_end_a_workers_card_wake(busy):
    """The card names no person, so a person's name on a comment does not say that this chat acted (099b1241b3cd)."""
    complete(busy)
    assert busy.go(184.0) == 0
    write(busy, "commented", author="human:other", len=3)
    assert busy.go(1.0) == 1


def test_the_receipt_of_a_replaced_event_sends_no_second_turn(busy):
    """The owner side sent the block at once; the send-back it replaced has no turn of its own (bc2985cae937)."""
    busy.sql("UPDATE tasks SET status='ready'")
    first = write(busy, "changes_requested", reason="tests are red")
    assert busy.go(184.0) == 0
    busy.sql("UPDATE tasks SET status='blocked'")
    write(busy, "blocked", reason="which key?", kind="needs_input")
    assert busy.go(184.0) == 1
    assert busy.go(1.0) == 1
    assert [r["action"] for r in rows(first)] == ["deferred", "replaced"]
    assert not busy.sql("SELECT id FROM owed_wakes WHERE state IN ('owed', 'deferred', 'claimed')")
