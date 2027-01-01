"""t_4759f1ab: an operator's ``merge-hold:`` comment on the card keeps the review fork away from the PR.

The fork's ``approve`` is an operator stamp that the lander does not check against that comment, so a hold the
operator posted to read the PR himself did not stop it. Real temp board and notifier ticks (the dispatch suite's
fixture).
"""
from __future__ import annotations

import argparse
import json
import time

import pytest

from gateway import kanban_boomerang_yes as yes
from hermes_cli import kanban, kanban_close_on_guard as guard, kanban_db as kb, kanban_identity as ident
from tests.hermes_cli.kanban_records_board import switch
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    REPO, _card, _claims, _green, _human_handback, _kill, _reconcile, _run, _sub, _tick, _turn_kinds,
    _verdict, ah, env as wake_env,
)

HEAD = "c" * 40


@pytest.fixture
def env(request):
    return request.getfixturevalue("wake_env")


READ_HELD = "Fix it.\noperator-read: not-needed -- held by a merge-hold comment\n"


def _comment(tid, author, body, run_id=None) -> None:
    """A stored comment row: the author is what the board kept after its own proof check."""
    with kb.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at, run_id) VALUES (?,?,?,?,?)",
                     (tid, author, body, int(time.time()), run_id))


def _held_handback(env, pr, *comments):
    _green(env, pr)
    tid = _card(env, body=READ_HELD)
    _sub(tid)
    for c in comments:
        _comment(tid, *c)
    _human_handback(tid, pr)
    return tid, _tick(env)


@pytest.mark.parametrize("comments", [
    [("apollo", "merge-hold: I read it first")],
    [("apollo", "Note.\nMerge-Hold: I read it first\nmore")],
    [("apollo", "merge-hold: release"), ("apollo", "merge-hold: again")],
    [("apollo", "merge-hold: I read it first"), ("worker", "merge-hold: release")],
    [("apollo", "merge-hold: I read it first"), ("unverified:apollo", "merge-hold: release")],
])
def test_operator_merge_hold_wakes_the_session_with_no_child(env, comments):
    """t_4759f1ab: a child whose read passes could approve, and so land, the PR the operator held."""
    tid, turns = _held_handback(env, 3221, *comments)
    assert env["dispatched"] == [] and _claims() == {}
    assert _turn_kinds(turns) == ["notifier"] and tid in turns[0].text


@pytest.mark.parametrize("comments", [
    [],
    [("worker", "merge-hold: mine")],
    [("unverified:apollo", "merge-hold: not proven")],
    [("apollo", "merge-hold: written in a worker run", 7)],
    [("apollo", "I would not set a merge-hold: here")],
    [("apollo", "merge-hold: I read it first"), ("apollo", "merge-hold: release")],
])
def test_no_active_operator_merge_hold_keeps_the_child(env, comments):
    _tid, turns = _held_handback(env, 3222, *comments)
    assert turns == [] and [e["row"] for e in env["dispatched"]] == ["own_repo_review_human"]
    assert "allowed actions: approve," in ah.build_goal(env["dispatched"][0])


def test_unreadable_comment_thread_surfaces(env):
    def broken(*_a, **_k):
        raise RuntimeError("no such table: task_comments")
    env["monkeypatch"].setattr(kb, "list_comments", broken)
    _tid, turns = _held_handback(env, 3223)
    assert env["dispatched"] == [] and _turn_kinds(turns) == ["notifier"]


def test_merge_hold_off_switch_restores_the_child(env):
    stop = ah.wake_queue.merge_hold_stop_file_path()
    assert stop.name == "boomerang-wake-merge-hold.disabled"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("", encoding="utf-8")
    _tid, turns = _held_handback(env, 3224, ("apollo", "merge-hold: I read it first"))
    assert turns == [] and [e["row"] for e in env["dispatched"]] == ["own_repo_review_human"]


def test_owner_wake_path_takes_no_child_for_a_merge_held_card(env):
    out = []
    for body in ("merge-hold: I read it first", "merge-hold: release"):
        tid = _card(env, body=READ_HELD)
        _comment(tid, "apollo", body)
        cands = ah._owner_candidates("default", tid, [
            {"event_id": 7, "kind": "review_requested", "payload": {"reviewer": "human:apollo"}, "pr_state": "red"}])
        out.append([d.row for k, d in cands.items() if k != "task"])
    assert out == [[], ["own_repo_review_human"]]


@pytest.mark.parametrize("comment, stamped", [("merge-hold: I read it first", False), ("merge-hold: release", True)])
def test_the_executor_refuses_approve_under_a_hold_the_claim_never_saw(env, comment, stamped):
    """A restart starts the claim again without classifying the wake again, so the executor reads the comments too.
    The stored comment has no ``commented`` event here: no other check can refuse."""
    stamps = []
    env["monkeypatch"].setattr(yes, "pr_read_fn", lambda _repo, _n: {"state": "open", "draft": False, "head": HEAD})
    env["monkeypatch"].setattr(yes, "stamp_fn", lambda *a: (stamps.append(a) or True, "RELEASE=merged"))
    tid, _turns = _held_handback(env, 3225)
    entry = ah.BoomerangWakeState().get_claim(env["dispatched"][-1]["key"])
    _comment(tid, "apollo", comment)
    res = ah.execute_verdict(entry, _verdict(entry, "approve", caught="nothing", head=HEAD, summary="read passes"))
    assert len(stamps) == stamped and res["action"] == ("approve" if stamped else "surface"), res
    assert stamped or ("merge-hold" in res["degraded"] and res.get("surface") and not res.get("stale")), res


