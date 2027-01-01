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
from tests.gateway.test_kanban_owed_wakes_switch import MODES, chat, gateway, helpers, tick, turns  # noqa: F401
from tests.gateway.test_kanban_wake_defer import FakeDispatcher
from tests.gateway import test_person_first_stop_hold_matrix as stop
from tests.gateway.test_steer_command import _make_runner, _make_source, _session_entry
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_notify as kbn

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


async def steered_turn(monkeypatch, tmp_path, *first, **rig_options):
    """A running turn of the real gateway with the *first* messages and then a card wake in its steer buffer, unread."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    rig = stop._steer_rig(monkeypatch, tmp_path, "per_item", **rig_options)
    await stop._start(rig)
    for text in first:
        assert await stop._steer(rig, text)
    event = wake(7)
    event.source = stop._source()
    assert (await rig.runner._resolve_busy_steer_or_redirect(event, stop.KEY, "steer", stop._agent(rig))).steered
    assert outcomes() == [("delivered", None)]
    return rig


def outcomes():
    return [(r["action"], r.get("reason")) for r in rows(7)]


@pytest.mark.parametrize("command, reason", (("/stop", "unread at stop_command"), ("/new", "unread at new_command")))
@pytest.mark.asyncio
async def test_a_steered_wake_that_a_stop_discards_unread_ends_as_dropped(tmp_path, monkeypatch, command, reason):
    """Prism 0a04efab3593: the wake never reached a model, but its last row said delivered (t_379c0175)."""
    rig = await steered_turn(monkeypatch, tmp_path)
    await (stop._stop(rig) if command == "/stop" else stop._reset(rig))
    await rig.settle(expect=1)
    assert rig.calls == ["ping"]
    assert outcomes() == [("delivered", None), ("dropped", reason)]
    last = rows(7)[-1]
    assert (last["class"], last["stage"], last["revises"]) == (fresh.UNREAD, "steer", "delivered")


@pytest.mark.asyncio
async def test_a_steered_wake_the_turn_had_read_stays_delivered_after_a_stop(tmp_path, monkeypatch):
    rig = await steered_turn(monkeypatch, tmp_path)
    assert "t_1 completed" in stop._agent(rig)._drain_pending_steer()   # a tool batch ended: the turn has the text
    await stop._stop(rig)
    await rig.settle(expect=1)
    assert outcomes() == [("delivered", None)]


@pytest.mark.asyncio
async def test_a_hard_cancel_that_wipes_the_buffer_says_so(tmp_path, monkeypatch):
    rig = await steered_turn(monkeypatch, tmp_path)
    stop._abort_wipe(stop._agent(rig))
    await stop._stop(rig)
    await rig.settle(expect=1)
    assert outcomes() == [("delivered", None), ("dropped", "the turn was stopped before it read the wake")]


@pytest.mark.parametrize("then, last", (("/queue run", "delivered"), ("/queue clear", "dropped")))
@pytest.mark.asyncio
async def test_a_wake_joined_to_a_persons_held_message_shares_its_end(tmp_path, monkeypatch, then, last):
    rig = await steered_turn(monkeypatch, tmp_path, "xsteer")
    await stop._stop(rig)
    await rig.settle(expect=1)
    assert stop._held_tokens(rig) == ["xsteer"] and outcomes() == [("delivered", None)]
    await rig.adapter.handle_message(stop._msg(then))
    await rig.settle(expect=2 if last == "delivered" else 1)
    assert not stop._held_tokens(rig) and outcomes()[-1][0] == last
    assert any("t_1 completed" in call for call in rig.calls) is (last == "delivered")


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


@MODES
@pytest.mark.parametrize("owner", ["worker", "human:apollo"])
def test_a_later_event_that_goes_out_at_once_ends_the_waiting_one(busy, mode, owner):
    """The gate clears on the tick that reads the later event: that one's turn is the last word, not the older text
    after it (Prism 0091eea6290a, 22a5327f8843)."""
    rec.switch(busy.home, owed_wakes=mode)
    busy.sql(f"UPDATE tasks SET status='review', assignee='{owner}'")
    first = write(busy, "review_requested", summary="revision A")
    gate = busy.gateway._kanban_wake_gate
    admitting = gate._dispatcher_state
    if owner != "worker":   # host load alone does not hold a person's handback back
        gate._dispatcher_state = FakeDispatcher("proc_paused")
    assert busy.go(184.0) == 0
    gate._dispatcher_state = admitting
    last = write(busy, "review_requested", summary="revision B")
    assert busy.go(1.0) == 1 and busy.go(1.0) == 1
    assert "revision B" in busy.adapter.handled[0].text
    assert busy.adapter.handled[0].metadata[fresh.META_KEY][0]["events"] == [last]
    assert [r["action"] for r in rows(first)] == ["deferred", "replaced"]
    assert not defer.PendingWakes(defer.state_path()).rows      # a restart does not bring it back
    assert not busy.sql("SELECT id FROM owed_wakes WHERE state IN ('owed', 'deferred', 'claimed')")


def test_a_later_event_a_helper_takes_ends_the_waiting_one(busy, helpers):  # noqa: F811
    first = complete(busy)
    assert busy.go(184.0) == 0
    with kbc.connect_closing() as conn:     # its close ended the subscription; the reopened card has it again
        kbn.add_notify_sub(conn, task_id=busy.tid, platform="telegram", chat_id="chat-1", chat_type="dm",
                           delivery_mode="notify+wake")
    busy.sql("UPDATE tasks SET status='ready', boomerang_wake=1")
    busy.sql(f"UPDATE kanban_notify_subs SET conversation_id='{busy.cid}', last_event_id={first}")
    last = complete(busy)
    assert busy.go(1.0) == 0 and [e["event_id"] for e in helpers] == [last]
    assert [r["action"] for r in rows(first)] == ["deferred", "replaced"]


@MODES
def test_a_later_event_whose_turn_fails_leaves_the_waiting_one(busy, mode, monkeypatch):
    rec.switch(busy.home, owed_wakes=mode)
    busy.sql("UPDATE tasks SET status='review'")
    write(busy, "review_requested", summary="revision A")
    assert busy.go(184.0) == 0
    write(busy, "review_requested", summary="revision B")
    push, texts = busy.adapter.handle_message, []

    async def fails_once(event):
        texts.append(event.text)
        if len(texts) == 1:
            raise RuntimeError("down")
        return await push(event)

    monkeypatch.setattr(busy.adapter, "handle_message", fails_once)
    assert busy.go(1.0) == 1 and "revision A" in busy.adapter.handled[0].text


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_the_turn_of_another_profile_in_the_chat_is_not_this_ones(busy, mode, monkeypatch):
    """The owner's session is another profile's in the same chat (Prism 40cfdc19e67c)."""
    rec.switch(busy.home, owed_wakes=mode)
    monkeypatch.setattr(type(busy.gateway), "_wake_route_profile", lambda *a: "aegis")
    monkeypatch.setattr(type(busy.gateway), "_build_wake_source", lambda self, *a, **kw: (busy.entry.origin, None))
    busy.sql("UPDATE tasks SET status='blocked'")
    write(busy, "blocked", reason="which key?", kind="needs_input")
    assert busy.go(184.0) == 1      # the owner side, as default
    assert busy.go(1.0) == 2        # the subscription's own, as aegis


def test_an_event_added_again_after_a_restart_does_not_replace_itself(tmp_path):
    state = defer.PendingWakes(tmp_path / "pending.json")
    sub = {"task_id": "t_1", "platform": "telegram", "chat_id": "chat-1", "conversation_id": "c"}
    for _ in range(2):
        row = state.add(board="default", sub=sub, sub_profile=None, cursor=5, kinds=["completed"], text="x",
                        reason="busy", owner="", home_sid=None, session_key="k", event_ts=1, events=[[5, "completed"]],
                        wake_refs=[[1, 2, 1]], owner_may_claim=True)
    assert row["wake_refs"] == [[1, 2, 1]] and not row["replaced_refs"]
