"""t_a5b60f4b: every kanban/boomerang wake released to a session is logged with a class, and a
boomerang wake queued behind a busy turn is re-checked when it is released.

Replay of t_2474d68d (board default, 2026-12-03 PST): the review reader surfaced at 02:54:03 while
the operator's session was mid-turn on the card; the wake waited in the busy queue; the operator
approved (02:58:38) and completed the card (03:02:57) inside that turn; at about 03:03 the wake was
released as a NEW turn asking for a ruling on a done card. The release-time check
(``kanban_wake_freshness.filter_event``) did nothing for it, because the boomerang turn's text is the
child's finding while the card entry carried the owner-wake prompt, and the check only acts when the
two are equal.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from gateway import kanban_boomerang_wake as bw
from gateway import kanban_wake_freshness as fresh
from hermes_cli import kanban_db as kb

from tests.gateway.test_kanban_owner_wake import CHAT, _card, env  # noqa: F401

@pytest.fixture(autouse=True)
def _fresh_memo():
    fresh._RELEASED.clear()
    fresh._LOGGED.clear()
    yield
    fresh._RELEASED.clear()
    fresh._LOGGED.clear()


FINDING = ("[boomerang-wake] child surfaced t_x (own_repo_review_human, fork, 590s): PR CI ran 29 of 93 "
           "suite tests; operator ruling needed before any approve")


def _review(tid):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review', assignee = 'human:apollo' WHERE id = ?", (tid,))
        kb._append_event(conn, tid, "review_requested", {"reviewer": "human:apollo"})


def _session_acts(tid, session_id, kind="commented", at=None):
    """A board write by the operator's session: the row carries its actor_session_id."""
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, kind, {"author": "default"})
        if at is not None:
            conn.execute("UPDATE task_events SET created_at = ? WHERE id = (SELECT MAX(id) FROM task_events)", (at,))
        conn.execute("UPDATE task_events SET actor_profile = 'default', actor_session_id = ? "
                     "WHERE id = (SELECT MAX(id) FROM task_events)", (session_id,))


STAMP = ("apollo manual: APPROVE @ fe42b8e\nreview_coverage: {\"verdict\": \"APPROVE\", \"head_sha\": \"%s\", "
         "\"pr\": \"o/r#1\", \"reviewer\": \"apollo\", \"by\": \"apollo/operator\"}" % ("f" * 40))


def _session_approves(tid, session_id, at):
    """operator_approve's stamp: a comment carrying an APPROVE review_coverage record, plus its
    `commented` event from the operator's session, both at ``at``."""
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'default', ?, ?)",
                     (tid, STAMP, at))
    _session_acts(tid, session_id, at=at)


def _enq(ev):
    return int(ev.metadata[fresh.META_KEY][0]["enqueued_at"])


def _done(tid):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
        kb._append_event(conn, tid, "completed", {"summary": "merged"})


def _surface(env, tid, delegation="del-20261203-024409-0097"):
    """The real send path of a surfaced read: resurface -> deliver_turn -> adapter.handle_message."""
    entry = {"task_id": tid, "board": None, "home_sid": env["owner"].session_id, "kind": "review_requested",
             "title": "pq kex", "event_ts": 1, "delegation_id": delegation,
             "route": {"platform": "discord", "chat_id": CHAT}}
    assert asyncio.run(bw.resurface(env["runner"], entry, FINDING)) is True
    return env["adapter"].handled[-1]


def _rows(env):
    root = fresh.release_log_dir()
    return [json.loads(line) for p in sorted(root.glob("*.jsonl")) for line in p.read_text().splitlines()]


def test_replay_t_2474d68d_wake_released_after_card_done_is_dropped(env):
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)                       # 02:54:03 queued behind the operator's turn
    sid = env["owner"].session_id
    _session_acts(tid, sid)                       # 02:58:38 approve comment
    _done(tid)                                    # 03:02:57 completed
    assert fresh.filter_event(ev, stage="dequeue") is True, "a wake about a done card is not a turn"
    rows = _rows(env)
    assert len(rows) == 1
    row = rows[0]
    assert row["class"] == "stale-terminal" and row["action"] == "dropped"
    assert row["card"] == tid and row["delegation"] == "del-20261203-024409-0097"
    assert row["status_at_enqueue"] == "review" and row["status_at_release"] == "done"
    assert row["enqueued_at"] and row["released_at"] >= row["enqueued_at"] and row["wake_id"]
    assert row["session_busy_at_enqueue"] is False


def test_replay_mid_turn_superseded_wake_dropped_while_card_still_in_review(env):
    """The 02:54 -> 02:58 window: the operator's session APPROVED the card after the wake was queued."""
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    _session_approves(tid, env["owner"].session_id, at=_enq(ev) + 5)
    assert fresh.filter_event(ev, stage="dequeue") is True
    (row,) = _rows(env)
    assert (row["class"], row["action"], row["status_at_release"]) == ("stale-superseded", "dropped", "review")