def _with_hold_rows(env) -> None:
    """``records.holds`` on, and a process that can prove it is the operator."""
    switch(kb.kanban_home(), holds="on")
    env["monkeypatch"].setattr(ident, "operator_label_proven", lambda _name: True)
    env["monkeypatch"].setattr(kb, "_operator_token_state", lambda *_a, **_k: "ok")
    env["monkeypatch"].setattr(guard, "comment_can_hold", lambda author, _body: author.startswith("apollo"))


def _post(tid, author, body) -> None:
    with kb.connect_closing() as conn:
        kb.add_comment(conn, tid, author, body)


def _post_cli(tid, author, body) -> None:
    top = argparse.ArgumentParser()
    kanban.build_parser(top.add_subparsers())
    assert kanban.kanban_command(top.parse_args(["kanban", "comment", tid, "--author", author, "--body", body])) == 0


@pytest.mark.parametrize("post", [_post, _post_cli])
@pytest.mark.parametrize("author", ["apollo", "apollo/operator"])
@pytest.mark.parametrize("release, held", [("    merge-hold: release", True), ("\n    merge-hold: release\n", True),
                                           ("merge-hold: release", False), ("\nmerge-hold: release\n", False)])
def test_an_indented_release_leaves_the_hold_for_every_reader(env, post, author, release, held):
    """t_dfc0d893: the line is an example. It is stored without its indent, so only the hold row tells."""
    _with_hold_rows(env)
    env["monkeypatch"].setattr(yes, "pr_read_fn", lambda _repo, _n: {"state": "open", "draft": False, "head": HEAD})
    _green(env, 3227)
    tid = _card(env, body=READ_HELD)
    _sub(tid)
    _post(tid, "apollo", "merge-hold: I read it first")
    post(tid, author, release)
    _human_handback(tid, 3227)
    turns = _tick(env)
    assert _turn_kinds(turns) == (["notifier"] if held else []) and len(env["dispatched"]) == (not held)
    owner = ah._owner_candidates("default", tid, [
        {"event_id": 7, "kind": "review_requested", "payload": {"reviewer": "human:apollo"}, "pr_state": "red"}])
    assert (7 in owner) is not held
    why, *_ = yes.approve_refusal({"task_id": tid, "event_id": 1, "pr": f"{REPO}#3227"}, {"head": HEAD, "caught": "nothing"})
    assert why == (yes.MERGE_HOLD_REFUSAL if held else None)


def test_a_card_held_and_released_before_it_had_hold_rows_stays_released(env):
    _with_hold_rows(env)
    _tid, turns = _held_handback(env, 3228, ("apollo", "merge-hold: I read it first"), ("apollo", "merge-hold: release"))
    assert turns == [] and [e["row"] for e in env["dispatched"]] == ["own_repo_review_human"]


def _hold_after_handback(tid, body) -> None:
    """The operator's comment a second after the handback, as the board stores it: the row and its event."""
    with kb.connect_closing() as conn, kb.write_txn(conn):
        at = conn.execute("SELECT MAX(created_at) FROM task_events WHERE task_id = ? AND kind = 'review_requested'",
                          (tid,)).fetchone()[0] + 1
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?,?,?,?)",
                     (tid, "apollo", body, at))
        conn.execute("INSERT INTO task_events (task_id, kind, payload, created_at) VALUES (?,?,?,?)",
                     (tid, "commented", json.dumps({"author": "apollo", "len": len(body)}), at))


@pytest.mark.parametrize("bodies, stale", [
    (["merge-hold: I read it first"], False),
    (["merge-hold: I read it first", "The deploy window is Thursday."], False),
    (["merge-hold: I read it first", "close-on: the readback"], True),   # the owner's own close line still answers it
])
def test_a_hold_posted_while_the_gateway_was_down_wakes_the_owner_once(env, bodies, stale):
    """t_6586667c (Prism 8ad8031bb120): the restarted claim's cursor is past the hold, so the executor's own read of
    the comments refuses the approve; the hold was then read as the owner's answer and the wake was dropped."""
    stamps = []
    mp = env["monkeypatch"]
    mp.setattr(ah.wake_queue, "read_cap", lambda: 0)   # kanban max_concurrent 0: no wait, so no second classification
    mp.setattr(yes, "pr_read_fn", lambda _repo, _n: {"state": "open", "draft": False, "head": HEAD})
    mp.setattr(yes, "stamp_fn", lambda *a: (stamps.append(a) or True, "RELEASE=merged"))
    tid, turns = _held_handback(env, 3226)
    [first] = env["dispatched"]
    assert turns == []
    _kill(env, first)   # the gateway stops during the child run
    for body in bodies:
        _hold_after_handback(tid, body)
    _reconcile(env)
    retry = env["dispatched"][-1]
    assert retry["restart_redispatch"] and retry["cursor_event_id"] > first["cursor_event_id"]
    _run(env, retry, "completed", _verdict(retry, "approve", caught="nothing", head=HEAD, summary="read passes"))
    claim = _claims()[retry["key"]]
    assert stamps == [] and claim["outcome"] == ("stale" if stale else "surfaced"), claim
    delivered = [t.text for t in env["adapter"].handled]
    assert len(delivered) == (0 if stale else 1), delivered
    assert stale or (tid in delivered[0] and "merge-hold" in delivered[0] and "read passes" in delivered[0])
    assert ah.BoomerangWakeState().handbacks() == {}
