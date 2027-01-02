"""Every card event leaves one release-log row that says what became of it (t_e50060b2).

7 days to 2026-12-31: 6,290 of 41,870 card events had no record. The paths without one: a card inside a combined message,
a wake replaced in a busy chat's queue, a wake dropped as out of date before it was sent.
Wakes are built by their real producers on a real board; each test reads the log the gateway wrote.
"""
from __future__ import annotations

import asyncio
import copy
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway import kanban_owner_wake as ow
from gateway import kanban_owner_wake_rows as ow_rows
from gateway import kanban_wake_freshness as fresh
from gateway import run_busy
from gateway.kanban_watchers_notifier import _WAKE_KINDS
from hermes_cli import kanban_db as kb
from hermes_constants import get_hermes_home
from hermes_state import SessionDB

from tests.gateway import test_kanban_owner_wake as owner_wake
from tests.gateway.test_kanban_owner_wake import _blocked, _card, _cfg, _event, _tick
from tests.gateway.test_kanban_wake_stale_drop import _archive, _archive_after_claim, _cfgless_owner_wake_off, _sub_card
from tests.gateway.test_kanban_wake_window import _window

env = owner_wake.env


@pytest.fixture(autouse=True)
def _fresh_memo():
    fresh._RELEASED.clear()
    fresh._LOGGED.clear()
    fresh.PARKED.clear()
    fresh._parked_path = None


def _rows(tid=None):
    out = [json.loads(line) for p in sorted((get_hermes_home() / "logs" / "kanban-wake-releases").glob("*.jsonl"))
           for line in p.read_text().splitlines()]
    return [r for r in out if tid in (None, r["card"])]


def _events(tid, *kinds):
    with kb.connect_closing() as conn:
        return [e.id for e in kb.list_events(conn, tid) if e.kind in kinds]


def _wake(env, tid, kind="blocked"):
    """The owner-wake's own turn for a new event of *tid*: ``(the queued event, the board event's id)``."""
    _blocked(tid)
    _event(tid, kind, {"kind": "needs_input", "reason": "A or B?"})
    eid = _events(tid, kind)[-1]
    card = {"board": "default", "task_id": tid, "title": "t",
            "items": [{"event_id": eid, "kind": kind, "trigger": "needs_input", "event_ts": 1}]}
    assert asyncio.run(ow.deliver_turn(env["runner"], env["owner"], ow.render_prompt([card]), [card])) is True
    return env["adapter"].handled[-1], eid


# --- a card inside a combined message ------------------------------------------------------------


def test_each_card_of_a_digest_gets_its_row_when_the_digest_is_delivered(env):
    a, b = _card(env), _card(env)
    (wake_a, ev_a), (wake_a2, ev_a2), (wake_b, ev_b) = _wake(env, a), _wake(env, a), _wake(env, b)
    (digest,) = run_busy.digest_released_wakes([wake_a, wake_a2, wake_b])
    assert digest.text.startswith("[wake digest] 2 more cards")
    assert _rows() == [], "nothing is delivered yet"
    before = digest.text
    assert fresh.filter_event(digest) is False and digest.text == before
    rows = _rows()
    assert sorted((r["card"], r["event"]) for r in rows) == sorted([(a, ev_a), (a, ev_a2), (b, ev_b)])
    assert {(r["action"], r["stage"], r["message_cards"]) for r in rows} == {("delivered", "digest", 2)}
    assert len({r["message"] for r in rows}) == 1 and rows[0]["message"]
    assert fresh.filter_event(digest) is False and len(_rows()) == 3, "a second check writes nothing more"


def test_a_digest_folded_into_another_keeps_its_cards(env):
    a, b, c, d = (_card(env) for _ in range(4))
    first, second = (run_busy.digest_released_wakes([_wake(env, x)[0], _wake(env, y)[0]])[0] for x, y in ((a, b), (c, d)))
    (one,) = run_busy.digest_released_wakes([first, second])
    fresh.filter_event(one)
    assert sorted(r["card"] for r in _rows()) == sorted([a, b, c, d])
    assert {(r["message"], r["message_cards"]) for r in _rows()} == {(first.metadata[fresh.DIGEST_ID_KEY], 4)}


def test_a_digest_is_no_release_of_a_childs_read(env):
    """No behaviour change: the redundant-wake check goes by the wakes it went by before."""
    tid = _card(env)
    event, _eid = _wake(env, tid)
    event.metadata[fresh.META_KEY][0]["delegation_id"] = "del-1"
    (digest,) = run_busy.digest_released_wakes([event, _wake(env, _card(env))[0]])
    fresh.filter_event(digest)
    assert fresh._RELEASED == {}


