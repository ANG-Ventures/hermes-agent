"""t_d3089ea9: a boomerang child's verdict comment refused by the ruling-citation lint is retried once with the
refusal given back to the child; refused again, the child's text goes to the card as an attachment and the home
gets one turn. Never a warning line in the owner's chat (t_10fab5d3, 2026-12-13 21:19: the card completed, the
read was dropped, the owner got ``⚠️ boomerang-wake failed ... write refused``).

The lint is a stand-in checker at the fleet-root path ``hermes_cli.kanban_ruling_citation`` loads, so the real
write path (kanban_db._validate_comment_args) refuses the comment exactly as on the Studio.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from gateway import kanban_boomerang_wake as ah
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_ruling_citation as krc
from tests.gateway.test_kanban_boomerang_wake_dispatch import (  # noqa: F401 -- env is a fixture
    _REAL_RUN_ENTRY, _card, _claimed_entry, _human_handback, _raw_event, _resolved, _verdict, _worker_close, env)

# The refusal text in hermes-home scripts/lints/ruling-citation-lint.py ``refusal`` (one claim pattern is enough).
_CHECKER = r'''
import re
FIX = "add the message id (17-20 digits), a message link or a mem0 id on that line or the next, or say 'Apollo's call' instead"
def direct_citation(text):
    return bool(re.search(r"(?<!\d)\d{17,20}(?!\d)", text))
def check_fields(fields, comment_cites=None):
    for name, text in fields:
        m = re.search(r"\bace's call\b", text or "", re.I)
        if m and not direct_citation(text):
            return (f'BLOCKED by ruling-citation: "{m.group(0)}" in the card {name} has no citation; {FIX}. '
                    "(Ace 2026-11-07, Discord msg 1568681380928295105; kill switch RULING_CITATION_LINT=0)")
    return None
'''

BAD = "Design note delivered; it asks for a venue decision that is Ace's call."
GOOD = "Design note delivered; it asks for a venue decision, which goes to the owner."


@pytest.fixture
def lint(env, tmp_path):
    root = tmp_path / "fleet"
    (root / "scripts" / "lints").mkdir(parents=True)
    (root / "scripts" / "lints" / "ruling-citation-lint.py").write_text(_CHECKER, encoding="utf-8")
    env["monkeypatch"].setattr(krc, "_fleet_root", lambda: root)
    env["monkeypatch"].delenv("RULING_CITATION_LINT", raising=False)
    return root


def _run_children(env, entry, finals):
    """The real run_entry; each child run returns the next final message. Returns the goals the children got."""
    goals: list = []

    def child(parent, goal, mode):
        goals.append(goal)
        return "completed", finals[len(goals) - 1]

    env["monkeypatch"].setattr(ah, "parent_resolver", lambda *_a, **_k: _resolved())
    env["monkeypatch"].setattr(ah, "run_child", child)
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    return goals


def _receipts(tid) -> list:
    with kb.connect_closing() as conn:
        return [e for e in kb.list_events(conn, tid) if e.kind == ah.RECEIPT_KIND]


def _warnings(env) -> list:
    return [s for s in env["adapter"].sent if "⚠️" in s or s.startswith("boomerang-wake ")]


def test_refused_comment_is_retried_once_and_the_corrected_comment_lands(env, lint):
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    goals = _run_children(env, entry, [_verdict(entry, "complete", summary=BAD),
                                       _verdict(entry, "complete", summary=GOOD)])
    assert len(goals) == 2                                       # one retry, no more
    assert "BLOCKED by ruling-citation" in goals[1] and "Ace's call" in goals[1]   # the refusal, back to the child
    assert "BLOCKED by ruling-citation" not in goals[0]
    with kb.connect_closing() as conn:
        bodies = [c.body for c in kb.list_comments(conn, tid)]
    assert any(b.startswith(f"{ah.MARKER} complete: {GOOD}") for b in bodies), bodies   # the child's own words
    assert not any("Ace's call" in b for b in bodies)
    assert len(_receipts(tid)) == 1
    assert _warnings(env) == []                                  # no owner-chat line


def test_refused_twice_stores_the_read_as_an_attachment_and_wakes_the_home(env, lint):
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    first = "Read: the note is fine.\n" + _verdict(entry, "complete", summary=BAD)
    second = "Read again: still fine.\n" + _verdict(entry, "complete", summary=BAD + " Again.")
    goals = _run_children(env, entry, [first, second])
    assert len(goals) == 2
    assert _receipts(tid) == []                                  # the verdict was not applied
    with kb.connect_closing() as conn:
        atts = kb.list_attachments(conn, tid)
        assert [a.filename for a in atts] == [f"boomerang-read-{entry['delegation_id']}.md"]
        stored = open(atts[0].stored_path, encoding="utf-8").read()
    assert "Read: the note is fine." in stored and "Read again: still fine." in stored   # verbatim, both attempts
    assert stored.count("BLOCKED by ruling-citation") >= 2
    turns = env["adapter"].handled
    assert len(turns) == 1 and atts[0].filename in turns[0].text and f"Task {tid} wake" in turns[0].text
    assert env["adapter"].sent == [] and _warnings(env) == []    # no line in the owner's chat
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["state"] == ah.STATE_TERMINAL and claim["outcome"] == "surfaced"


def test_retry_without_a_verdict_keeps_both_reads(env, lint):
    """Prism 5b4459d62a74: a completed retry with no verdict block goes to the attachment, not _fail."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    first = "Read: the note is fine.\n" + _verdict(entry, "complete", summary=BAD)
    second = "Read: the note is fine, but the venue still needs a decision."
    goals = _run_children(env, entry, [first, second])
    assert len(goals) == 2
    assert _receipts(tid) == []
    with kb.connect_closing() as conn:
        atts = kb.list_attachments(conn, tid)
        assert [a.filename for a in atts] == [f"boomerang-read-{entry['delegation_id']}.md"]
        stored = open(atts[0].stored_path, encoding="utf-8").read()
    assert "Read: the note is fine." in stored and second in stored and "no verdict block" in stored
    turns = env["adapter"].handled
    assert len(turns) == 1 and atts[0].filename in turns[0].text
    assert env["adapter"].sent == [] and _warnings(env) == []
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["state"] == ah.STATE_TERMINAL and claim["outcome"] == "surfaced"


