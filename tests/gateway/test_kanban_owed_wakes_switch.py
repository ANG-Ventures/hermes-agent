"""What a gateway owes its chats is the same with ``records.owed_wakes`` off, shadow and on, and across a switch."""
import asyncio
import json
import time

import pytest

from gateway import kanban_boomerang_wake as bw, kanban_owner_wake as owner, kanban_wake_defer as defer
from gateway import kanban_wake_queue as queue
from gateway.config import Platform
from gateway.session import SessionSource
from tests.gateway import test_kanban_notifier_conversation as conversation_board
from tests.gateway.test_kanban_wake_defer import _human_review_task, _tick
from tests.hermes_cli import kanban_records_board as rec
from hermes_cli import conversations, kanban_db as kb, kanban_db_connect as kbc

rig = conversation_board.rig
MODES = pytest.mark.parametrize("mode", ["off", "shadow", "on"])


def gateway(rig):
    runner = rig.runner()
    runner._adapter_for_source = lambda source: rig.adapter
    runner._active_profile_name = lambda: "default"
    return runner


def tick(rig, monkeypatch, runner):
    runner._running = True
    with monkeypatch.context() as m:
        asyncio.run(_tick(m, runner))


def chat(rig, chat_id, user="member", platform=Platform.TELEGRAM):
    source = SessionSource(platform, chat_id, chat_type="group", user_id=user)
    entry = rig.store.get_or_create_session(source)
    return entry, conversations.upsert(source, profile="default", session_key=entry.session_key,
                                       session_id=entry.session_id)


def turns(rig):
    return [event.source.chat_id for event in rig.adapter.handled]


# --- the wake helpers (gateway/kanban_boomerang_wake.py) ---------------------


def helper_card(rig, tid, *, operator):
    home = ("session_id='operator:apollo', home_kind='operator', home_conversation_id=NULL, home_actor_id='apollo'"
            if operator else f"session_id='{rig.entry.session_key}', home_kind='conversation', home_conversation_id='{rig.cid}'")
    rig.sql(f"UPDATE tasks SET boomerang_wake=1, {home} WHERE id='{tid}'")
    rig.sql(f"UPDATE kanban_notify_subs SET conversation_id='{rig.cid}', user_id=NULL WHERE task_id='{tid}'")


def close(tid):
    with kbc.connect_closing() as conn:
        assert kb.complete_task(conn, tid, summary="done, all shipped", result="ok")


@pytest.fixture
def helpers(rig, monkeypatch):
    """The entries whose helper started."""
    started = []

    async def child(runner, entry, state, run):
        started.append(entry)

    monkeypatch.setattr(bw, "post_logs", lambda text: None)
    monkeypatch.setattr(bw.wake_queue, "run_queued", child)
    monkeypatch.setattr(bw, "_INFLIGHT", {})
    return started


def report(state, entry, text="helper finding"):
    did, row = bw.handback_row(entry, {"action": "surface"}, turn_text=text)
    row.update(parts=["turn"], action="verify")
    state.update_claim(entry["key"], state="terminal", outcome="surfaced", resurface_delivered=False,
                       handback=(did, row))
    return did, row


@MODES
@pytest.mark.parametrize("listed", [True, False])
def test_report_of_a_done_operator_card_arrives(rig, monkeypatch, helpers, mode, listed):
    rec.switch(rig.home, owed_wakes=mode)
    helper_card(rig, rig.tid, operator=True)
    if not listed:   # a subscription whose chat was not recorded
        rig.sql("UPDATE kanban_notify_subs SET conversation_id=NULL")
    close(rig.tid)
    runner = gateway(rig)
    tick(rig, monkeypatch, runner)
    assert helpers
    before = len(turns(rig))
    state = bw.BoomerangWakeState()
    for entry in helpers:
        report(state, entry)
    asyncio.run(bw.deliver_handbacks(runner, state, paced=True))
    assert turns(rig)[before:] and set(turns(rig)[before:]) == {"chat-1"}
    assert not state.dead_letters() and not state.handbacks()