def test_a_wake_that_waited_in_the_window_is_recorded_when_its_message_is(env):
    from gateway import kanban_wake_defer, kanban_wake_window

    env["adapter"].gateway_runner = env["runner"]
    a, b = _card(env), _card(env)
    _window(min_wait=120, max_wait=600)
    env["monkeypatch"].setattr(kanban_wake_window, "_is_blocked", lambda event: False)

    async def go():
        for tid in (a, b):
            _blocked(tid)
            _event(tid, "gave_up", {"error": "x"})
        await ow.tick(env["runner"], state=_from_start())
        assert env["adapter"].handled == [], "both wait"
        _window(min_wait=0.001, max_wait=0.001)
        await asyncio.gather(*await kanban_wake_window.release_due(env["runner"]))
        watch = kanban_wake_defer._state(env["runner"]).window_watch
        if watch:
            watch.cancel()

    asyncio.run(go())
    (digest,) = env["adapter"].handled
    assert digest.text.startswith("[wake digest] 2 more cards") and _rows() == [], "sent on, not delivered yet"
    fresh.filter_event(digest)
    assert sorted((r["card"], r["event"], r["stage"], r["message_cards"]) for r in _rows()) == sorted(
        (tid, _events(tid, "gave_up")[0], "digest", 2) for tid in (a, b))


def test_an_owner_turn_over_several_cards_names_the_message(env):
    a, b = _card(env), _card(env)
    for tid in (a, b):
        _blocked(tid)
        _event(tid, "gave_up", {"error": "x"})
        _event(tid, "crashed", {"error": "x"})
    asyncio.run(ow.tick(env["runner"], state=_from_start()))
    (turn,) = env["adapter"].handled
    fresh.filter_event(turn)
    rows = _rows()
    assert sorted((r["card"], r["event"]) for r in rows) == sorted(
        (tid, e) for tid in (a, b) for e in _events(tid, "gave_up", "crashed")), "one row per card and event"
    assert {(r["action"], r["message_cards"]) for r in rows} == {("delivered", 2)}
    assert len({r["message"] for r in rows}) == 1


def test_a_wake_delivered_alone_names_no_message(env):
    event, eid = _wake(env, tid := _card(env))
    fresh.filter_event(event)
    (row,) = _rows(tid)
    assert (row["action"], row["stage"], row["event"]) == ("delivered", "dequeue", eid) and "message" not in row


# --- replaced in the queue ------------------------------------------------------------------------


def _queue(env, *events):
    runner, adapter = env["runner"], env["adapter"]
    runner._running_agents = {}
    runner._delivery_adapter_for = lambda source: adapter
    adapter._pending_messages = {}
    key = env["owner"].session_key

    async def go():
        for event in events:
            runner._queue_or_replace_pending_event(key, event)

    asyncio.run(go())
    return adapter._pending_messages[key]


def test_a_replaced_wake_names_the_wake_that_took_its_slot(env):
    tid = _card(env)
    (old, ev_old), (new, ev_new) = _wake(env, tid), _wake(env, tid)
    assert _queue(env, old, new) is new
    (row,) = _rows()
    assert (row["card"], row["event"], row["action"], row["class"], row["stage"]) == (
        tid, ev_old, "replaced", "replaced", "queue")
    assert row["replaced_by"] == new.metadata[fresh.META_KEY][0]["wake_id"]
    fresh.filter_event(new)
    assert [(r["event"], r["action"]) for r in _rows()] == [(ev_old, "replaced"), (ev_new, "delivered")]


def test_a_deadman_page_folded_into_the_waiting_wake_gets_a_row(env):
    tid = _card(env)
    (waiting, _ev), (page, ev_page) = _wake(env, tid), _wake(env, tid)
    page.metadata.update(wake_sub="deadman", wake_deadman_only=True)
    assert _queue(env, waiting, page) is waiting
    (row,) = _rows()
    assert (row["event"], row["action"], row["class"]) == (ev_page, "replaced", "repeats-queued")
    assert row["replaced_by"] == waiting.metadata[fresh.META_KEY][0]["wake_id"]


# --- out of date before it was sent ---------------------------------------------------------------


def _from_start():
    state = ow.WakeState(Path(get_hermes_home()) / "gateway" / "t.json")
    state.cursors = {"default": 0}
    return state


def test_owner_wake_dropped_before_sending_gets_a_row(env):
    tid = _card(env)
    _event(tid, "gave_up", {"error": "x"})
    _archive(tid)
    assert asyncio.run(ow.tick(env["runner"], state=_from_start())) == 0
    (row,) = [r for r in _rows(tid) if r["event"] in _events(tid, "gave_up")]
    assert (row["action"], row["class"], row["stage"], row["status_at_release"]) == (
        "dropped", "stale-terminal", "owner-wake", "archived")
    assert row["kinds"] == ["gave_up"] and row["enqueued_at"]