@pytest.mark.parametrize("bad", [{"action": []}, {"action": {}}, {"action": "request_changes", "findings": 5}])
def test_retry_with_a_malformed_verdict_keeps_both_reads(env, lint, bad):
    """Prism 5b4459d62a74 (round 2): a valid-nonce block whose action is not a string (or whose findings are not a
    list) is an unparseable verdict, not an executor error surfaced without either read."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    first = "Read: the note is fine.\n" + _verdict(entry, "complete", summary=BAD)
    second = (f"Read again: fine.\n<<<BOOMERANG-VERDICT nonce={entry['verdict_nonce']}>>>\n"
              f"{json.dumps(bad)}\n<<<END-VERDICT>>>")
    goals = _run_children(env, entry, [first, second])
    assert len(goals) == 2
    assert _receipts(tid) == []
    with kb.connect_closing() as conn:
        atts = kb.list_attachments(conn, tid)
        assert [a.filename for a in atts] == [f"boomerang-read-{entry['delegation_id']}.md"]
        stored = open(atts[0].stored_path, encoding="utf-8").read()
    assert "Read: the note is fine." in stored and "Read again: fine." in stored and "verdict not applied: " in stored
    assert len(env["adapter"].handled) == 1
    assert env["adapter"].sent == [] and _warnings(env) == []


def test_retry_whose_apply_raises_keeps_both_reads_and_says_outcome_unknown(env, lint):
    """Operator note (Apollo, round 2): the retry's valid verdict raises while being applied (board locked). The
    executor's surface carries ``degraded``; it must reach the attachment path, worded as outcome unknown."""
    import sqlite3

    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    real_connect, real_exec, calls = kb.connect, ah._execute_verdict, []

    def exec_once_locked(*a, **k):
        calls.append(1)
        if len(calls) != 2:
            return real_exec(*a, **k)

        def locked(*_a, **_k):
            raise sqlite3.OperationalError("database is locked")
        env["monkeypatch"].setattr(kb, "connect", locked)
        try:
            return real_exec(*a, **k)
        finally:
            env["monkeypatch"].setattr(kb, "connect", real_connect)

    env["monkeypatch"].setattr(ah, "_execute_verdict", exec_once_locked)
    first = "Read: the note is fine.\n" + _verdict(entry, "complete", summary=BAD)
    second = "Read again: fine.\n" + _verdict(entry, "complete", summary=GOOD)
    goals = _run_children(env, entry, [first, second])
    assert len(goals) == 2 and len(calls) == 2
    with kb.connect_closing() as conn:
        atts = kb.list_attachments(conn, tid)
        assert [a.filename for a in atts] == [f"boomerang-read-{entry['delegation_id']}.md"]
        stored = open(atts[0].stored_path, encoding="utf-8").read()
    assert "Read: the note is fine." in stored and "Read again: fine." in stored
    assert "outcome is unknown" in stored and "database is locked" in stored
    turns = env["adapter"].handled
    assert len(turns) == 1 and atts[0].filename in turns[0].text
    assert "UNKNOWN" in turns[0].text and "NOT applied" not in turns[0].text
    assert env["adapter"].sent == [] and _warnings(env) == []