@pytest.mark.parametrize("what", ["open", "handback", "dead"])
@pytest.mark.parametrize("operator", [True, False])
@pytest.mark.parametrize("first,then", [("off", "shadow"), ("off", "on"), ("shadow", "on"), ("on", "shadow")])
def test_helpers_survive_a_switch(rig, monkeypatch, helpers, first, then, operator, what):
    rec.switch(rig.home, owed_wakes=first)
    subject = _human_review_task()
    helper_card(rig, rig.tid, operator=False)
    helper_card(rig, subject, operator=operator)
    close(subject)
    close(rig.tid)
    runner = gateway(rig)
    tick(rig, monkeypatch, runner)
    state = bw.BoomerangWakeState()
    for entry in helpers:
        state.update_claim(entry["key"], state="running")
        if entry["task_id"] == subject and what != "open":
            did, row = report(state, entry)
            if what == "dead":
                state.dead_letter(did, dict(row, reasons={"turn": "gone"}), left=[])
    mine = {e["key"] for e in helpers if e["task_id"] == subject}
    kept = (sorted(k for k, c in state.claims().items() if c["state"] == "running"),
            sorted(state.handbacks()), sorted(state.dead_letters()))
    assert mine and (kept[0] if what == "open" else kept[1] if what == "handback" else kept[2])
    helpers.clear()

    # The gateway starts again: no helper of the last one runs.
    bw._INFLIGHT.clear()
    rec.switch(rig.home, owed_wakes=then)
    fresh = bw.BoomerangWakeState()
    assert kept == (sorted(k for k, c in fresh.claims().items() if c["state"] == "running"),
                    sorted(fresh.handbacks()), sorted(fresh.dead_letters()))
    before = len(turns(rig))

    async def reconcile():
        await bw.reconcile(runner)
        await asyncio.gather(*bw._INFLIGHT.values())

    asyncio.run(reconcile())
    assert rig.tid in {e["task_id"] for e in helpers}
    if what == "open":
        assert subject in {e["task_id"] for e in helpers}
    if what == "handback":
        assert turns(rig)[before:] == ["chat-1"]


@pytest.mark.parametrize("between", ["off", "shadow"])
def test_helpers_survive_on_taken_back_and_set_again(rig, between):
    helper_card(rig, rig.tid, operator=False)

    def entry(event):
        return dict(key=bw.claim_key(None, rig.tid, event), board="default", task_id=rig.tid, event_id=event,
                    kind="completed", row="completed", state="running", claimed_at=time.time(), status="done",
                    delegation_id=f"del-{event}", home_sid=rig.entry.session_key,
                    route={"platform": "telegram", "chat_id": "chat-1"})

    ends, starts, reports = entry(1), entry(2), entry(3)
    state = bw.BoomerangWakeState()
    assert state.claim(ends["key"], ends)
    rec.switch(rig.home, owed_wakes=between)
    state = bw.BoomerangWakeState()
    state.update_claim(ends["key"], state="terminal", outcome="surfaced")
    assert state.claim(starts["key"], starts) and state.claim(reports["key"], reports)
    report(state, reports)
    rec.switch(rig.home, owed_wakes="on")
    for _ in range(2):
        state = bw.BoomerangWakeState()
        assert [k for k, c in state.claims().items() if c["state"] == "running"] == [starts["key"]]
        assert set(state.handbacks()) == {"del-3"} and not state.dead_letters()
    assert state.get_claim(ends["key"])["outcome"] == "surfaced"


@MODES
def test_closed_claims_are_seen(rig, mode):
    rec.switch(rig.home, owed_wakes=mode)
    helper_card(rig, rig.tid, operator=False)
    episode, = rig.sql("SELECT id FROM task_events WHERE kind='review_requested'")[0]
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, rig.tid, "review_deadman", {"episode": episode, "cycle": 0})
    page, = rig.sql("SELECT max(id) FROM task_events")[0]
    state = bw.BoomerangWakeState()
    for event, outcome in ((episode, "surfaced"), (102, "dispatch_failed"), (103, "approve")):
        entry = dict(key=bw.claim_key(None, rig.tid, event), board="default", task_id=rig.tid, event_id=event,
                     kind="review_requested", row=bw.ROW_REVIEW_HUMAN, state="running", claimed_at=time.time(),
                     delegation_id=f"del-{event}", status="review", home_sid="",
                     route={"platform": "telegram", "chat_id": "chat-1"})
        assert state.claim(entry["key"], entry)
        state.update_claim(entry["key"], state="terminal", outcome=outcome, resurface_delivered=True)
    fresh = bw.BoomerangWakeState()
    assert queue.claim_outcomes("default", rig.tid, [episode, 102, 103, 104]) == {
        episode: "surfaced", 102: "dispatch_failed", 103: "approve"}
    items = [dict(event_id=e, kind="completed", trigger="x") for e in (102, 103)]
    card = dict(board="default", task_id=rig.tid, home_sid="", items=items)
    left = asyncio.run(bw.owner_wake_filter(rig.runner(), card, items, rig.entry, dispatch_on=False))
    assert [i["event_id"] for i in left] == [102]
    assert bw.review_episode_answered(fresh, None, rig.tid, page)