def test_owner_wake_held_too_long_gets_a_row(env):
    tid = _card(env)
    _blocked(tid)
    _event(tid, "gave_up", {"error": "x"})
    state = _from_start()
    state.last_wake[f"default|{tid}"] = 1_000_000.0
    asyncio.run(ow.tick(env["runner"], now=1_000_001.0, state=state))
    state.last_wake[f"default|{tid}"] = now = 1_000_002.0 + ow.PENDING_MAX_AGE_SECONDS
    asyncio.run(ow.tick(env["runner"], now=now, state=state))
    assert state.pending == {} and env["adapter"].handled == []
    (row,) = _rows(tid)
    assert (row["event"], row["action"], row["class"]) == (_events(tid, "gave_up")[0], "dropped", "expired")


@pytest.mark.parametrize("mode", ["notify+wake", "wake"])
def test_notifier_wake_dropped_before_sending_gets_a_row(env, mode):
    _cfgless_owner_wake_off(env)
    tid = _sub_card(env, mode)
    _event(tid, "gave_up", {"error": "x"})
    _archive_after_claim(env, tid)
    assert _tick(env) == []
    (row,) = _rows(tid)
    assert (row["event"], row["action"], row["class"], row["stage"]) == (
        _events(tid, "gave_up")[0], "dropped", "stale-terminal", "notifier")


def test_a_held_event_the_notifier_delivered_gets_no_second_row(env):
    tid = _sub_card(env, "notify+wake")
    state = ow.runner_state(env["runner"])
    state.last_wake[f"default|{tid}"] = time.time()     # the owner's own turn has to wait
    _blocked(tid)
    _event(tid, "gave_up", {"error": "x"})
    (wake,) = _tick(env)
    assert state.pending[f"default|{tid}"]["items"], "held beside the delivered wake"
    fresh.filter_event(wake)
    _archive(tid)
    state.last_wake.clear()
    _tick(env)
    assert state.pending == {}
    (gave_up,) = _events(tid, "gave_up")
    assert [r["action"] for r in _rows(tid) if r["event"] == gave_up] == ["delivered"]


def _set_status(tid, status):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))


@pytest.mark.parametrize("way", ["alone", "digest"])
def test_an_event_the_notifier_drops_and_the_owner_side_delivers_has_one_row(env, way):
    """t_a4cb9b28: the card is ready again when the notifier sends; the same pass sends the owner's turn."""
    tid = _sub_card(env, "notify+wake")
    _event(tid, "gave_up", {"error": "x"})
    _set_status(tid, "ready")
    (turn,) = _tick(env)
    if way == "digest":
        (turn,) = run_busy.digest_released_wakes([turn, _wake(env, _card(env))[0]])
    else:
        _set_status(tid, "blocked")
    assert fresh.filter_event(turn) is False
    assert [(r["event"], r["action"]) for r in _rows(tid)] == [(_events(tid, "gave_up")[0], "delivered")]


@pytest.mark.parametrize("sent", [True, False])
def test_an_event_the_notifier_drops_while_the_owner_side_holds_it_has_that_outcome(env, sent):
    tid = _sub_card(env, "notify+wake")
    state = ow.runner_state(env["runner"])
    state.last_wake[f"default|{tid}"] = time.time()
    _event(tid, "gave_up", {"error": "x"})
    _set_status(tid, "ready")
    assert _tick(env) == [] and state.pending
    state.last_wake.clear()
    if not sent:
        _archive(tid)
    handled = _tick(env)
    assert len(handled) == sent and state.pending == {}
    if sent:
        _set_status(tid, "blocked")
    assert [fresh.filter_event(e) for e in handled] == [False] * sent
    (gave_up,) = _events(tid, "gave_up")
    assert [r["action"] for r in _rows(tid) if r["event"] == gave_up] == ["delivered" if sent else "dropped"]


def _restart(env):
    """Nothing in memory is left; the files are."""
    for memo in (fresh._RELEASED, fresh._LOGGED, fresh._HANDED, fresh.PARKED):
        memo.clear()
    fresh._parked_path = None
    env["runner"]._kanban_owner_wake_state = None