def test_retry_whose_action_commits_but_comment_fails_says_applied(env, lint):
    """Prism 2dd72dddc381: the retry's action and receipt commit, then its card comment raises (board locked).
    The attachment and the home turn say the verdict WAS applied and only the comment failed, never NOT applied."""
    import sqlite3

    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    real_add = kb.add_comment

    def add_comment(conn, task_id, author, body, *a, **k):
        if str(body).startswith(f"{ah.MARKER} complete:"):
            raise sqlite3.OperationalError("database is locked")
        return real_add(conn, task_id, author, body, *a, **k)

    env["monkeypatch"].setattr(kb, "add_comment", add_comment)
    first = "Read: the note is fine.\n" + _verdict(entry, "complete", summary=BAD)
    second = "Read again: fine.\n" + _verdict(entry, "complete", summary=GOOD)
    goals = _run_children(env, entry, [first, second])
    assert len(goals) == 2
    assert len(_receipts(tid)) == 1                              # the action committed
    with kb.connect_closing() as conn:
        atts = kb.list_attachments(conn, tid)
        assert [a.filename for a in atts] == [f"boomerang-read-{entry['delegation_id']}.md"]
        stored = open(atts[0].stored_path, encoding="utf-8").read()
    assert "Read: the note is fine." in stored and "Read again: fine." in stored
    assert "was applied" in stored and "database is locked" in stored and "not applied" not in stored
    turns = env["adapter"].handled
    assert len(turns) == 1 and atts[0].filename in turns[0].text
    assert "APPLIED" in turns[0].text and "NOT applied" not in turns[0].text
    assert env["adapter"].sent == [] and _warnings(env) == []