def mismatches(caplog):
    return [r.getMessage() for r in caplog.records if "record_mismatch name=owed_wakes" in r.getMessage()]


def test_shadow_reports_a_difference_and_not_an_older_claim(rig, caplog):
    rec.switch(rig.home, owed_wakes="off")
    entry = dict(key=bw.claim_key(None, rig.tid, 7), board="default", task_id=rig.tid, event_id=7, kind="completed",
                 row="completed", state="running", claimed_at=time.time(), delegation_id="del-7", route={}, home_sid="")
    assert bw.BoomerangWakeState().claim(bw.claim_key(None, rig.tid, 7), entry)
    rec.switch(rig.home, owed_wakes="shadow")
    state = bw.BoomerangWakeState()
    state.claims()
    state.update_claim(bw.claim_key(None, rig.tid, 7), status="ready")
    state.claims()
    assert not mismatches(caplog)
    rig.sql("UPDATE boomerang_shadow SET detail='{}'")
    state.claims()
    state.claims()
    assert len(mismatches(caplog)) == 1


@MODES
def test_a_record_that_names_no_event_costs_only_itself(rig, mode):
    path = bw.state_path()
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"claims": {"odd": {"state": "running", "task_id": rig.tid}}, "handbacks": {},
                                "dead_letters": {"d": {"task_id": rig.tid, "claim_key": None, "parts": ["turn"]}}}))
    rec.switch(rig.home, owed_wakes=mode)
    state = bw.BoomerangWakeState()
    assert set(state.dead_letters()) == {"d"}
    entry = dict(board="default", task_id=rig.tid, event_id=7, kind="completed", state="running", delegation_id="del-7")
    key = bw.claim_key(None, rig.tid, 7)
    assert state.claim(key, dict(entry, key=key)) and key in bw.BoomerangWakeState().claims()


# --- deferred wakes (gateway/kanban_wake_defer.py) ---------------------------


def deferred_before(rig, mode, **sub):
    """A wake deferred with the switch off, then the switch goes to ``mode``."""
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    assert not turns(rig)
    rec.switch(rig.home, owed_wakes=mode)


@MODES
def test_earlier_event_of_a_payload_is_not_lost(rig, mode):
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, rig.tid, "review_requested", {"summary": "again"})
    deferred_before(rig, mode)
    from hermes_cli import kanban_wakes as wakes
    newest, = rig.sql("SELECT max(id) FROM task_events WHERE kind='review_requested'")[0]
    ref = wakes.gateway_op("owner", "default", task_id=rig.tid, recipient=rig.cid,
                           events=[[newest, "review_requested"]], boot_id="x")[str(newest)]
    wakes.gateway_op("finish", "default", refs=[ref], state="delivered")
    assert asyncio.run(defer.tick(rig.runner())) == 1
    assert turns(rig) == ["chat-1"]


@MODES
@pytest.mark.parametrize("members", [1, 2])
def test_deferred_wake_keeps_its_chat(rig, mode, members):
    entry, cid = chat(rig, "chat-2")
    if members == 2:
        chat(rig, "chat-1", "other member")
    rig.sql("UPDATE kanban_notify_subs SET conversation_id=NULL")
    rig.sql(f"UPDATE tasks SET session_id='{entry.session_key}', home_kind='conversation', home_conversation_id='{cid}'")
    deferred_before(rig, mode)
    assert asyncio.run(defer.tick(rig.runner())) == 1
    assert turns(rig) == ["chat-1"]


@MODES
def test_mixed_deferral_is_not_replayed(rig, monkeypatch, mode):
    rec.switch(rig.home, owed_wakes="on")
    rig.tick(paused=True)
    rec.switch(rig.home, owed_wakes="off")
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, rig.tid, "review_requested", {"summary": "again"})
    rig.tick(paused=True)
    runner = rig.runner()
    before = defer._state(runner).path.read_bytes()
    assert json.loads(before)
    rec.switch(rig.home, owed_wakes=mode)
    assert asyncio.run(defer.tick(runner)) == 1
    if mode == "on":     # only a recorded wake can tell a restored mirror from a new one
        defer._state(runner).path.write_bytes(before)
        assert asyncio.run(defer.tick(rig.runner())) == 0
    assert turns(rig) == ["chat-1"]