def test_a_notifier_drop_gets_its_row_from_the_next_gateway(env):
    """The gateway stops while the owner side holds the event, which then sends no wake and has no row for it."""
    tid = _sub_card(env, "notify+wake")
    ow.runner_state(env["runner"]).last_wake[f"default|{tid}"] = time.time()
    _event(tid, "gave_up", {"error": "x"})
    _set_status(tid, "ready")
    assert _tick(env) == [] and _rows(tid) == []
    _restart(env)
    env["monkeypatch"].setattr(ow, "wake_off", lambda _body: True)
    ow.runner_state(env["runner"]).last_wake.clear()
    for _ in range(2):
        assert _tick(env) == []
        assert [(r["event"], r["action"], r["stage"]) for r in _rows(tid)] == [
            (_events(tid, "gave_up")[0], "dropped", "notifier")]
        _restart(env)   # and a row that was written is not written again


def test_an_event_the_owner_side_delivered_gets_no_drop_row_from_the_next_gateway(env):
    """The gateway stops after the owner's turn was handed on and before the rows are settled."""
    tid = _sub_card(env, "notify+wake")
    _event(tid, "gave_up", {"error": "x"})
    _set_status(tid, "ready")
    with env["monkeypatch"].context() as mp:
        mp.setattr(ow_rows, "settle_parked", lambda _runner, _now: None)
        (turn,) = _tick(env)
    _set_status(tid, "blocked")
    assert fresh.filter_event(turn) is False
    _restart(env)
    _tick(env)
    assert [r["action"] for r in _rows(tid)] == ["delivered"]


def test_a_notifier_drop_waits_until_the_owner_side_has_read_the_event(env):
    """Its pass failed, or the board was away. Not for ever: the row is written after an hour."""
    ow.runner_state(env["runner"]).cursors["default"] = 6
    event = SimpleNamespace(id=7, kind="gave_up", created_at=1)
    env["monkeypatch"].setattr(fresh, "read_status", lambda _b, _t: "ready")
    asyncio.run(fresh.live_kinds(None, "t_1", [event], {7: "gave_up"}))
    now = time.time()
    ow_rows.settle_parked(env["runner"], now)
    assert _rows() == []
    ow_rows.settle_parked(env["runner"], now + ow.PENDING_MAX_AGE_SECONDS + 5)
    assert [(r["event"], r["action"], r["stage"]) for r in _rows()] == [(7, "dropped", "notifier")]


@pytest.mark.parametrize("status", ["blocked", "review", "ready", "running", "triage", "done", "archived", "gone", None])
def test_the_kinds_kept_at_send_time_are_the_ones_that_are_no_stale_notice(env, status):
    """``None``: the status could not be read, and every kind is kept."""
    def read(_board, _tid):
        if status is None:
            raise OSError("no board")
        return status

    env["monkeypatch"].setattr(fresh, "read_status", read)
    events = [SimpleNamespace(id=i, kind=k, created_at=1) for i, k in enumerate(_WAKE_KINDS, 1)]
    waking = {e.id: e.kind for e in events[:-1]}      # the last one wakes nobody
    kept = asyncio.run(fresh.live_kinds("default", "t_1", events, waking))
    assert kept == {k for k in waking.values() if status is None or not fresh.is_stale_notice(status, k)}
    ow_rows.settle_parked(env["runner"], time.time())
    assert {r["event"] for r in _rows()} == {i for i, k in waking.items() if k not in kept}


@pytest.mark.parametrize("active, written", [("default", 0), ("aegis", 1)])
def test_only_the_gateway_of_the_cards_home_writes_the_drop(env, active, written):
    """Every gateway of the board scans the event; only aegis has the receipts of its own cards' wakes."""
    env["runner"]._active_profile_name = lambda: active
    tid = _card(env, session="20261231_120000_aegis")
    path = get_hermes_home() / "profiles" / "aegis" / "state.db"
    path.parent.mkdir(parents=True)
    SessionDB(db_path=path).create_session("20261231_120000_aegis", "discord")
    _event(tid, "gave_up", {"error": "x"})
    _archive(tid)
    asyncio.run(ow.tick(env["runner"], state=_from_start()))
    assert [(r["event"], r["class"]) for r in _rows(tid)] == [(_events(tid, "gave_up")[0], "stale-terminal")] * written


# --- a row that could not be written ----------------------------------------------------------------


def test_a_retry_writes_the_missing_row_and_no_second_copy(env):
    tid = _card(env)
    event, _eid = _wake(env, tid)
    event.metadata[fresh.META_KEY][0]["events"] = [41, 42]
    real = fresh._log_release
    env["monkeypatch"].setattr(fresh, "_log_release", lambda row: row["event"] != 42 and real(row))
    fresh.filter_event(event)
    assert [r["event"] for r in _rows()] == [41]
    env["monkeypatch"].setattr(fresh, "_log_release", real)
    for _ in range(2):
        fresh.filter_event(event)
        assert [r["event"] for r in _rows()] == [41, 42]


