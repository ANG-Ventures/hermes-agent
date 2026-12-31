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


# --- t_bd061fc5: the whole text, kept in the claim's terminal record ---------------------------------------------

_EVIDENCE = [f"check {n}: " + "read the job log; " * 12 for n in range(5)]


def _surface(env, row="mechanical_wake", above="Delegation ID: `{id}`", **verdict):
    """The real run entry on one surfaced verdict -> (the card comment's text, the claim as the archive file holds it)."""
    tid = _mechanical_card(env)
    entry = _claimed_entry(env, tid, row=row, kind="mechanical_wake")
    block = _verdict(entry, "surface", **verdict).partition("\n")[2]
    _run(env, entry, "completed", above.format(id=entry["delegation_id"]) + "\n" + block)
    state = ah.BoomerangWakeState()
    state.drop_handback(entry["delegation_id"])   # delivered: nothing holds the claim in the hot file
    assert entry["key"] not in json.loads(state.path.read_text(encoding="utf-8"))["claims"]
    claim = [r for r in map(json.loads, state.archive_path.read_text(encoding="utf-8").splitlines())
             if r["key"] == entry["key"]][-1]
    with kb.connect_closing() as conn:
        [note] = [c.body for c in kb.list_comments(conn, tid) if c.body.startswith("[boomerang-wake] surfaced:")]
    return note.partition("surfaced: ")[2].rpartition(" (delegation ")[0], claim


def test_the_closed_claim_keeps_what_the_comment_cuts(env):
    summary = "the landing stopped on a refused stamp; " * 9 + "the owner re-queues it.\nsend back: the guard is gone"
    comment, claim = _surface(env, summary=summary, evidence=_EVIDENCE)
    assert len(comment) <= ah.COMMENT_SUMMARY_MAX and "send back" not in comment   # the card is as short as before
    assert claim["surfaced_text"] == [summary, *(e.strip() for e in _EVIDENCE)]


def test_nothing_the_child_wrote_is_left_out(env):
    _, claim = _surface(env, above="Delegation ID: {id}\nP1: the check failed", summary="stopped", evidence="one string",
                        findings=[{"file": "a.py", "why": ["no", "test"]}, None, " "], verdict="HOLD")
    text = claim["surfaced_text"]
    assert text[:-1] == ["stopped", "one string", "file: a.py", "why: no", "why: test", "verdict: HOLD"]
    assert text[-1].endswith("P1: the check failed")


def test_two_values_are_never_joined_into_a_phrase(env):
    # Prism 04571096f603: joined, this read "send back" and "said ... hold", a verdict the child never gave
    _, claim = _surface(env, summary="stopped", evidence=[["send", "back"], {"actor": "desk said", "label": "hold"}],
                        findings=[{"checks": {"lints": "green", "none": None, "empty": []}}])
    assert claim["surfaced_text"] == ["stopped", "send", "back", "actor: desk said", "label: hold", "checks",
                                      "lints: green", "checks", "none", "checks", "empty"]


def test_a_lone_surrogate_never_loses_the_claim(env):
    # Prism d7aa1da9fdb6: JSON may escape half a character, and UTF-8 storage refuses it
    _, claim = _surface(env, summary="stopped", evidence=["a", "b", "c", "cut \ud83d here", {"k\udc00": "whole \U0001f600"}])
    assert claim["surfaced_text"][-2:] == ["cut \\ud83d here", "k\\udc00: whole \U0001f600"]
    json.dumps(claim, ensure_ascii=False).encode("utf-8")   # what the owed_wakes row is written as


def test_a_lone_surrogate_in_a_label_alone_never_loses_the_claim(env):
    # Prism 04571096f603, second round: the label of a nested object is a string of its own
    _, claim = _surface(env, summary="stopped", evidence=[], **{"\ud800": {"status": "HOLD"}})
    assert claim["surfaced_text"] == ["stopped", "\\ud800", "status: HOLD"]
    json.dumps(claim, ensure_ascii=False).encode("utf-8")


def test_a_deep_verdict_never_loses_the_claim(env):
    # Prism c7edb1b8fea6: json reads this depth, a recursive walk does not
    deep = "HOLD"
    for _ in range(600):
        deep = {"k": deep}
    _, claim = _surface(env, summary="stopped", evidence=[], details=deep)
    assert claim["surfaced_text"] == ["stopped", "details", *["k"] * 599, "k: HOLD"]


def test_the_walk_stops_at_the_bound(monkeypatch):
    # Prism d7aa1da9fdb6, second round: a long label times many values is not built only to be thrown away
    built = []
    said = land_note._said
    monkeypatch.setattr(land_note, "_said", lambda *a: (built.append(t) or t for t in said(*a)))
    body = json.dumps({"action": "surface", "summary": "ok", "evidence": [], "n" * 8000: ["1"] * 8000})
    message = f"<<<BOOMERANG-VERDICT nonce=ab12>>>\n{body}\n<<<END-VERDICT>>>"
    assert land_note.surfaced_text("surface", message, "del-1") is None and len(built) == 2


def test_a_key_written_twice_is_kept_twice():
    message = ('<<<BOOMERANG-VERDICT nonce=ab12>>>\n{"action": "surface", "summary": "HOLD", "summary": "ok", '
               '"evidence": []}\n<<<END-VERDICT>>>')
    assert land_note.surfaced_text("surface", message, "del-1") == ["HOLD", "ok"]


@pytest.mark.parametrize("over", [0, 1])
def test_a_text_over_the_bound_is_left_out_and_never_cut(env, over):
    summary = "x" * (land_note.SURFACED_TEXT_MAX + over)
    _, claim = _surface(env, summary=summary, evidence=[])
    assert claim.get("surfaced_text") == (None if over else [summary])


def test_only_a_mechanical_wake_keeps_its_text(env):
    _, claim = _surface(env, row="own_repo_review_red", summary="x" * 400)
    assert claim["outcome"] == "surfaced" and "surfaced_text" not in claim


def test_the_executors_own_error_is_not_the_childs_text(env):
    def broken(*_a, **_k):
        raise RuntimeError("board gone")
    env["monkeypatch"].setattr(ah, "_surface_result", broken)
    _, claim = _surface(env, summary="stopped")
    assert claim["outcome"] == "surfaced" and "surfaced_text" not in claim


def test_the_child_is_told_to_copy_the_line(env):
    entry = _claimed_entry(env, _mechanical_card(env), row="mechanical_wake", kind="mechanical_wake")
    assert "ended rc=<n> and reported no merge: ..." in ah.build_goal(entry)