def test_retry_that_chooses_surface_passes_through(env, lint):
    """A surface the retried child chose itself is its read; it takes the ordinary surface path, no attachment."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    first = _verdict(entry, "complete", summary=BAD)
    second = _verdict(entry, "surface", summary="The venue decision goes to the owner.")
    goals = _run_children(env, entry, [first, second])
    assert len(goals) == 2
    with kb.connect_closing() as conn:
        assert kb.list_attachments(conn, tid) == []
    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert claim["state"] == ah.STATE_TERMINAL and "ruling-citation" not in str(claim.get("reason") or "")


def test_clean_comment_runs_the_child_once(env, lint):
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    goals = _run_children(env, entry, [_verdict(entry, "complete", summary=GOOD)])
    assert len(goals) == 1 and len(_receipts(tid)) == 1 and _warnings(env) == []


def _run_override(env, entry, outcomes):
    """The real run_entry and the real _run_child_delegate under a wake-model override. ``outcomes``: one
    ``(status, final)`` per child run, in order. Returns ``[(route model or None, mode), ...]`` per child run."""
    runs: list = []

    def once(parent, goal, mode, route):
        runs.append(((route or {}).get("model"), mode))
        return outcomes[len(runs) - 1]

    env["monkeypatch"].setattr(ah, "parent_resolver", lambda *_a, **_k: _resolved())
    env["monkeypatch"].setattr(ah, "_wake_route", lambda *_a, **_k: {"provider": "p", "model": "m-override",
                                                                   "label": "m-override"})
    env["monkeypatch"].setattr(ah, "run_child", ah._run_child_delegate)
    env["monkeypatch"].setattr(ah, "_run_child_once", once)
    asyncio.run(_REAL_RUN_ENTRY(env["runner"], entry, ah.BoomerangWakeState()))
    return runs


def test_retry_under_an_override_is_one_child_on_the_override(env, lint):
    """Prism 404f87be6e1b: the override child gave the refused verdict; its retry fails. That is ONE retry child,
    not a second run on the parent: the reads go to the attachment."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    first = "Read: the note is fine.\n" + _verdict(entry, "complete", summary=BAD)
    runs = _run_override(env, entry, [("completed", first), ("failed", "provider 529"),
                                      ("completed", _verdict(entry, "complete", summary=GOOD))])
    assert runs == [("m-override", "fresh"), ("m-override", "fresh")]
    assert _receipts(tid) == []
    with kb.connect_closing() as conn:
        assert [a.filename for a in kb.list_attachments(conn, tid)] == [f"boomerang-read-{entry['delegation_id']}.md"]
    assert env["adapter"].sent == [] and _warnings(env) == []


def test_retry_after_an_override_fell_back_runs_once_on_the_parent(env, lint):
    """Prism 404f87be6e1b: the override failed and the parent gave the refused verdict. The retry runs once, on the
    parent's route, never the failed override again and then the parent."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    runs = _run_override(env, entry, [("failed", "provider 529"),
                                      ("completed", _verdict(entry, "complete", summary=BAD)),
                                      ("completed", _verdict(entry, "complete", summary=GOOD)),
                                      ("completed", _verdict(entry, "complete", summary=GOOD))])
    assert runs == [("m-override", "fresh"), (None, "fork"), (None, "fork")]
    assert len(_receipts(tid)) == 1 and _warnings(env) == []


def test_timeout_cancel_during_the_attachment_store_is_not_overwritten(env, lint):
    """Prism d68fef839da8: the reconcile's timeout cancel lands while the read is stored. The cancel keeps the
    claim (its _lost re-surface is the one handback); the retry's terminal write does not overwrite it."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)
    real_store = ah._store_read_attachment

    def store_then_cancel(live, text):
        out = real_store(live, text)
        ah.BoomerangWakeState().update_claim(entry["key"], state=ah.STATE_CANCELLED)   # reconcile, past budget
        return out

    env["monkeypatch"].setattr(ah, "_store_read_attachment", store_then_cancel)
    goals = _run_children(env, entry, [_verdict(entry, "complete", summary=BAD),
                                       _verdict(entry, "complete", summary=BAD + " Again.")])
    assert len(goals) == 2
    state = ah.BoomerangWakeState()
    assert state.get_claim(entry["key"])["state"] == ah.STATE_CANCELLED
    assert env["adapter"].handled == []                          # the read turn yields to the cancel
    with kb.connect_closing() as conn:                           # the read itself is still on the card
        assert [a.filename for a in kb.list_attachments(conn, tid)] == [f"boomerang-read-{entry['delegation_id']}.md"]
    # _cancel_then_resurface's close: exactly one handback reaches the home (the timeout re-surface).
    asyncio.run(ah._lost(env["runner"], dict(state.get_claim(entry["key"])), "timeout", state))
    claim = state.get_claim(entry["key"])
    assert claim["state"] == ah.STATE_TERMINAL and claim["outcome"] == "lost"
    assert len(env["adapter"].handled) == 1