def test_plain_comment_by_the_session_leaves_the_wake_live(env):
    """Apollo 05:26: a plain comment is not a decision (on 12-03 a clock-correction comment on t_2474d68d
    landed seconds before the reader surfaced). The wake is delivered, class live."""
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    _session_acts(tid, env["owner"].session_id, kind="commented", at=_enq(ev) + 5)
    assert fresh.filter_event(ev) is False and ev.text == FINDING
    (row,) = _rows(env)
    assert (row["class"], row["action"]) == ("live", "delivered")


@pytest.mark.parametrize("kind", ["completed", "archived", "changes_requested", "sendback"])
def test_deciding_action_by_the_session_drops_the_wake(env, kind):
    tid = _card(env)
    _review(tid)                                   # card status left at review: the class is the action's
    ev = _surface(env, tid)
    _session_acts(tid, env["owner"].session_id, kind=kind, at=_enq(ev) + 5)
    assert fresh.filter_event(ev) is True
    (row,) = _rows(env)
    assert (row["class"], row["action"]) == ("stale-superseded", "dropped")


def test_approve_stamp_by_another_session_or_before_enqueue_does_not_supersede(env):
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    _session_approves(tid, "some-other-session", at=_enq(ev) + 5)
    _session_approves(tid, env["owner"].session_id, at=_enq(ev) - 5)
    assert fresh.filter_event(ev) is False
    assert [(r["class"], r["action"]) for r in _rows(env)] == [("live", "delivered")]


def _drops_off(on):
    from hermes_constants import get_default_hermes_root

    flag = get_default_hermes_root().joinpath(*fresh.DROPS_OFF)
    if on:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
    else:
        flag.unlink(missing_ok=True)


def test_off_switch_makes_superseded_and_redundant_log_only_read_per_release(env):
    """Apollo 05:26 (b): the switch file is read at each release, no restart; rows keep their class."""
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid, delegation="del-off")
    _session_approves(tid, env["owner"].session_id, at=_enq(ev) + 5)
    _drops_off(True)
    assert fresh.filter_event(ev) is False and ev.text == FINDING       # superseded: delivered
    again = _surface(env, tid, delegation="del-off")
    assert fresh.filter_event(again) is False                          # redundant: delivered
    rows = _rows(env)
    assert [(r["class"], r["action"], r.get("drops_off")) for r in rows] == [
        ("stale-superseded", "delivered", True), ("redundant", "delivered", True)]
    _drops_off(False)                                                  # switch back, same process
    third = _surface(env, tid, delegation="del-off")
    assert fresh.filter_event(third) is True
    assert (_rows(env)[-1]["class"], _rows(env)[-1]["action"]) == ("redundant", "dropped")


def test_off_switch_leaves_terminal_drops_alone(env):
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    _done(tid)
    _drops_off(True)
    try:
        assert fresh.filter_event(ev) is True
    finally:
        _drops_off(False)
    (row,) = _rows(env)
    assert (row["class"], row["action"], row.get("drops_off")) == ("stale-terminal", "dropped", None)


def test_live_boomerang_wake_is_delivered_and_logged_once(env):
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    _session_approves(tid, "some-other-session", at=_enq(ev) + 5)
    assert fresh.filter_event(ev, stage="admit") is False and ev.text == FINDING
    assert fresh.filter_event(ev, stage="dequeue") is False, "a second check of the same wake"
    (row,) = _rows(env)
    assert (row["class"], row["action"], row["stage"]) == ("live", "delivered", "admit")


def test_second_wake_of_the_same_delegation_is_redundant(env):
    tid = _card(env)
    _review(tid)
    first = _surface(env, tid, delegation="del-r")
    assert fresh.filter_event(first) is False
    again = _surface(env, tid, delegation="del-r")
    assert fresh.filter_event(again) is True
    assert [(r["class"], r["action"]) for r in _rows(env)] == [("live", "delivered"), ("redundant", "dropped")]


def test_non_boomerang_wake_acted_on_is_logged_but_still_delivered(env):
    tid = _card(env)
    _review(tid)
    entry = env["owner"]
    card = {"board": None, "task_id": tid, "title": "t", "items": [{"kind": "review_requested", "trigger": "review_requested", "event_ts": 1}]}
    assert asyncio.run(_deliver(env, entry, card)) is True
    ev = env["adapter"].handled[-1]
    _session_approves(tid, env["owner"].session_id, at=_enq(ev) + 5)
    assert fresh.filter_event(ev) is False
    (row,) = _rows(env)
    assert (row["class"], row["action"], row["delegation"]) == ("stale-superseded", "delivered", None)


