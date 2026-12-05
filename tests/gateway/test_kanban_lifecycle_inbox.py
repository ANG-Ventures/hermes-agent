"""t_16b4b185: a lifecycle notice for a card the subscriber chat does not own is an agent-inbox item, not a post.

2026-12-01 22:26:44 the notifier posted "🛑 [default] Kanban t_9c1f1ff7 review requested changes/BLOCK ..." to
#apollo: the card is homed in session 20261111_224326_f1a10ee6 (#alerts), and hermes-home's
kanban-notify-route-sweep had moved its #alerts subscriber row to #apollo. Real notifier path, one tick per run.

"Main" baseline in every comparison: the same tick with ``foreign_card`` forced False, i.e. the new block skipped,
which is exactly main's code path. The wake (``adapter.handled``) must be identical between the two runs.
Hermetic: a stub fleet agent-inbox library in tmp records calls; state.db reads are stubbed.
"""
import asyncio
import json

import pytest

from gateway import kanban_home_route as hr
from gateway import kanban_lifecycle_inbox as li
from gateway import kanban_watchers as kw
from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

SESSION_A = "20261111_224326_f1a10ee6"   # the card's home: session in the "alerts-chat"
SUB_SESSION = "20261117_104347_b0ea9523"  # a session living in the subscriber chat "apollo-chat"
ORIGINS = {
    SESSION_A: {"platform": "telegram", "chat_id": "alerts-chat", "chat_type": "group"},
    SUB_SESSION: {"platform": "telegram", "chat_id": "apollo-chat", "chat_type": "group",
                  "user_id": "ace", "profile": "default"},
}

STUB_LIB = '''
import json
from pathlib import Path

def inbox_dir(root):
    return Path(root) / "inbox"

def stamp_key(k):
    return str(k)

class Inbox:
    def __init__(self, d):
        self.d = Path(d)
        self.d.mkdir(parents=True, exist_ok=True)
        self.f = self.d / "calls.jsonl"
    def _log(self, row):
        with self.f.open("a") as fh:
            fh.write(json.dumps(row) + "\\n")
    def record(self, producer, sev, message, now=None, hold_check=False):
        self._log({"op": "record", "producer": producer, "sev": sev, "message": message})
        return {"id": "item1", "state": "open", "owner": None}
    def ack(self, iid, owner, note=None, now=None, notify=None):
        self._log({"op": "ack", "id": iid, "owner": owner, "note": note})
        return {"id": iid, "state": "acked", "owner": owner}
'''


class RecordingAdapter:
    def __init__(self):
        self.sent = []
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


async def _run_one_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return None
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


SEND_BACK = {"reason": "SEND-BACK, one round", "reviewer": "human:apollo",
             "implementer": "daedalus", "status": "ready"}


