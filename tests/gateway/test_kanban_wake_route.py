"""Card events on ``kanban.wake_window.straight_to_chat`` start no helper and reach the chat as a line (t_bde160ae).

A real notifier tick, owner-wake, wake state and window against a temp board; a helper that would start is recorded by
the ``env`` fixture's ``run_entry``.
"""
from __future__ import annotations

import asyncio
import copy
import json
import time

import pytest
import yaml

from gateway import kanban_owner_wake as ow
from gateway import kanban_wake_freshness as fresh
from gateway import kanban_wake_window as window
from gateway import run_busy
from gateway.platforms.base import MessageEvent, MessageType
from gateway.wake_digest import KEPT_READS_KEY, with_reads
from gateway.wake_kind import CARD_ID_KEY
from hermes_constants import get_hermes_home
from tests.gateway._kanban_wake_tick import tick
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    REPO, WORKER_SID, _card, _claims, _handback, _raw_event, _reconcile, _sub, ah, env as wake_env, kb,
)

HEAD = "abcdef1234" + "0" * 30


def _mechanical(source, episode, text, **extra):
    return "mechanical_wake", {"by": "card-mechanical-wake", "source": source, "episode": episode, "text": text, **extra}


def _job(rc, last):
    return _mechanical("detached-run", "detached:1-2", f"[detached-run] your detached job tg-7 for card t_1 (board default) "
                       f"stopped: rc={rc}. Last log line: {last}. Log: /x/log (run_id 1-2). Read it and decide.",
                       job="tg-7", rc=str(rc), outcome="green" if rc == 0 else "failed")


#: The name in the setting -> the board event, and what its line must say besides the card's own facts.
EVENTS = {
    "blocked_assess": (("blocked", {"kind": "needs_input", "reason": "worker asks: A or B?"}),
                       ["worker blocked", "worker asks: A or B?"]),
    "review-hold-landed": (_mechanical("review-hold", f"review-hold-landed:{REPO}#72", f"[review-hold] {REPO}#72 merged; the "
                                       "card is not done. Close it, or say why it waits.", repo=REPO, pr=72),
                           ["PR merged, card still open", f"PR {REPO}#72 merged, head abcdef12", "Close it"]),
    "review-hold-held": (_mechanical("review-hold", "review-hold-held:1798", "[review-hold] needs your ruling", prs=[f"{REPO}#71"]),
                         ["in the review hold", "needs your ruling"]),
    "detached-run-ok": (_job(0, "RESULT release done"), ["background job ended", "Exit 0, job tg-7", "RESULT release done"]),
    "detached-run-failed": (_job(4, "suite red"), ["background job ended", "Exit 4, job tg-7", "Last log line: suite red"]),
    "changes_requested": (("changes_requested", {"reason": "P1: the lock is never released"}),
                          ["reviewer sent the work back", "P1: the lock is never released"]),
    "prism-sendback": (_mechanical("prism-sendback", f"prism-sendback:{REPO}#71 at {HEAD}", "[prism-sendback] open P0 0, open P1 9"),
                       ["reviewer send-back notice", "open P1 9"]),
    "closer-follow-ups": (_mechanical("closer-follow-ups", "follow-ups:t_1:5", "[closer] not closed\nCard or drop each one\n"
                                      "- fix the other caller"), ["follow-ups listed at close", "- fix the other caller"]),
    "obligation-reconciler": (_mechanical("obligation-reconciler", "obligations:ob_1@1", "[obligations] card t_1 has 1 open "
                                          "decision(s); claim one to hold it:\n- ob_1 (waiting 10 min): decide"),
                              ["open obligation", "ob_1 (waiting 10 min): decide"]),
}


@pytest.fixture
def env(request):
    return request.getfixturevalue("wake_env")


def _window(**keys):
    path = get_hermes_home() / "config.yaml"
    cfg = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
    cfg.setdefault("kanban", {}).setdefault("wake_window", {}).update(keys)
    path.write_text(yaml.safe_dump(cfg))


def _open_card(env, **kw):
    """A card with a handed-back PR, seen by both wake paths."""
    env["health"].update({(REPO, 71): {"state": "open", "mergeable_state": "clean", "failing": [], "head": HEAD},
                          (REPO, 72): {"state": "merged", "mergeable_state": "", "failing": [], "head": HEAD}})
    env["adapter"].gateway_runner = env["runner"]
    env["runner"]._running_agents = {}
    tid = _card(env, **kw)
    _sub(tid)
    _handback(tid, 71)
    tick(env)
    env["adapter"].handled.clear()
    env["dispatched"].clear()
    return tid