async def _deliver(env, entry, card):
    from gateway import kanban_owner_wake as ow

    return await ow.deliver_turn(env["runner"], entry, ow.render_prompt([card]), [card])


def test_folded_wake_is_still_rechecked(env):
    """run_busy._coalesce_card_wake appends a fold note; that is not a merged human message."""
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    ev.text += "\n\n[2 earlier notices for this card folded into this one]"
    _done(tid)
    assert fresh.filter_event(ev) is True


def test_folded_wake_with_the_producers_own_note_is_still_rechecked(env):
    """Prism adf31d88e401 (t_fae510f4): the note the producer writes today, not a hand-copied one."""
    from gateway.run_busy import _with_folded_note
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    ev.text = _with_folded_note(ev.text, ["review", "review deadman"])
    _done(tid)
    assert fresh.filter_event(ev) is True


def test_merged_human_text_is_never_dropped_but_logged(env):
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid)
    ev.text += "\nAce: also check the relay"
    _done(tid)
    assert fresh.filter_event(ev) is False
    (row,) = _rows(env)
    assert (row["class"], row["action"], row.get("merged")) == ("stale-terminal", "delivered", True)


def test_wake_logged_delivered_then_dropped_by_a_later_check_gets_its_drop_row(env):
    """Prism a385ed83c073: a wake that passed one release check and went stale before a later one ends
    with a drop row (the last row per wake_id is the outcome), and its delegation is not memoised as
    released, so a later wake of the same delegation is not called redundant."""
    tid = _card(env)
    _review(tid)
    ev = _surface(env, tid, delegation="del-p1")
    assert fresh.filter_event(ev, stage="admit") is False
    _done(tid)
    assert fresh.filter_event(ev, stage="dequeue") is True
    assert fresh.filter_event(ev, stage="dequeue") is True, "a third check writes nothing more"
    rows = _rows(env)
    assert [(r["class"], r["action"]) for r in rows] == [("live", "delivered"), ("stale-terminal", "dropped")]
    assert rows[1]["wake_id"] == rows[0]["wake_id"] and rows[1]["revises"] == "delivered"
    assert ("", tid, "del-p1") not in fresh._RELEASED


def test_non_surface_boomerang_handback_is_not_dropped_at_release(env):
    """Prism 914ed5501793: a superseded_read (or a lost-wake resurface) handback is sent on a moved card on
    purpose; the release check logs its class and delivers it, like the send-time guard."""
    tid = _card(env)
    _review(tid)
    entry = {"task_id": tid, "board": None, "home_sid": env["owner"].session_id, "kind": "review_requested",
             "title": "pq kex", "event_ts": 1, "delegation_id": "del-sr", "action": bw.SUPERSEDED_READ,
             "route": {"platform": "discord", "chat_id": CHAT}}
    assert asyncio.run(bw.resurface(env["runner"], entry, FINDING)) is True
    ev = env["adapter"].handled[-1]
    _done(tid)
    assert fresh.filter_event(ev) is False and ev.text == FINDING
    (row,) = _rows(env)
    assert (row["class"], row["action"], row["handback_action"]) == ("stale-terminal", "delivered", "superseded_read")


def test_dead_fork_original_wake_survives_an_owner_action_but_not_a_terminal_card(env):
    """Prism 914ed5501793 round 2: a review child died (context_length_exceeded); _fail queues its
    ORIGINAL wake with no action and fork_died. The owner's session comments while the wake waits: the
    wake is still delivered (the turn is still owed). Once the card is done it is dropped as terminal."""
    tid = _card(env)
    _review(tid)
    entry = {"task_id": tid, "board": None, "home_sid": env["owner"].session_id, "kind": "review_requested",
             "title": "pq kex", "event_ts": 1, "delegation_id": "del-dead", "action": None, "fork_died": True,
             "route": {"platform": "discord", "chat_id": CHAT}}
    assert asyncio.run(bw.resurface(env["runner"], entry, "original wake text")) is True
    ev = env["adapter"].handled[-1]
    _session_approves(tid, env["owner"].session_id, at=_enq(ev) + 5)
    assert fresh.filter_event(ev) is False and ev.text == "original wake text"
    (row,) = _rows(env)
    assert (row["class"], row["action"], row.get("fork_died")) == ("stale-superseded", "delivered", True)
    assert asyncio.run(bw.resurface(env["runner"], dict(entry, delegation_id="del-dead2"), "again")) is True
    ev2 = env["adapter"].handled[-1]
    _done(tid)
    assert fresh.filter_event(ev2) is True
    assert [(r["class"], r["action"]) for r in _rows(env)][-1] == ("stale-terminal", "dropped")