@MODES
@pytest.mark.parametrize("imported", [True, False])
def test_wake_of_a_removed_board_stops_nothing(rig, monkeypatch, mode, imported):
    kb.create_board("old")
    rec.switch(rig.home, owed_wakes="off")
    rig.tick(paused=True)
    runner = gateway(rig)
    pending = defer._state(runner)
    (key, row), = pending.rows.items()
    gone = dict(row, board="old", task_id="t_00000000", sub=dict(row["sub"], task_id="t_00000000"))
    pending.rows = {defer.row_key("old", gone["sub"]): gone}
    if imported:
        gone["wake_refs"] = [["ow_gone", 1, 1]]
    pending.write()
    kb.remove_board("old")
    rec.switch(rig.home, owed_wakes=mode)
    other = _human_review_task()
    helper_card(rig, other, operator=False)
    rig.sql(f"UPDATE tasks SET boomerang_wake=0 WHERE id='{other}'")
    runner = gateway(rig)
    tick(rig, monkeypatch, runner)
    asyncio.run(defer.tick(runner))
    assert turns(rig) == ["chat-1"] and rig.adapter.sent
    if mode == "on":
        assert not defer._state(rig.runner()).rows


@MODES
def test_an_unreadable_board_stops_no_other(rig, monkeypatch, mode):
    rec.switch(rig.home, owed_wakes=mode)
    kb.create_board("sick")
    kbc.connect_closing(board="sick").__enter__().close()
    kb.kanban_db_path("sick").write_bytes(b"no database" * 1000)
    block(rig)
    runner = gateway(rig)
    asyncio.run(owner.tick(runner, use_default_pr_health=False))
    assert turns(rig) == ["chat-1"]


# --- the owner's wake (gateway/kanban_owner_wake.py) -------------------------


@MODES
def test_owner_who_closes_the_last_blocker_is_told(rig, monkeypatch, mode):
    rec.switch(rig.home, owed_wakes=mode)
    rig.sql(f"UPDATE tasks SET boomerang_wake=0, session_id='{rig.entry.session_id}', home_kind='conversation', "
            f"home_conversation_id='{rig.cid}'")
    with kbc.connect_closing() as conn:
        child = kb.create_task(conn, title="next", assignee="worker", parents=[rig.tid])
        ids = [rig.entry.session_id]
        with kb.mutation_actor(session_ids=ids, profile="default", surface="gateway"):
            assert kb.complete_task(conn, rig.tid, summary="done", result="ok")
    runner = gateway(rig)
    with monkeypatch.context() as m:
        m.setattr(owner, "resolve_settings", lambda: (False, ()))
        tick(rig, monkeypatch, runner)
    asyncio.run(owner.tick(runner, use_default_pr_health=False))
    told = [e.text for e in rig.adapter.handled if child in e.text]
    assert len(told) == 1


@MODES
@pytest.mark.parametrize("home", [None, "gone"])
def test_operator_card_block_wakes_its_subscriber(rig, mode, home):
    rec.switch(rig.home, owed_wakes=mode, card_homes="on")
    kind = f"home_kind='conversation', home_conversation_id='{home}'" if home else \
        "home_kind='operator', home_conversation_id=NULL, home_actor_id='apollo'"
    rig.sql(f"UPDATE tasks SET boomerang_wake=0, status='blocked', assignee='worker', session_id='operator:apollo', {kind}")
    rig.sql("""UPDATE task_events SET kind='blocked', payload='{"kind":"needs_input","reason":"choose"}'
               WHERE kind='review_requested'""")
    rig.sql("UPDATE kanban_notify_subs SET user_id='member', chat_type='group', delivery_metadata=NULL")
    asyncio.run(owner.tick(gateway(rig), use_default_pr_health=False))
    assert turns(rig) == ["chat-1"]