def test_cancel_wins_and_attachment_store_fails_logs_the_loss(env, lint, caplog):
    """Prism ceb1520d3ae8, by design (operator ruling): the attachment store raises and the timeout cancel lands
    during it. The read is accepted as lost: one warning, no file, the claim stays cancelled, no turn is added."""
    tid = _card(env)
    _worker_close(tid)
    entry = _claimed_entry(env, tid)

    def cancel_then_fail(live, text):
        ah.BoomerangWakeState().update_claim(entry["key"], state=ah.STATE_CANCELLED)   # reconcile, past budget
        raise PermissionError("store refused")

    env["monkeypatch"].setattr(ah, "_store_read_attachment", cancel_then_fail)
    _run_children(env, entry, [_verdict(entry, "complete", summary=BAD),
                               "Second read.\n" + _verdict(entry, "complete", summary=BAD + " Again.")])
    state = ah.BoomerangWakeState()
    assert state.get_claim(entry["key"])["state"] == ah.STATE_CANCELLED
    assert env["adapter"].handled == []
    assert not list(state.path.parent.glob("boomerang-read-*"))
    lost = [r.getMessage() for r in caplog.records if "read lost" in r.getMessage()]
    assert len(lost) == 1 and tid in lost[0] and entry["delegation_id"] in lost[0]
    asyncio.run(ah._lost(env["runner"], dict(state.get_claim(entry["key"])), "timeout", state))
    assert len(env["adapter"].handled) == 1


@pytest.mark.parametrize("refused", ["by_the_lint", "once"])
def test_a_refused_why_waits_comment_leaves_its_fields_on_the_receipt_and_the_handback(env, lint, refused):
    """t_836e46bb: the receipt commits, so the wake ends handled; the comment was the only carrier of the fields."""
    tid = _card(env)
    _human_handback(tid, 3520)
    _raw_event(tid, "review_deadman", {})
    entry = _claimed_entry(env, tid, row="review_deadman", kind="review_deadman")
    flips = "the merge, which is Ace's call" if refused == "by_the_lint" else "lint is green"
    fields = f"PR: open, red on lint; last operator action: none; flips when: {flips}"
    add, failed = kb.add_comment, []

    def busy_once(*args, **kwargs):
        if not failed:
            failed.append(args)
            raise sqlite3.OperationalError("database is locked")
        return add(*args, **kwargs)

    if refused == "once":
        env["monkeypatch"].setattr(kb, "add_comment", busy_once)
    _run_children(env, entry, [_verdict(entry, "comment_why_waits", summary="the finding", why_waits={
        "pr_state": "open, red on lint", "last_operator_action": "none", "flips_when": flips})])

    claim = ah.BoomerangWakeState().get_claim(entry["key"])
    assert (claim["state"], claim["outcome"]) == (ah.STATE_TERMINAL, "comment_why_waits")
    with kb.connect_closing() as conn:
        (receipt,) = [e.payload for e in kb.list_events(conn, tid) if e.kind == ah.RECEIPT_KIND]
        (comment,) = [c.body for c in kb.list_comments(conn, tid) if c.author == ah.AUTHOR]
    assert receipt["comment_failed"] and receipt["why_waits"] == fields
    assert env["adapter"].sent == [f"boomerang handled {tid} (review_deadman): the finding ({fields})"]
    # The lint refuses the fields in any comment: the card then keeps the summary alone, as before.
    said = "the finding" if refused == "by_the_lint" else f"the finding ({fields})"
    assert comment == f"boomerang: review_deadman {said} (delegation {entry['delegation_id']})"
