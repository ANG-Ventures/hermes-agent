"""t_b213fc7f: the executor records a surfaced comment's id only when the comment is all the child said.

Drives the real run entry against a temp board (fixtures from the dispatch tests).
"""
from __future__ import annotations

import json

import pytest

from gateway import kanban_boomerang_wake as ah
from gateway import kanban_wake_land_note as land_note
from hermes_cli import kanban_db as kb
from tests.gateway import test_kanban_boomerang_wake_dispatch as dispatch
from tests.gateway.test_kanban_boomerang_wake_dispatch import _claimed_entry, _mechanical_card, _run, _verdict

env = dispatch.env   # the fixture

_LAND_LINE = "land-9 ended rc=1 and reported no merge: o/r#9 at 0123456789ab (run 17-1)"


_WHOLE = {"summary": _LAND_LINE, "evidence": []}


@pytest.mark.parametrize("row,verdict,above,recorded", [
    ("mechanical_wake", _WHOLE, "", True),
    ("mechanical_wake", _WHOLE, "Delegation ID: `{id}`", True),
    ("mechanical_wake", _WHOLE, "Delegation ID: {id}\nP1: the required check failed", False),
    ("mechanical_wake", _WHOLE, "Outcome: ok", False),
    ("mechanical_wake", {"summary": _LAND_LINE + "\nP1: the lift runs before the head check", "evidence": []}, "", False),
    ("mechanical_wake", {"summary": _LAND_LINE + ". " + "the guard is gone " * 20, "evidence": []}, "", False),
    ("mechanical_wake", {"summary": _LAND_LINE, "evidence": ["ci-shard-4 is red"]}, "", False),
    ("mechanical_wake", dict(_WHOLE, findings=["the guard is gone"]), "", False),
    ("mechanical_wake", dict(_WHOLE, note="the guard is gone"), "", False),
    ("mechanical_wake", _WHOLE, "<<< P1: the guard is gone", False),
    ("own_repo_review_red", _WHOLE, "", False),
])
def test_only_a_whole_mechanical_note_gets_its_comment_id_recorded(env, row, verdict, above, recorded):
    """t_b213fc7f: hermes-home's approve gate lets a landing job's status note through by this id alone, so a note
    that is not all the child said must not get one."""
    tid = _mechanical_card(env)
    entry = _claimed_entry(env, tid, row=row, kind="mechanical_wake")
    block = _verdict(entry, "surface", **verdict).partition("\n")[2]
    _run(env, entry, "completed", above.format(id=entry["delegation_id"]) + "\n" + block)
    with kb.connect_closing() as conn:
        [note] = [c for c in kb.list_comments(conn, tid) if c.body.startswith("[boomerang-wake] surfaced:")]
    from hermes_constants import get_hermes_home

    ledger = (get_hermes_home() / "state" / "delegation-ledger.jsonl").read_text(encoding="utf-8")
    got = [(r["event"], r["delegation_id"], r["surfaced_comment"], r["wake_event"])
           for r in map(json.loads, ledger.splitlines()) if "surfaced_comment" in r]
    assert got == ([("close", entry["delegation_id"], note.id, entry["event_id"])] if recorded else [])


@pytest.mark.parametrize("body,whole", [
    ('{"action": "surface", "summary": "%s", "evidence": []}', True),
    ('```json\n{"action": "surface", "summary": "%s", "evidence": []}\n```', True),
    ('{"action": "surface", "summary": "%s", "evidence": ["required check failed"], "evidence": []}', False),
    ('{"action": "surface", "summary": "required check failed", "summary": "%s", "evidence": []}', False),
    ('{"action": "surface", "summary": "%s", "findings": ["required check failed"], "findings": []}', False),
    ('{"action": "surface", "summary": "%s", "evidence": ["required check failed"], "\\u0065vidence": []}', False),
])
def test_a_key_written_twice_withholds_the_id(body, whole):
    """Prism 3200269e35d7: json.loads keeps the last value, so the first one reached neither the card nor the owner."""
    message = f"<<<BOOMERANG-VERDICT nonce=ab12>>>\n{body % _LAND_LINE}\n<<<END-VERDICT>>>"
    verdict = ah.parse_verdict({"verdict_nonce": "ab12"}, message)
    assert verdict["summary"] == _LAND_LINE
    assert land_note.is_whole(verdict, _LAND_LINE, message, "del-1") is whole


def test_the_child_is_told_to_copy_the_line(env):
    entry = _claimed_entry(env, _mechanical_card(env), row="mechanical_wake", kind="mechanical_wake")
    assert "ended rc=<n> and reported no merge: ..." in ah.build_goal(entry)