def _write(tid, event) -> int:
    kind, payload = event
    if kind in ("blocked", "changes_requested"):
        with kb.connect_closing() as conn, kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = ? WHERE id = ?", ("blocked" if kind == "blocked" else "ready", tid))
    return _raw_event(tid, kind, payload)


def _status(tid, status):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, tid))


def _chat_acts(env, tid, at):
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at, actor_session_id) VALUES (?,?,?,?,?)",
                     (tid, "changes_requested", "{}", at, env["group"].session_id))


def _claim(tid, event_id) -> dict:
    return _claims()[ah.claim_key("default", tid, event_id)]


def _release(env, after=10_000.0) -> list:
    """The window's own pass, *after* seconds from now; the texts the chat has by then."""
    async def go():
        await asyncio.gather(*await window.release_due(env["runner"]))

    real = time.time
    env["monkeypatch"].setattr("time.time", lambda: real() + after)
    try:
        asyncio.run(go())
    finally:
        env["monkeypatch"].setattr("time.time", real)
    return [e.text for e in env["adapter"].handled]


@pytest.mark.parametrize("name", EVENTS)
def test_empty_list_starts_a_helper_for_each_type(env, name):
    tid = _open_card(env)
    event = _write(tid, EVENTS[name][0])
    assert tick(env) == []
    assert [(e["task_id"], e["event_id"]) for e in env["dispatched"]] == [(tid, event)]
    assert _claim(tid, event)["queued_at"]


@pytest.mark.parametrize("name", EVENTS)
def test_a_listed_type_starts_no_helper_and_is_a_line_with_its_facts(env, name):
    tid = _open_card(env, title="the card")
    _window(straight_to_chat=[name])
    event = _write(tid, EVENTS[name][0])
    (turn,) = tick(env)
    print(turn.text)
    assert env["dispatched"] == []
    with kb.connect_closing() as conn:
        task = kb.get_task(conn, tid)
    pr = f"PR {REPO}#72 merged" if name == "review-hold-landed" else f"PR {REPO}#71 open, head abcdef12"
    for said in (f'{tid} "the card"', f"card {task.status}, {task.assignee}", pr, *EVENTS[name][1]):
        assert said in turn.text, said
    assert len(turn.text) <= 400 and "\n" not in turn.text and turn.metadata[CARD_ID_KEY] == tid
    row = _claim(tid, event)
    assert (row["outcome"], row["child_ran"], row["queued_at"], row["resurface_delivered"]) == (
        "straight_to_chat", False, None, True)
    assert name in row["reason"]
    assert env["adapter"].sent == [] or not any("[card event]" in s for s in env["adapter"].sent)
    env["adapter"].handled.clear()
    assert tick(env) == []   # once


def test_a_type_that_is_not_listed_keeps_its_helper(env):
    tid = _open_card(env)
    _window(straight_to_chat=list(EVENTS))
    _write(tid, _mechanical("hold-ready-page", "hold-ready:1", "[hold-ready] read it"))
    assert tick(env) == []
    assert [e["task_id"] for e in env["dispatched"]] == [tid]


@pytest.mark.parametrize("bad", ["blocked_assess", [1], {"a": 1}])
def test_an_unusable_list_is_an_empty_one(env, bad):
    tid = _open_card(env)
    _window(straight_to_chat=bad)
    _write(tid, EVENTS["blocked_assess"][0])
    assert tick(env) == []
    assert [e["task_id"] for e in env["dispatched"]] == [tid]


def test_a_long_event_is_cut_and_says_where_the_rest_is(env):
    tid = _open_card(env, title="t" * 200)
    _window(straight_to_chat=["changes_requested"])
    _write(tid, ("changes_requested", {"reason": "a long finding " * 60}))
    (turn,) = tick(env)
    assert len(turn.text) <= 400 and turn.text.endswith("more on the card")
    assert f"PR {REPO}#71 open, head abcdef12" in turn.text   # the facts are never what is cut


