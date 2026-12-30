"""t_4759f1ab: an operator's ``merge-hold:`` comment on the card keeps the review fork away from the PR.

The fork's ``approve`` is an operator stamp that the lander does not check against that comment, so a hold the
operator posted to read the PR himself did not stop it. Real temp board and notifier ticks (the dispatch suite's
fixture).
"""
from __future__ import annotations

import time

import pytest

from gateway import kanban_boomerang_yes as yes
from hermes_cli import kanban_db as kb
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401
    REPO, _card, _claims, _green, _human_handback, _sub, _tick, _turn_kinds, _verdict, ah, env as wake_env,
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
    res = ah.execute_verdict(entry, _verdict(entry, "approve", head=HEAD, summary="read passes"))
    assert len(stamps) == stamped and res["action"] == ("approve" if stamped else "surface"), res
    assert stamped or "merge-hold" in res["degraded"]