@MODES
def test_alerts_home_is_woken_for_a_telegram_subscription(rig, monkeypatch, mode):
    from tests.gateway.test_kanban_notify_alerts_home_wake import ALERTS, HUMAN

    rec.switch(rig.home, owed_wakes=mode)
    home, cid = chat(rig, ALERTS, HUMAN, Platform.DISCORD)
    block(rig)
    # Off and shadow go by the session; only the recorded home still finds the chat of a session that is gone.
    sid = "operator:old" if mode == "on" else home.session_key
    rig.sql(f"UPDATE tasks SET session_id='{sid}', home_kind='conversation', home_conversation_id='{cid}'")
    runner = gateway(rig)
    runner.adapters[Platform.DISCORD] = rig.adapter
    with monkeypatch.context() as m:
        m.setattr(owner, "resolve_settings", lambda: (False, ()))
        tick(rig, monkeypatch, runner)
    assert turns(rig) == [ALERTS]


# --- the board on another computer -------------------------------------------


def block(rig):
    rig.sql(f"UPDATE tasks SET boomerang_wake=0, status='blocked', assignee='worker', "
            f"session_id='{rig.entry.session_key}', home_kind='conversation', home_conversation_id='{rig.cid}'")
    rig.sql("""UPDATE task_events SET kind='blocked', payload='{"kind":"needs_input","reason":"choose"}'
               WHERE kind='review_requested'""")


class Away:
    """The board's home, in this process: it has the board and no conversation store."""

    def __init__(self, monkeypatch, state=None):
        from hermes_cli import kanban_coordinator as co

        self.co, self.real, self.calls, self.fault = co, co.away, [], None
        self.pointer = co.Pointer(home="b-host", ssh="b", state=state or "away")
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(co, "away", self.away)
        monkeypatch.setattr(co, "at_home", self.at_home)

    def away(self, *args, **kwargs):
        if self.fault:
            raise self.fault
        return self.pointer

    def at_home(self, reader, pointer, **kwargs):
        import importlib

        self.calls.append(kwargs.get("action") or reader)
        if self.silent:
            raise self.co.KanbanBoardAway("no answer")

        def unavailable(*args, **kwargs):
            raise conversations.ConversationStoreUnavailable("no chats on this computer")

        module, name = self.co.READERS[reader].split(":")
        with self.monkeypatch.context() as m:
            m.setattr(self.co, "away", lambda *a, **k: None)
            for read in ("get", "of_session", "ids_for", "live", "of_key"):
                m.setattr(conversations, read, unavailable)
            answer = getattr(importlib.import_module(module), name)(**json.loads(json.dumps(kwargs)))
        return json.loads(json.dumps(answer))

    silent = False


@MODES
def test_away_board_wakes_its_owner_once(rig, monkeypatch, mode):
    rec.switch(rig.home, owed_wakes=mode)
    block(rig)
    Away(monkeypatch)
    runner = gateway(rig)
    for _ in range(2):
        asyncio.run(owner.tick(runner, use_default_pr_health=False))
    assert turns(rig) == ["chat-1"]


@MODES
@pytest.mark.parametrize("case", ["unreadable", "moving", "silent"])
def test_away_board_that_cannot_be_asked_costs_no_wake(rig, monkeypatch, mode, case):
    from gateway.kanban_home_link import home_link

    rec.switch(rig.home, owed_wakes=mode)
    block(rig)
    away = Away(monkeypatch)
    runner = gateway(rig)
    defer.prepare(runner)
    if case == "unreadable":
        away.fault = ValueError("not a pointer")
    elif case == "moving":
        away.pointer = away.co.Pointer(home="b-host", ssh="b", state=away.co.MOVING)
    away.silent = case == "silent"
    away.calls.clear()
    told = []
    monkeypatch.setattr(home_link(runner), "scanned", lambda pointer, left: told.append(left))
    assert asyncio.run(owner.tick(runner, use_default_pr_health=False)) == 0
    assert bool(told) == (case == "silent")
    if case == "moving":
        assert not away.calls
    away.fault, away.silent, away.pointer = None, False, away.co.Pointer(home="b-host", ssh="b", state="away")
    assert asyncio.run(owner.tick(runner, use_default_pr_health=False)) == 1