def test_two_events_of_one_card_are_one_line(env):
    tid, other = _open_card(env), _open_card(env)
    _window(straight_to_chat=list(EVENTS), min_wait=120, max_wait=600)
    _write(tid, EVENTS["detached-run-failed"][0])
    assert tick(env) == []
    _write(tid, EVENTS["prism-sendback"][0])
    _write(other, EVENTS["detached-run-ok"][0])
    assert tick(env) == []
    (text,) = _release(env)
    (line,) = [ln for ln in text.splitlines() if ln.startswith(f"- {tid}")]
    newest, older = line.split("; also: ")
    assert "reviewer send-back notice" in newest and "Exit 4, job tg-7" in older
    assert text.count("Exit 4, job tg-7") == 1 and f"- {other}" in text
    assert env["dispatched"] == []


def test_a_blocked_worker_does_not_wait(env):
    tid = _open_card(env)
    _window(straight_to_chat=list(EVENTS), min_wait=120, max_wait=600)
    _write(tid, EVENTS["blocked_assess"][0])
    (turn,) = tick(env)
    assert "worker asks: A or B?" in turn.text


@pytest.mark.parametrize("status", ["done", "archived"])
def test_a_waiting_event_of_a_closed_card_is_dropped_with_its_reason(env, status):
    tid = _open_card(env)
    _window(straight_to_chat=list(EVENTS), min_wait=120, max_wait=600)
    event = _write(tid, EVENTS["detached-run-failed"][0])
    assert tick(env) == []
    _status(tid, status)
    assert _release(env) == []
    row = json.loads(ah.BoomerangWakeState().archive_path.read_text().splitlines()[-1])
    assert (row["key"], row["outcome"], row["reason"]) == (
        ah.claim_key("default", tid, event), "dropped", f"the card is {status}")


def test_an_event_whose_card_closed_before_its_line_was_made_is_dropped(env):
    tid = _open_card(env)
    _window(straight_to_chat=list(EVENTS))
    event = _write(tid, EVENTS["detached-run-ok"][0])
    snapshot = ah.card_snapshot
    env["monkeypatch"].setattr(ah, "card_snapshot", lambda *a: {**snapshot(*a), "status": "done"})
    assert tick(env) == []
    row = _claim(tid, event)
    assert (row["outcome"], row["reason"], ah.BoomerangWakeState().handbacks()) == ("dropped", "the card is done", {})


def test_a_waiting_event_the_chat_already_acted_on_is_dropped(env):
    """The check that drops an overtaken helper result."""
    tid = _open_card(env)
    _window(straight_to_chat=list(EVENTS), min_wait=120, max_wait=600)
    event = _write(tid, EVENTS["review-hold-held"][0])
    assert tick(env) == []
    _chat_acts(env, tid, 4_000_000_000)
    assert _release(env) == []
    row = _claim(tid, event)
    assert row["outcome"] == "dropped" and "stale-superseded" in row["reason"]


@pytest.mark.parametrize("acted, dropped", [(-30, True), (-60, False), (-90, False)])
def test_what_the_chat_did_counts_from_the_event_not_from_its_line(env, acted, dropped):
    """The event is 60 s old when its line is made. Prism f8e46e71bd8b."""
    tid, now = _open_card(env), int(time.time())
    _window(straight_to_chat=list(EVENTS))
    event = _write(tid, EVENTS["review-hold-held"][0])
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = ? WHERE id = ?", (now - 60, event))
    _chat_acts(env, tid, now + acted)
    (turn,) = tick(env)
    assert fresh.filter_event(turn) is dropped
    assert _claim(tid, event)["outcome"] == ("dropped" if dropped else "straight_to_chat")


def _digest(env, *events):
    """The combined message of *events* ``(card, name)``, as it waits behind the chat's running turn."""
    _window(straight_to_chat=list(EVENTS), min_wait=120, max_wait=600)
    ids = [_write(tid, EVENTS[name][0]) for tid, name in events]
    assert tick(env) == []
    _release(env)
    (digest,) = env["adapter"].handled
    return digest, ids