def _card(*, home=SESSION_A, kind="changes_requested", payload=None, actor=None, mode="notify+wake", then=(),
          run_meta=None, ready_child=False):
    """A card homed in ``home`` with a subscriber row on "apollo-chat" and one ``kind`` event, then
    the ``then`` events ``(kind, payload, actor)`` in order (all claimed by the same tick). ``run_meta``:
    the first event rides an ended run carrying that ``task_runs.metadata``."""
    conn = kbc.connect()
    try:
        task_id = kb.create_task(conn, boomerang_wake=False, title="card under test",
                                 assignee="daedalus", session_id=home)
        kbn.add_notify_sub(conn, task_id=task_id, platform="telegram", chat_id="apollo-chat",
                           chat_type="group", delivery_mode=mode, user_id="ace", notifier_profile="default",
                           delivery_metadata={"chat_type": "group"})
        for i, (k, p, a) in enumerate(((kind, SEND_BACK if payload is None else payload, actor), *then)):
            run_id = None
            if run_meta is not None and i == 0:
                with kb.write_txn(conn):
                    run_id = kb._synthesize_ended_run(conn, task_id, outcome=k, metadata=run_meta)
            kb._append_event(conn, task_id, kind=k, payload=p, run_id=run_id)
            if a:
                conn.execute("UPDATE task_events SET actor_session_id=? WHERE id=(SELECT max(id) FROM task_events "
                             "WHERE task_id=?)", (a, task_id))
                conn.commit()
        if ready_child:   # a child gated only on this card, which is now done: ready to arm
            kb.create_task(conn, boomerang_wake=False, title="gated child", assignee="daedalus",
                           session_id=home, parents=[task_id])
            conn.execute("UPDATE tasks SET status='done' WHERE id=?", (task_id,))
            conn.commit()
        return task_id
    finally:
        conn.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Fresh board + stub inbox lib + stubbed state.db session rows."""
    root = tmp_path / "fleet"
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "scripts" / "lib" / "agent_inbox.py").write_text(STUB_LIB)
    import cron.fork_ext.alerts_audience_gate as gate

    monkeypatch.setattr(gate, "_fleet_root", lambda home: root)
    monkeypatch.setattr(hr, "read_session_row", lambda sid: (
        {"id": sid, "origin_json": json.dumps(ORIGINS[sid])} if sid in ORIGINS else None))
    monkeypatch.setattr(kw, "_session_origin", lambda sid: ORIGINS.get(sid))
    state = {"n": 0, "root": root, "tmp": tmp_path}
    return state


def _calls(root):
    f = root / "inbox" / "calls.jsonl"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


def _wakes(adapter):
    return [(str(e.text), e.source.platform, str(e.source.chat_id), e.internal) for e in adapter.handled]


def _tick(env, monkeypatch, *, main, **card_kw):
    """One fresh board, one card, one notifier tick. ``main`` = the new block skipped (main's path)."""
    env["n"] += 1
    monkeypatch.setenv("HERMES_KANBAN_DB", str(env["tmp"] / f"k{env['n']}.db"))
    kb.init_db()
    inbox = env["root"] / "inbox" / "calls.jsonl"
    if inbox.exists():
        inbox.unlink()
    with monkeypatch.context() as m:
        if main:
            m.setattr(li, "foreign_card", lambda *a, **k: False)
        task_id = _card(**card_kw)
        adapter = RecordingAdapter()
        asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    return task_id, adapter, _calls(env["root"])


def test_send_back_on_foreign_card_is_one_inbox_item_no_post_and_mains_wake(env, monkeypatch):
    base_id, base, base_calls = _tick(env, monkeypatch, main=True)
    assert len(base.sent) == 1 and base_calls == []              # main: posts in the subscriber chat

    task_id, adapter, calls = _tick(env, monkeypatch, main=False)
    assert adapter.sent == []                                     # no adapter.send
    assert [c["op"] for c in calls] == ["record", "ack"]          # one inbox item, acked to the card
    rec, ack = calls
    assert rec["producer"] == "kanban-lifecycle" and rec["sev"] == "info"
    assert rec["message"].startswith(f"kanban lifecycle notice for {task_id} (owning session {SESSION_A})\n")
    assert f"Kanban {task_id} review requested changes/BLOCK: SEND-BACK, one round" in rec["message"]
    assert ack["owner"] == task_id and ack["note"] == f"owning session {SESSION_A}"
    # The wake is main's wake, byte for byte (card ids differ per board; normalise only that).
    assert len(base.handled) == 1
    assert [(t.replace(task_id, "T"), *rest) for t, *rest in _wakes(adapter)] == \
           [(t.replace(base_id, "T"), *rest) for t, *rest in _wakes(base)]


def test_self_caused_send_back_on_foreign_card_skips_the_wake_like_main(env, monkeypatch):
    """The subscriber chat's own session sent it back: main posts and skips the wake (t_a4890a77)."""
    _, base, _ = _tick(env, monkeypatch, main=True, actor=SUB_SESSION)
    assert len(base.sent) == 1 and base.handled == []
    _, adapter, calls = _tick(env, monkeypatch, main=False, actor=SUB_SESSION)
    assert adapter.sent == [] and adapter.handled == []
    assert [c["op"] for c in calls] == ["record", "ack"]


def test_send_back_on_own_card_posts_and_wakes_exactly_as_main(env, monkeypatch):
    base_id, base, _ = _tick(env, monkeypatch, main=True, home=SUB_SESSION)
    task_id, adapter, calls = _tick(env, monkeypatch, main=False, home=SUB_SESSION)
    assert calls == []
    assert [s["text"].replace(task_id, "T") for s in adapter.sent] == \
           [s["text"].replace(base_id, "T") for s in base.sent]
    assert len(adapter.sent) == 1 and len(adapter.handled) == 1
    assert [(t.replace(task_id, "T"), *r) for t, *r in _wakes(adapter)] == \
           [(t.replace(base_id, "T"), *r) for t, *r in _wakes(base)]


def test_card_with_no_owning_session_posts_as_main(env, monkeypatch):
    _, adapter, calls = _tick(env, monkeypatch, main=False, home=None)
    assert len(adapter.sent) == 1 and calls == []


def test_crashed_on_foreign_card_is_an_unacked_warn_item(env, monkeypatch):
    payload = {"error": "worker exited 1", "exit_code": 1}
    _, base, _ = _tick(env, monkeypatch, main=True, kind="crashed", payload=payload)
    task_id, adapter, calls = _tick(env, monkeypatch, main=False, kind="crashed", payload=payload)
    assert len(base.sent) == 1                                    # main posts the crash in the chat
    assert adapter.sent == []
    assert [c["op"] for c in calls] == ["record"]                 # unacked: the inbox age escalation pages
    assert calls[0]["sev"] == "warn"
    assert calls[0]["message"].startswith(f"kanban worker fault for {task_id} (owning session {SESSION_A})\n")
    assert f"-# fault=kanban.{task_id}.fault" in calls[0]["message"]
    assert len(adapter.handled) == len(base.handled)


def test_blocked_on_foreign_card_always_posts(env, monkeypatch):
    _, adapter, calls = _tick(env, monkeypatch, main=False, kind="blocked", payload={"reason": "need a decision"})
    assert len(adapter.sent) == 1 and calls == []


def test_kill_switch_posts_as_main(env, monkeypatch):
    monkeypatch.setattr(li, "resolve_enabled", lambda profile=None, multiplex=False: False)
    _, adapter, calls = _tick(env, monkeypatch, main=False)
    assert len(adapter.sent) == 1 and calls == []


def test_failed_record_posts_as_main(env, monkeypatch):
    import cron.fork_ext.alerts_audience_gate as gate

    monkeypatch.setattr(gate, "_fleet_root", lambda home: None)   # no inbox library
    _, adapter, _ = _tick(env, monkeypatch, main=False)
    assert len(adapter.sent) == 1


@pytest.mark.parametrize("kind,home,want", [
    ("changes_requested", ("telegram", "alerts-chat"), True),
    ("status", ("telegram", "alerts-chat"), True),
    ("crashed", ("telegram", "alerts-chat"), True),
    ("changes_requested", ("telegram", "apollo-chat"), False),    # the subscriber chat owns it
    ("changes_requested", None, False),                           # no resolvable home
    ("blocked", ("telegram", "alerts-chat"), False),
    ("block_loop_detected", ("telegram", "alerts-chat"), False),
])
def test_foreign_card(kind, home, want):
    res = hr.HomeResolution(hr.HomeTarget(*home) if home else None, "" if home else "no-session")
    sub = {"platform": "telegram", "chat_id": "apollo-chat", "session_id": ""}
    assert li.foreign_card(kind, res, sub) is want


def test_card_homed_in_a_thread_is_owned_by_that_thread():
    """Prism 421dc4da6934: the sub's thread is ``thread_id``, not its ``session_id``."""
    res = hr.HomeResolution(hr.HomeTarget("discord", "chan", "thr-1"), "")
    sub = {"platform": "discord", "chat_id": "chan", "thread_id": "thr-1", "session_id": "20261202_000000_aaaaaa"}
    assert li.foreign_card("changes_requested", res, sub) is False
    assert li.foreign_card("changes_requested", res, {**sub, "thread_id": "thr-2"}) is True


@pytest.mark.parametrize("foreign_first", [True, False])
def test_mixed_fault_batch_is_split_by_destination(env, monkeypatch, foreign_first):
    """Prism 84926dbbf8b4: same-lane crashes of a foreign and an own card in one tick. The own card's warning
    posts in the chat naming only itself; the foreign card is its own unacked warn item."""
    env["n"] += 1
    monkeypatch.setenv("HERMES_KANBAN_DB", str(env["tmp"] / f"k{env['n']}.db"))
    kb.init_db()
    payload = {"error": "worker exited 1", "exit_code": 1}
    homes = [SESSION_A, SUB_SESSION] if foreign_first else [SUB_SESSION, SESSION_A]
    ids = {h: _card(home=h, kind="crashed", payload=payload, mode="notify") for h in homes}
    adapter = RecordingAdapter()
    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    calls = _calls(env["root"])
    foreign, own = ids[SESSION_A], ids[SUB_SESSION]
    assert len(adapter.sent) == 1
    assert own in adapter.sent[0]["text"] and foreign not in adapter.sent[0]["text"]
    assert [c["op"] for c in calls] == ["record"] and calls[0]["sev"] == "warn"
    assert calls[0]["message"].startswith(f"kanban worker fault for {foreign} ")
    assert own not in calls[0]["message"]


def test_same_lane_faults_on_own_cards_still_fold(env, monkeypatch):
    """The lane fold is unchanged for cards the chat owns."""
    env["n"] += 1
    monkeypatch.setenv("HERMES_KANBAN_DB", str(env["tmp"] / f"k{env['n']}.db"))
    kb.init_db()
    payload = {"error": "worker exited 1", "exit_code": 1}
    a = _card(home=SUB_SESSION, kind="crashed", payload=payload, mode="notify")
    b = _card(home=SUB_SESSION, kind="crashed", payload=payload, mode="notify")
    adapter = RecordingAdapter()
    asyncio.run(_run_one_tick(monkeypatch, _runner(adapter)))
    assert len(adapter.sent) == 1 and a in adapter.sent[0]["text"] and b in adapter.sent[0]["text"]
    assert _calls(env["root"]) == []


def test_inbox_delivery_clears_the_send_failure_streak(env, monkeypatch):
    """Prism 42505d590dcf: an inbox-delivered notice resets the sub's failure counter like a sent post does,
    so a later transient chat failure does not drop the subscription at MAX_SEND_FAILURES."""
    env["n"] += 1
    monkeypatch.setenv("HERMES_KANBAN_DB", str(env["tmp"] / f"k{env['n']}.db"))
    kb.init_db()
    task_id = _card(mode="notify")
    runner = _runner(RecordingAdapter())
    key = (task_id, "telegram", "apollo-chat", "")
    runner._kanban_sub_fail_counts[key] = 11   # MAX_SEND_FAILURES (12) - 1
    asyncio.run(_run_one_tick(monkeypatch, runner))
    assert [c["op"] for c in _calls(env["root"])] == ["record", "ack"]
    assert key not in runner._kanban_sub_fail_counts


@pytest.mark.parametrize("cfg,want", [({}, True), ({"lifecycle_inbox": False}, False),
                                      ({"lifecycle_inbox": True}, True), (None, True)])
def test_parse_enabled(cfg, want):
    assert li.parse_enabled(cfg) is want


# t_68aa9e4a: an event the card's OWN home session made is an own echo wherever the subscription sits:
# no wake and no inbox item (the subscriber chat here is "apollo-chat", the home is SESSION_A in "alerts-chat").
# Measured on the live board 2026-12-04 (session 20261111_224326_f1a10ee6, 7 days): all 554 lifecycle events
# stamped with the home's id trace to that session's own tool call naming the card; its 2057 child sessions
# (review forks, boomerang readers, delegations) wrote under their OWN ids (1 event). So a child is "another
# session" here, and keeps today's routing.
CHILD_OF_A = "20261204_075415_73323b"   # a fork of SESSION_A: its own id, its parent's origin chat
WORKER = "20261204_093000_aaaaaa"       # a kanban worker's session


@pytest.mark.parametrize("kind,payload", [
    ("changes_requested", None),
    ("completed", {"summary": "closed by the operator", "result_len": 0}),
])
def test_home_session_own_event_on_foreign_sub_no_wake_no_inbox_no_post(env, monkeypatch, kind, payload):
    # Before this change: one inbox item (record+ack) and one wake for this exact tick.
    _, adapter, calls = _tick(env, monkeypatch, main=False, kind=kind, payload=payload, actor=SESSION_A)
    assert calls == []                                            # no inbox item
    assert adapter.sent == []                                     # and no post in the subscriber chat
    assert adapter.handled == []                                  # and no wake


@pytest.mark.parametrize("actor", [SUB_SESSION + "x", CHILD_OF_A, None], ids=["other-session", "child-of-home", "none"])
def test_same_send_back_by_another_session_still_inboxes_and_wakes(env, monkeypatch, actor):
    """Includes the child of the home (fork, wake reader, delegation): its own id, so not the home's own."""
    _, adapter, calls = _tick(env, monkeypatch, main=False, actor=actor)
    assert [c["op"] for c in calls] == ["record", "ack"]
    assert adapter.sent == [] and len(adapter.handled) == 1


@pytest.mark.parametrize("kind,payload", [
    ("completed", {"summary": "PR open, CI green", "result_len": 0}),
    ("review_requested", {"summary": "PR open, CI green"}),
])
def test_worker_handback_on_foreign_card_routes_as_main(env, monkeypatch, kind, payload):
    _, base, _ = _tick(env, monkeypatch, main=True, kind=kind, payload=payload, actor=WORKER)
    _, adapter, calls = _tick(env, monkeypatch, main=False, kind=kind, payload=payload, actor=WORKER)
    assert [c["op"] for c in calls] == ["record", "ack"]
    assert len(adapter.handled) == len(base.handled)
    if kind == "completed":
        assert len(adapter.handled) == 1


def test_home_session_own_event_on_wake_only_sub_keeps_todays_wake(env, monkeypatch):
    """A wake-only sub's wake IS its delivery (d9c37a52d911): unchanged."""
    _, base, _ = _tick(env, monkeypatch, main=True, actor=SESSION_A, mode="wake")
    _, adapter, _ = _tick(env, monkeypatch, main=False, actor=SESSION_A, mode="wake")
    assert len(adapter.handled) == len(base.handled) == 1


def test_home_session_own_event_with_inbox_switched_off_posts_as_before(env, monkeypatch):
    monkeypatch.setattr(li, "resolve_enabled", lambda profile=None, multiplex=False: False)
    _, adapter, calls = _tick(env, monkeypatch, main=False, actor=SESSION_A)
    assert len(adapter.sent) == 1 and calls == []
    assert adapter.handled == []                                  # the wake rule does not hang on the switch


def test_is_home_actor():
    from gateway import kanban_notify_suppress as ns

    sb = {"kind": "changes_requested"}
    assert ns.is_home_actor({**sb, "actor_session_id": SESSION_A}, SESSION_A) is True
    assert ns.is_home_actor({**sb, "actor_session_id": CHILD_OF_A}, SESSION_A) is False
    assert ns.is_home_actor({**sb, "actor_session_id": None}, SESSION_A) is False
    assert ns.is_home_actor({**sb, "actor_session_id": ""}, "") is False
    assert ns.is_home_actor({**sb, "actor_session_id": SESSION_A}, None) is False


# t_68aa9e4a send-back (Apollo 11:11, Prism f76e1326414b): a ``hermes kanban dispatch`` run from the home's
# terminal stamps the rows it writes with the home's session id (hermes_cli/kanban_db.py _event_actor reads
# HERMES_SESSION_ID outside the gateway). A fault is never the home's own decision: same delivery as when any
# other session is stamped, whoever the stamp names.
@pytest.mark.parametrize("kind,payload", [
    ("crashed", {"error": "worker exited 1", "exit_code": 1}),
    ("timed_out", {"error": "max_runtime 1800s"}),
    ("gave_up", {"error": "spawn failed 3x"}),
    ("blocked", {"reason": "worker progress stalled for 900s"}),          # the dispatcher's stall escalation
    ("review_requested", {"summary": "timed-out handback: PR o/r#1 @abc (dispatcher: the worker hit max_runtime)"}),
    # Prism afa84f9bd529: the same handback auto-routed by complete_task (review_policy none, PR open): the
    # event keeps only the route's first line. Not a decision kind, so delivered whatever the text says.
    ("review_requested", {"summary": "auto-routed: PR o/r#1 still open"}),
])
def test_fault_stamped_with_the_home_session_keeps_its_delivery(env, monkeypatch, kind, payload):
    _, other, other_calls = _tick(env, monkeypatch, main=False, kind=kind, payload=payload, actor=WORKER)
    _, adapter, calls = _tick(env, monkeypatch, main=False, kind=kind, payload=payload, actor=SESSION_A)
    assert [(c["op"], c.get("sev")) for c in calls] == [(c["op"], c.get("sev")) for c in other_calls]
    assert len(adapter.sent) == len(other.sent)
    assert len(adapter.handled) == len(other.handled)
    if kind in ("crashed", "timed_out"):
        assert [c["op"] for c in calls] == ["record"] and calls[0]["sev"] == "warn"   # the inbox item, unacked
        assert len(adapter.handled) == 1                                              # and the wake


def test_home_decision_kinds_are_named_and_exclude_faults():
    from gateway import kanban_notify_suppress as ns

    assert ns.HOME_DECISION_KINDS == {"changes_requested", "completed", "archived",
                                      "assigned", "scheduled", "commented"}
    for fault in ("crashed", "timed_out", "gave_up", "stalled", "block_loop_detected", "blocked", "unblocked",
                  "review_requested"):
        assert ns.is_home_actor({"actor_session_id": SESSION_A, "kind": fault}, SESSION_A) is False


# Prism 98904128b3f3: the home's own send-back and a worker's handback claimed by one tick. The worker's wake
# goes out; it must not quote the suppressed send-back's reason.
def test_suppressed_send_back_is_not_quoted_in_a_later_wake(env, monkeypatch):
    handback = ("completed", {"summary": "PR open, CI green", "result_len": 0}, WORKER)
    _, adapter, calls = _tick(env, monkeypatch, main=False, actor=SESSION_A, then=(handback,))
    assert len(adapter.handled) == 1
    text = str(adapter.handled[0].text)
    assert "PR open, CI green" in text
    assert "SEND-BACK, one round" not in text
    assert [c["op"] for c in calls] == ["record", "ack"]          # the handback's inbox item only


def test_surviving_send_back_reason_is_still_quoted(env, monkeypatch):
    """Control for the test above: another session's send-back keeps its reason in the wake."""
    _, adapter, _ = _tick(env, monkeypatch, main=False, actor=CHILD_OF_A)
    assert len(adapter.handled) == 1 and "SEND-BACK, one round" in str(adapter.handled[0].text)


# Apollo 11:51 / Prism afa84f9bd529: the source check reads the board's recorded writer (the event's run_id ->
# task_runs.metadata ``actor: dispatcher`` / ``timed_out_handback``), never the summary text. A decision kind
# the dispatcher wrote with the home's stamp (its timed-out handback completed in place under review_policy
# none) is delivered; the operator's own decision on a run with no dispatcher marker is still suppressed.
DISPATCHER_RUN = {"actor": "dispatcher", "timed_out_handback": True, "pr_url": "o/r#1", "head_sha": "abc"}


@pytest.mark.parametrize("run_meta", [DISPATCHER_RUN, {"timed_out_handback": True}, {"actor": "dispatcher"}],
                         ids=["both", "timed_out_handback", "actor"])
def test_dispatcher_written_decision_stamped_with_home_is_delivered(env, monkeypatch, run_meta):
    payload = {"summary": "PR o/r#1 merged", "result_len": 0}       # no dispatcher text at all
    _, other, other_calls = _tick(env, monkeypatch, main=False, kind="completed", payload=payload,
                                  actor=WORKER, run_meta=run_meta)
    _, adapter, calls = _tick(env, monkeypatch, main=False, kind="completed", payload=payload,
                              actor=SESSION_A, run_meta=run_meta)
    assert [c["op"] for c in calls] == [c["op"] for c in other_calls] == ["record", "ack"]
    assert len(adapter.handled) == len(other.handled) == 1


def test_operator_send_back_on_a_plain_run_is_still_suppressed(env, monkeypatch):
    _, adapter, calls = _tick(env, monkeypatch, main=False, actor=SESSION_A,
                              run_meta={"reviewer": "human:apollo"})
    assert calls == [] and adapter.sent == [] and adapter.handled == []


def test_dispatcher_run_ids_reads_the_run_marker(env, monkeypatch):
    from gateway import kanban_notify_suppress as ns

    _tick(env, monkeypatch, main=False, kind="completed", payload={"summary": "x"}, actor=SESSION_A,
          run_meta=DISPATCHER_RUN)
    conn = kbc.connect()
    try:
        evs = [e for e in kb.list_events(conn, kb.list_tasks(conn)[0].id) if e.kind == "completed"]
        assert ns.dispatcher_run_ids(conn, evs) == {evs[0].run_id}
        assert ns.is_home_actor(evs[0], SESSION_A) is True                       # kind + actor alone
        assert ns.is_home_actor(evs[0], SESSION_A, ns.dispatcher_run_ids(conn, evs)) is False
    finally:
        conn.close()


# Prism 318321aaa910 (round 3): a send-back the board records as machine-written (``operator_kind: machine``,
# a merge-pass soft gate run from the home's terminal) carries the home's stamp but is a route: delivered.
def test_machine_send_back_stamped_with_home_is_delivered(env, monkeypatch):
    payload = {**SEND_BACK, "operator": "merge-pass: prism soft gate", "operator_kind": "machine"}
    _, adapter, calls = _tick(env, monkeypatch, main=False, payload=payload, actor=SESSION_A)
    assert [c["op"] for c in calls] == ["record", "ack"]
    assert adapter.sent == [] and len(adapter.handled) == 1


def test_human_operator_send_back_stamped_with_home_is_still_suppressed(env, monkeypatch):
    payload = {**SEND_BACK, "operator": "apollo: one round", "operator_kind": "human"}
    _, adapter, calls = _tick(env, monkeypatch, main=False, payload=payload, actor=SESSION_A)
    assert calls == [] and adapter.sent == [] and adapter.handled == []


# Prism 2b14404c2794 (round 3): the home's own close that leaves a gated child ready keeps the wake (the child
# id and "arm or dispatch" are new to the home); the close's inbox item stays out.
def test_home_close_that_readies_a_child_still_wakes_without_inbox(env, monkeypatch):
    done = {"summary": "closed by the operator", "result_len": 0}
    _, adapter, calls = _tick(env, monkeypatch, main=False, kind="completed", payload=done, actor=SESSION_A,
                              ready_child=True)
    assert calls == [] and adapter.sent == []
    assert len(adapter.handled) == 1
    conn = kbc.connect()
    try:
        child = [t for t in kb.list_tasks(conn) if t.title == "gated child"][0]
    finally:
        conn.close()
    assert child.id in str(adapter.handled[0].text)


# t_faf81629: a second notice on a card whose item is already acked to it must ack again. The ack stamps the
# inbox's send counter (acked_sends); acked only at the first notice, the item kept sends > acked_sends, and the
# inbox tick re-opened it as a new item when the card closed (6 of 48 items in 48 h, up to 22 h after the event).
ACKED_STUB_LIB = STUB_LIB.replace(
    'return {"id": "item1", "state": "open", "owner": None}',
    'n = sum(1 for _ in self.f.open()) if self.f.exists() else 0\n'
    '        return {"id": "item1", "state": "acked" if n > 1 else "open", "owner": "t_card" if n > 1 else None}')


@pytest.mark.parametrize("kind,acks", [("changes_requested", 2), ("crashed", 0)])
def test_every_notice_acks_even_when_already_acked_to_the_card(env, monkeypatch, kind, acks):
    (env["root"] / "scripts" / "lib" / "agent_inbox.py").write_text(ACKED_STUB_LIB)
    monkeypatch.setattr(li, "resolve_enabled", lambda *a, **k: True)
    for ev in (1, 2):
        assert li.record("t_card", SESSION_A, kind, ev, f"notice {ev}") == "item1"
    ops = [c["op"] for c in _calls(env["root"])]
    assert ops.count("record") == 2 and ops.count("ack") == acks