def test_main_train_owner_notice_on_a_done_card_is_delivered_at_release(env):
    """Prism 914ed5501793 round 3: main-train's owner notice wakes the owner of a CLOSED card on purpose.
    The boomerang turn (action surface) carries that classification to the release check."""
    tid = _card(env)
    _done(tid)
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "mechanical_wake", {"by": "card-mechanical-wake", "source": "main-train",
                                                        "episode": "main-train-owner:o/r#5:mt-1"})
        eid = conn.execute("SELECT MAX(id) FROM task_events").fetchone()[0]
    entry = {"task_id": tid, "board": None, "home_sid": env["owner"].session_id, "kind": "mechanical_wake",
             "title": "pq kex", "event_ts": 1, "event_id": eid, "delegation_id": "del-mt", "action": "surface",
             "route": {"platform": "discord", "chat_id": CHAT}}
    assert asyncio.run(bw.resurface(env["runner"], entry, FINDING)) is True
    ev = env["adapter"].handled[-1]
    assert fresh.filter_event(ev) is False and ev.text == FINDING
    (row,) = _rows(env)
    assert (row["action"], row["status_at_release"]) == ("delivered", "done")


def test_dropped_boomerang_turn_keeps_its_full_read_in_the_release_row(env):
    """Prism b2bc0ac2d618: the card comments carry only the capped summary; the dropped turn's full text
    (evidence included) stays retrievable in the release log row, keyed by the delegation."""
    tid = _card(env)
    _review(tid)
    text = FINDING + "\nevidence:\n- ARM64 smoke suite never ran"
    entry = {"task_id": tid, "board": None, "home_sid": env["owner"].session_id, "kind": "review_requested",
             "title": "pq kex", "event_ts": 1, "delegation_id": "del-ev", "action": "surface",
             "route": {"platform": "discord", "chat_id": CHAT}}
    assert asyncio.run(bw.resurface(env["runner"], entry, text)) is True
    ev = env["adapter"].handled[-1]
    _session_approves(tid, env["owner"].session_id, at=_enq(ev) + 5)
    assert fresh.filter_event(ev) is True
    (row,) = _rows(env)
    assert (row["class"], row["action"], row["delegation"]) == ("stale-superseded", "dropped", "del-ev")
    assert "ARM64 smoke suite never ran" in row["dropped_text"]


def _timer_wake(env, *, until_in, actor=None):
    """A schedule_elapsed owner turn, then a new timer on the card by ``actor`` while the turn waits."""
    tid = _card(env)
    card = {"board": None, "task_id": tid, "title": "t",
            "items": [{"kind": "schedule_elapsed", "trigger": "woke_nonspawnable", "event_ts": 1}]}
    assert asyncio.run(_deliver(env, env["owner"], card)) is True
    ev = env["adapter"].handled[-1]
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'scheduled', next_eligible_at = ? WHERE id = ?", (_enq(ev) + until_in, tid))
        kb._append_event(conn, tid, "scheduled", {"until": _enq(ev) + until_in})
        conn.execute("UPDATE task_events SET actor_session_id = ?, created_at = ? "
                     "WHERE id = (SELECT MAX(id) FROM task_events)", (actor or env["owner"].session_id, _enq(ev) + 5))
    return ev


def test_timer_turn_is_dropped_once_its_session_set_a_new_timer(env):
    """t_cf95bcf6: a timer turn that waited behind a busy turn in which the session re-timed the card."""
    assert fresh.filter_event(_timer_wake(env, until_in=3600)) is True
    (row,) = _rows(env)
    assert (row["class"], row["action"]) == ("stale-reparked", "dropped")


@pytest.mark.parametrize("kw", [{"until_in": -60}, {"until_in": 3600, "actor": "some-other-session"}])
def test_timer_turn_still_wakes_without_a_new_timer_of_its_own_ahead(env, kw):
    assert fresh.filter_event(_timer_wake(env, **kw)) is False


def test_timer_turn_still_wakes_when_another_session_replaced_the_timer(env):
    """Prism 95867c551c19: the session's own new timer is history once someone else re-parks the card."""
    ev = _timer_wake(env, until_in=3600)
    tid = ev.metadata[fresh.META_KEY][0]["task_id"]
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, tid, "scheduled", {"until": None})
        conn.execute("UPDATE task_events SET actor_session_id = 'some-other-session', created_at = ? "
                     "WHERE id = (SELECT MAX(id) FROM task_events)", (_enq(ev) + 10,))
    assert fresh.filter_event(ev) is False


def test_timer_turn_off_switch(env):
    ev = _timer_wake(env, until_in=3600)
    _drops_off(True)
    try:
        assert fresh.filter_event(ev) is False
    finally:
        _drops_off(False)