def test_a_closed_card_leaves_the_combined_message_that_waits_behind_a_turn(env):
    """Prism b8530cede2d2."""
    tid, other = _open_card(env), _open_card(env)
    digest, (event, kept) = _digest(env, (tid, "detached-run-failed"), (other, "detached-run-ok"))
    _status(tid, "done")
    assert fresh.filter_event(digest) is False
    assert tid not in digest.text and f"- {other}" in digest.text and "1 more card need you" in digest.text
    row = json.loads(ah.BoomerangWakeState().archive_path.read_text().splitlines()[-1])
    assert (row["key"], row["outcome"], row["reason"]) == (
        ah.claim_key("default", tid, event), "dropped", "the card is done")
    assert _claim(other, kept)["outcome"] == "straight_to_chat"
    _status(other, "archived")
    assert fresh.filter_event(digest) is True   # nothing is left: no turn


def test_a_line_that_is_not_all_overtaken_stays_whole(env):
    """The chat acted between the two events of one card; and a wake of another kind shares the other card's line."""
    tid, other = _open_card(env), _open_card(env)
    digest, (first, second, third) = _digest(
        env, (tid, "detached-run-failed"), (tid, "prism-sendback"), (other, "detached-run-ok"))
    first_card = next(c for c in digest.metadata[fresh.META_KEY] if c["claim_key"] == ah.claim_key("default", tid, first))
    first_card["event_ts"] -= 60
    _chat_acts(env, tid, int(first_card["event_ts"]) + 30)
    digest._wake_digest["cards"][other]["kinds"].append("deadman")
    digest.text = run_busy._render_wake_digest(digest._wake_digest)
    _status(other, "done")
    before = digest.text
    assert fresh.filter_event(digest) is False and digest.text == before
    assert {_claim(t, e)["outcome"] for t, e in ((tid, first), (tid, second))} == {"straight_to_chat"}


def test_a_combined_message_with_a_persons_words_is_not_rewritten(env):
    tid, other = _open_card(env), _open_card(env)
    digest, _ids = _digest(env, (tid, "detached-run-failed"), (other, "detached-run-ok"))
    digest.text += "\n\nand what about the release?"
    _status(tid, "done")
    _status(other, "done")
    before = digest.text
    assert fresh.filter_event(digest) is False and digest.text == before


def _plain_wake(like, tid, text):
    """A wake for *tid* to the conversation of *like*, with no card entry (``META_KEY``)."""
    meta = {k: v for k, v in like.metadata.items() if k in run_busy._BINDING_META_KEYS}
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=like.source, internal=True, wake_kind="kanban",
                        metadata={**meta, CARD_ID_KEY: tid})


def test_a_wake_without_a_card_entry_keeps_the_message_when_every_other_line_leaves(env):
    """Prism 5bb39e42500c."""
    tid, other = _open_card(env), _open_card(env)
    digest, _ids = _digest(env, (tid, "detached-run-failed"), (other, "detached-run-ok"))
    run_busy._add_to_wake_digest(digest, _plain_wake(digest, "t_untracked", "read this one"))
    _status(tid, "done")
    _status(other, "done")
    for _check in range(2):   # the queue checks a turn at more than one place
        assert fresh.filter_event(digest) is False
        assert "t_untracked" in digest.text and "read this one" in digest.text
        assert tid not in digest.text and other not in digest.text
    (log,) = fresh.release_log_dir().glob("*.jsonl")
    rows = [json.loads(ln) for ln in log.read_text().splitlines()]
    assert [(r["card"], r["action"]) for r in rows if r["stage"] == "digest"] == [(tid, "dropped"), (other, "dropped")]


@pytest.mark.parametrize("plain_first", [False, True])
def test_two_combined_messages_made_one_keep_every_event_of_a_shared_card(env, plain_first):
    """``/queue run`` and a /stop release. Prism aeff960a31eb."""
    tid, other = _open_card(env), _open_card(env)
    first, _ids = _digest(env, (tid, "detached-run-ok"), (other, "detached-run-ok"))
    env["adapter"].handled.clear()
    _write(tid, EVENTS["detached-run-failed"][0])
    _write(other, EVENTS["prism-sendback"][0])
    assert tick(env) == []
    (_text,) = _release(env, after=20_000.0)
    (second,) = env["adapter"].handled
    waiting = [first, second, _plain_wake(first, tid, "a newer notice")]
    if plain_first:   # the message they fold into is then not one of the window's
        waiting.insert(0, _plain_wake(first, tid, "an older notice"))
    (whole,) = run_busy.digest_released_wakes(waiting)
    (line,) = [ln for ln in whole.text.splitlines() if ln.startswith(f"- {tid}")]
    said = [line.index(part) for part in ("a newer notice", "Exit 4, job tg-7", "Exit 0, job tg-7")]
    assert said == sorted(said) and line.count("Exit 4") == line.count("Exit 0") == 1   # newest first, each once
    assert "open P1 9" in whole.text