@MODES
@pytest.mark.parametrize("where", ["here", "away"])
def test_comment_on_an_away_board_wakes_its_owner(rig, monkeypatch, mode, where):
    rec.switch(rig.home, owed_wakes=mode, card_homes="on")
    block(rig)
    rig.sql("UPDATE task_events SET kind='created' WHERE kind='blocked'")
    _other, theirs = chat(rig, "chat-2")
    if where == "away":
        Away(monkeypatch)
    runner = gateway(rig)
    asyncio.run(owner.tick(runner, use_default_pr_health=False))   # sets the comment floor
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        for cid, text in ((rig.cid, "mine"), (theirs, "take B")):
            comment = conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                                   (rig.tid, "default", text, int(time.time()))).lastrowid
            payload = {"author": "default", "status": "blocked", "comment_id": comment, "actor_conversation_id": cid}
            conn.execute("INSERT INTO task_events (task_id, kind, payload, actor_session_id, created_at) "
                         "VALUES (?, 'commented', ?, 'some-session', ?)",
                         (rig.tid, json.dumps(payload), int(time.time())))
    for _ in range(owner.ROW_RETRY_LIMIT + 1):
        asyncio.run(owner.tick(runner, use_default_pr_health=False))
    assert turns(rig) == ["chat-1"]
    assert "take B" in rig.adapter.handled[0].text and "mine" not in rig.adapter.handled[0].text


# --- a helper that never started (t_b42db21a) --------------------------------


@pytest.mark.parametrize("mode,state_file", [("off", "kept"), ("shadow", "kept"), ("on", "kept"), ("on", "gone")])
@pytest.mark.parametrize("path", ["owner", "notifier", "both"])
def test_a_helper_that_cannot_start_leaves_the_plain_wake(rig, monkeypatch, helpers, mode, state_file, path):
    """The helper took the row of the owner's own conversation, and no helper ran: the owner gets one plain wake,
    from whichever path comes next, and no second helper starts."""
    rec.switch(rig.home, owed_wakes=mode)
    block(rig)
    rig.sql("UPDATE tasks SET boomerang_wake=1")
    if path != "owner":
        rig.sql("UPDATE tasks SET status='ready'")
        rig.sql("UPDATE task_events SET kind='crashed', payload='{\"error\": \"pid gone\"}' WHERE kind='blocked'")
        rig.sql("UPDATE kanban_notify_subs SET user_id='member'")   # by it the owner's scan knows what was carried
    if path == "notifier":
        monkeypatch.setattr(owner, "resolve_settings", lambda: (False, ()))
    runner, tried = gateway(rig), []

    def no_task(_runner, entry, _state, _run):
        tried.append(entry["task_id"])
        raise RuntimeError("no helper task")

    def one_tick():
        if path != "owner":
            return tick(rig, monkeypatch, runner)
        try:
            asyncio.run(owner.tick(runner, use_default_pr_health=False))
        except RuntimeError as exc:   # on: the failed hand-off ends the tick
            assert mode == "on" and "no helper task" in str(exc)

    monkeypatch.setattr(bw.wake_queue, "run_queued", no_task)
    one_tick()
    assert tried == [rig.tid]
    if mode == "on" and path != "both":   # there the owner's scan came next in the same tick
        assert rig.sql("SELECT recipient, state, holder, outcome FROM owed_wakes") == [
            (rig.cid, "handled", "boomerang", "dispatch_failed")]
    if state_file == "gone":
        bw.state_path().unlink()
    for _ in range(3):
        one_tick()
    assert turns(rig) == ["chat-1"] and tried == [rig.tid] and not helpers
    if mode == "on":
        assert rig.states() == [("delivered",)]


def test_a_plain_wake_that_is_deferred_still_starts_no_second_helper(rig, monkeypatch, helpers):
    """A busy host defers the wake that the owner gets in place of the helper that never started."""
    block(rig)
    rig.sql("UPDATE tasks SET boomerang_wake=1, assignee='human:apollo'")   # only a person's wake is deferred
    event, = rig.sql("SELECT id FROM task_events WHERE kind='blocked'")[0]
    monkeypatch.setattr(owner, "resolve_settings", lambda: (False, ()))

    def no_task(*_args):
        raise RuntimeError("no helper task")

    with monkeypatch.context() as m:
        m.setattr(bw.wake_queue, "run_queued", no_task)
        tick(rig, m, gateway(rig))
    rig.tick(paused=True)
    assert rig.states() == [("deferred",)] and not turns(rig)
    assert queue.claim_outcomes("default", rig.tid, [event]) == {event: "dispatch_failed"}
    assert asyncio.run(defer.tick(rig.runner())) == 1
    assert turns(rig) == ["chat-1"] and not helpers and rig.states() == [("delivered",)]