def test_a_replaced_wake_that_is_released_after_all_gets_that_row_too(env):
    """As on main: only a drop is final."""
    tid = _card(env)
    (old, _ev), (new, _new) = _wake(env, tid), _wake(env, tid)
    _queue(env, old, new)
    fresh.filter_event(old)
    assert [(r["action"], r.get("revises")) for r in _rows()] == [("replaced", None), ("delivered", "replaced")]


# --- the owner side reads the event and sends nothing -----------------------------------------------

_GREEN_HANDBACK = {"reviewer": "human:apollo", "source": "lifecycle_entry_repair"}


@pytest.mark.parametrize("kind,payload,body,why", [
    ("review_requested", _GREEN_HANDBACK, None, "pr-not-red"),      # t_7e64065a, event 5520080
    ("review_requested", {"reviewer": "_review-hold"}, None, "review-hold"),
    ("changes_requested", {"reason": "fix the lint"}, None, "sent-back"),
    ("completed", {"summary": "s"}, None, "frees-no-card"),
    ("blocked", {"kind": "dependency", "reason": "t_1"}, None, "asks-nobody"),
    ("gave_up", {"error": "x"}, "wake: off", "wake-off"),
])
def test_an_event_of_a_card_without_a_subscription_that_wakes_nobody_gets_a_row(env, kind, payload, body, why):
    """The notifier never reads such a card, so the owner side's no is the last word on the event."""
    _cfg(review_hold_assignee="_review-hold")
    tid = _card(env, body=body)
    _event(tid, kind, payload)
    for _ in range(2):
        assert _tick(env) == []
    (row,) = _rows(tid)
    assert (row["event"], row["action"], row["class"], row["stage"], row["kinds"]) == (
        _events(tid, kind)[0], "dropped", why, "owner-wake", [kind])


def test_the_notifier_has_the_row_of_a_subscribed_cards_event(env):
    tid = _sub_card(env, "notify+wake")
    _event(tid, "review_requested", _GREEN_HANDBACK)
    asyncio.run(ow.tick(env["runner"], state=_from_start()))     # the owner side reads it first
    assert _rows(tid) == []


def test_events_that_owe_no_chat_a_wake_get_no_row(env):
    """22,000 comments a day on cards that are not parked; the agent inbox has an operator card's event."""
    tid, operators = _card(env), _card(env, session="operator:apollo")
    _event(tid, "commented", {"author": "x", "status": "running"})
    _event(operators, "changes_requested", {"reason": "fix the lint"})
    assert _tick(env) == []
    assert _rows() == []


def test_only_the_gateway_of_the_cards_home_writes_the_row(env):
    tid = _card(env)
    _event(tid, "review_requested", _GREEN_HANDBACK)
    env["runner"]._active_profile_name = lambda: "aegis"
    asyncio.run(ow.tick(env["runner"], state=_from_start()))
    assert _rows(tid) == []


@pytest.mark.parametrize("why", ["wake-off", "no-live-home"])
def test_a_held_event_dropped_at_delivery_gets_a_row(env, why):
    tid = _card(env, session="owner" if why == "wake-off" else "20261003_cron_000000")
    _blocked(tid)
    _event(tid, "gave_up", {"error": "x"})
    state = _from_start()
    state.last_wake[f"default|{tid}"] = now = time.time()
    asyncio.run(ow.tick(env["runner"], now=now, state=state))
    assert state.pending and _rows(tid) == []
    if why == "wake-off":
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET body = 'wake: off' WHERE id = ?", (tid,))
    state.last_wake.clear()
    asyncio.run(ow.tick(env["runner"], now=now, state=state))
    assert state.pending == {} and env["adapter"].handled == []
    assert [(r["event"], r["action"], r["class"]) for r in _rows(tid)] == [(_events(tid, "gave_up")[0], "dropped", why)]


def test_the_boards_home_tells_the_asking_gateway_what_it_declined(env):
    """The row is the asking gateway's: the home may run no gateway, and nobody reads a release log there."""
    from gateway import kanban_owner_wake_away as away

    tid = _card(env)
    _event(tid, "review_requested", _GREEN_HANDBACK)
    state = {name: {} for name in away._SCAN_STATE}
    got = json.loads(json.dumps(ow.home_scan({**state, "record": away.RECORD}, time.time())))
    assert _rows(tid) == []
    (event,) = _events(tid, "review_requested")
    assert [(d[1], d[3], d[-1]) for d in got["declined"]] == [(tid, event, "pr-not-red")]