@pytest.mark.parametrize("kept", ["the helper's read", "[card event] t_1: an older event"])
def test_an_overtaken_line_that_holds_a_text_kept_from_its_slot_stays(env, kept):
    """It waited in the card's slot when the event took the slot, and has no entry. Prism a862afbae078."""
    tid, other = _open_card(env), _open_card(env)
    _window(straight_to_chat=list(EVENTS))
    _write(tid, EVENTS["detached-run-failed"][0])
    _write(other, EVENTS["detached-run-ok"][0])
    slots = {e.metadata[CARD_ID_KEY]: e for e in tick(env)}
    for read, left in (([], False), ([kept], True)):
        mine, its = (copy.deepcopy(slots[t]) for t in (tid, other))
        if read:
            mine.metadata[KEPT_READS_KEY] = read
            mine._wake_base_text = mine.text
            mine.text = with_reads(mine.text, tid, read)
        (digest,) = run_busy.digest_released_wakes([mine, its])
        _status(tid, "done")
        assert fresh.filter_event(digest) is False
        assert (tid in digest.text, kept in digest.text) == (left, left)
        _status(tid, "review")


def test_an_owner_comment_does_not_drop_a_blocked_worker(env):
    """A helper's result is refused then. Here the event itself would be lost."""
    tid = _open_card(env)
    with kb.connect_closing() as conn:
        kb.add_comment(conn, tid, "worker", "a note after the handback")
    _window(straight_to_chat=list(EVENTS))
    _write(tid, EVENTS["blocked_assess"][0])
    (turn,) = tick(env)
    assert "worker asks: A or B?" in turn.text


def test_a_refused_line_is_posted_once_and_its_turn_is_tried_again(env):
    tid = _open_card(env)
    _window(straight_to_chat=list(EVENTS))
    event = _write(tid, EVENTS["detached-run-failed"][0])
    env["adapter"].fail_turns = 1
    env["adapter"].sent.clear()
    assert tick(env) == []
    assert [s for s in env["adapter"].sent if "[card event]" in s] != []
    _reconcile(env)
    (turn,) = env["adapter"].handled
    assert "Exit 4, job tg-7" in turn.text and _claim(tid, event)["resurface_delivered"] is True
    assert len([s for s in env["adapter"].sent if "[card event]" in s]) == 1


@pytest.mark.parametrize("cut", [asyncio.CancelledError, RuntimeError])
def test_an_event_cut_by_a_restart_or_an_error_still_reaches_the_chat(env, cut):
    tid = _open_card(env)
    _window(straight_to_chat=list(EVENTS))
    _write(tid, EVENTS["detached-run-failed"][0])

    async def killed(*_a):
        raise cut

    send = ah.wake_route.send
    env["monkeypatch"].setattr(ah.wake_route, "send", killed)
    assert tick(env) == []
    env["monkeypatch"].setattr(ah.wake_route, "send", send)
    _reconcile(env)
    (turn,) = env["adapter"].handled
    assert "Exit 4, job tg-7" in turn.text and env["dispatched"] == []


# --- the per-card hold before the window ------------------------------------------------------


@pytest.mark.parametrize("min_wait, turns", [(0, 0), (120, 1)])
def test_the_per_card_hold_is_off_while_the_window_is_on(env, min_wait, turns):
    """A second block on one card within COALESCE_SECONDS: held with no window, at once with it."""
    env["adapter"].gateway_runner = env["runner"]
    env["runner"]._running_agents = {}
    _window(min_wait=min_wait, max_wait=600)
    tid = _card(env, auto=False)
    _status(tid, "blocked")
    state = ow.WakeState(get_hermes_home() / "gateway" / "t.json")
    state.cursors = {"default": 0}
    now = 1_000_000.0
    state.last_wake[f"default|{tid}"] = now - 60
    _raw_event(tid, "blocked", {"kind": "needs_input", "reason": "second ask"})
    assert asyncio.run(ow.tick(env["runner"], now=now, state=state)) == turns
    assert ["second ask" in e.text for e in env["adapter"].handled] == [True] * turns
    assert bool(state.pending) == (not turns)
