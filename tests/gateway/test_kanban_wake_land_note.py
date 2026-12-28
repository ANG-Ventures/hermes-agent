"""t_b213fc7f: the executor records a surfaced comment's id only when the comment is all the child said.

Drives the real run entry against a temp board (fixtures from the dispatch tests).
"""
from __future__ import annotations

import json

import pytest

from gateway import kanban_boomerang_wake as ah
from hermes_cli import kanban_db as kb
from tests.gateway import test_kanban_boomerang_wake_dispatch as dispatch
from tests.gateway.test_kanban_boomerang_wake_dispatch import _claimed_entry, _mechanical_card, _run, _verdict

env = dispatch.env   # the fixture

_LAND_LINE = "land-9 ended rc=1 and reported no merge: o/r#9 at 0123456789ab (run 17-1)"


@pytest.mark.parametrize("row,verdict,recorded", [
    ("mechanical_wake", {"summary": _LAND_LINE, "evidence": []}, True),
    ("mechanical_wake", {"summary": _LAND_LINE + "\nP1: the lift runs before the head check", "evidence": []}, False),
    ("mechanical_wake", {"summary": _LAND_LINE + ". " + "the guard is gone " * 20, "evidence": []}, False),
    ("mechanical_wake", {"summary": _LAND_LINE, "evidence": ["ci-shard-4 is red"]}, False),
    ("mechanical_wake", {"summary": _LAND_LINE, "evidence": [], "findings": ["the guard is gone"]}, False),
    ("own_repo_review_red", {"summary": _LAND_LINE, "evidence": []}, False),
])
def test_only_a_whole_mechanical_note_gets_its_comment_id_recorded(env, row, verdict, recorded):
    """t_b213fc7f: hermes-home's approve gate lets a landing job's status note through by this id alone, so a note
    that is not all the child said must not get one."""
    tid = _mechanical_card(env)
    entry = _claimed_entry(env, tid, row=row, kind="mechanical_wake")
    _run(env, entry, "completed", _verdict(entry, "surface", **verdict))
    with kb.connect_closing() as conn:
        [note] = [c for c in kb.list_comments(conn, tid) if c.body.startswith("[boomerang-wake] surfaced:")]
    from hermes_constants import get_hermes_home

    ledger = (get_hermes_home() / "state" / "delegation-ledger.jsonl").read_text(encoding="utf-8")
    got = [(r["event"], r["delegation_id"], r["surfaced_comment"], r["wake_event"])
           for r in map(json.loads, ledger.splitlines()) if "surfaced_comment" in r]
    assert got == ([("close", entry["delegation_id"], note.id, entry["event_id"])] if recorded else [])


def test_the_child_is_told_to_copy_the_line(env):
    entry = _claimed_entry(env, _mechanical_card(env), row="mechanical_wake", kind="mechanical_wake")
    assert "ended rc=<n> and reported no merge: ..." in ah.build_goal(entry)
