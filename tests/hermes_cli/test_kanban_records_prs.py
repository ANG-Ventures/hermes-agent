"""``card_prs`` (ontology D1, slice A1): which writes give a card a PR row, and what the reads answer."""
from __future__ import annotations

import argparse
import json
import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_linear_transport as wire
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_identity as ident
from hermes_cli import kanban_linear_in as lin
from hermes_cli import kanban_linear_intake as intake
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_records as kr
from hermes_cli import kanban_records_prs as krp

REPO = "ANG-Ventures/hermes-home"
OWN, MENTION = f"{REPO}#11", f"{REPO}#12"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, prs="shadow")
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def _rows(conn):
    return [tuple(r) for r in conn.execute("SELECT task_id, repo, number, role, source, end_reason FROM card_prs "
                                           "ORDER BY id")]


def _row(tid, number, role="implements", source="handback", end=None):
    return (tid, REPO.lower(), number, role, source, end)


def _conflicts(conn, tid):
    return [e.payload for e in kb.list_events(conn, tid) if e.kind == "card_pr_conflict"]


def _card(conn, title="t"):
    tid = kb.create_task(conn, title=title, assignee="worker")
    assert kb.claim_task(conn, tid)
    return tid


def _handback(conn, tid, door="complete", pr=OWN):
    summary = f"done, see also {MENTION}"
    if door == "complete":
        assert kb.complete_task(conn, tid, summary=summary, metadata={"pr_url": pr}, force=True)
    else:
        assert kb.request_review(conn, tid, summary=summary, metadata={"pr_url": pr}, reviewer="human", force=True)


def _approve(pr):
    return "review_coverage: " + json.dumps({"verdict": "approve", "head_sha": "a" * 40, "pr": pr})


def _cli(*argv):
    parser = kc.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    return kc.kanban_command(parser.parse_args(list(argv)))


def _operator(monkeypatch, proven=True):
    monkeypatch.setattr(ident, "is_operator_label", lambda name: True)
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: proven)


# --- hand-back ------------------------------------------------------------------------------------

@pytest.mark.parametrize("door", ["complete", "request_review"])
def test_a_handback_records_its_own_pr_and_not_the_one_in_prose(conn, door):
    tid = _card(conn)
    _handback(conn, tid, door)
    assert _rows(conn) == [_row(tid, 11)]
    run_id = conn.execute("SELECT run_id FROM card_prs").fetchone()[0]
    assert "11" in str(kb.list_runs(conn, tid)[-1].metadata) and kb.list_runs(conn, tid)[-1].id == run_id


def test_a_second_claimant_works_on_the_pr_and_the_conflict_is_an_event_once(conn):
    first, second = _card(conn, "a"), _card(conn, "b")
    _handback(conn, first)
    _handback(conn, second, "request_review")
    assert kb.complete_task(conn, second, summary="approved", metadata={"pr_url": OWN}, force=True)
    assert _rows(conn) == [_row(first, 11), _row(second, 11, "works_on")]
    assert [(p["pr"], p["held_by"]) for p in _conflicts(conn, second)] == [(OWN.lower(), first)]
    assert _conflicts(conn, first) == []


def test_off_writes_nothing(home, conn, capsys):
    rec.switch(home, prs="off")
    tid = _card(conn)
    kb.add_comment(conn, tid, "worker", _approve(MENTION))
    _handback(conn, tid)
    assert _cli("records", "pr-opened", REPO, "11", "--head-ref", f"w/{tid}-x") == 0
    assert _cli("records", "pr-link", tid, OWN, "--role", "implements") == 1
    assert _rows(conn) == [] and "records.prs is off" in capsys.readouterr().err


def test_a_failing_writer_keeps_the_board_write_in_shadow_and_fails_it_in_on(home, conn, monkeypatch, caplog):
    def half_then_fail(conn, task_id, ref, **kw):
        conn.execute("INSERT INTO card_prs (task_id, repo, number, role, source, created_at) "
                     "VALUES (?, 'x/y', 1, 'r', 's', 1)", (task_id,))
        raise sqlite3.OperationalError("boom")
    monkeypatch.setattr(krp, "_link", half_then_fail)
    a, b = _card(conn, "a"), _card(conn, "b")
    _handback(conn, a)
    assert kb.get_task(conn, a).status == "done" and _rows(conn) == []
    assert [r.message for r in caplog.records if "failed in shadow" in r.message]
    rec.switch(home, prs="on")
    with pytest.raises(sqlite3.OperationalError):
        _handback(conn, b)
    assert kb.get_task(conn, b).status == "running" and _rows(conn) == []


def test_a_park_on_a_successor_ends_the_closed_pr_s_row(conn):
    from hermes_cli import kanban_superseded_open as so

    tid = _card(conn)
    _handback(conn, tid, "request_review")
    assert so.park(conn, tid, [{"closed": OWN, "successor": MENTION, "token": "CLOSED: SUPERSEDED-BY #12"}],
                   force=True, own_prs=[OWN])
    assert _rows(conn) == [_row(tid, 11, end="superseded"), _row(tid, 12)]


# --- comments -------------------------------------------------------------------------------------

def test_an_approval_of_an_unrecorded_pr_makes_the_card_work_on_it(conn):
    a, b = _card(conn, "a"), _card(conn, "b")
    kb.add_comment(conn, a, "worker", _approve(OWN))
    kb.add_comment(conn, b, "worker", _approve(OWN))   # recorded by now
    assert _rows(conn) == [_row(a, 11, "works_on", "stamp")]
    _handback(conn, b)                                 # works_on does not hold the PR against its implementer
    assert _rows(conn)[1:] == [_row(b, 11)] and _conflicts(conn, b) == []


@pytest.mark.parametrize("body", [
    f"approved, see {OWN}", "> " + _approve(OWN), "```\n" + _approve(OWN) + "\n```", "    " + _approve(OWN),
    _approve(OWN).replace('"approve"', '"changes_requested"'), _approve("NousResearch/hermes#11"),
    "review_coverage: {broken", "review_coverage: [1]"])
def test_a_comment_that_approves_no_fleet_pr_writes_no_row(conn, body, caplog):
    kb.add_comment(conn, _card(conn), "worker", body)
    assert _rows(conn) == [] and "failed in shadow" not in caplog.text


def test_every_insert_that_can_carry_an_approval_records_it(conn):
    a, b = _card(conn, "a"), kb.create_task(conn, title="b", triage=True)
    with kb.write_txn(conn):
        kb._insert_comment(conn, a, "worker", _approve(OWN), 1)
    ok, why = kb.triage_resolve_task(conn, b, to="todo", reason="ok\n" + _approve(MENTION), actor="worker")
    assert ok, why
    assert _rows(conn) == [_row(a, 11, "works_on", "stamp"), _row(b, 12, "works_on", "stamp")]


def test_the_send_back_s_own_coverage_comment_reaches_the_writer(conn, monkeypatch):
    """``request_changes`` stores its record with a raw insert."""
    seen = []
    monkeypatch.setattr(krp, "record_comment", lambda conn, tid, body, *, run_id: seen.append((tid, body, run_id)))
    tid = _card(conn)
    _handback(conn, tid, "request_review")
    seen.clear()
    record = {"lenses": dict.fromkeys(("contract", "execution", "mutation"), "done"), "findings": 1,
              "items": ["one finding"], "review_minutes": 1, "batch_id": "n/a: one reader", "head_sha": "a" * 40}
    ok, why = kb.request_changes(conn, tid, reason="fix x", claimer="reviewer", coverage=json.dumps(record))
    assert ok, why
    stored = [(tid, c.body, c.run_id) for c in kb.list_comments(conn, tid) if c.body.startswith("review_coverage:")]
    assert stored and stored[0] in seen


def test_the_close_on_probe_s_tentative_comment_writes_no_row(conn):
    """``_restates`` inserts the comment under a savepoint, judges it and rolls it back."""
    import re

    from hermes_cli import kanban_close_on_guard as guard

    tid = _card(conn)
    body = "review_coverage: " + json.dumps({"verdict": "approve", "pr": OWN, "close_on": "g"})
    seen = []

    def latest(c, task_id, **kw):
        seen.append(len(kb.list_comments(c, task_id)))
        return {"raw": "g"}
    authors = argparse.Namespace(is_machine=lambda a: False)
    with kb.write_txn(conn):
        assert guard._restates(conn, tid, "g", latest, authors, lambda a, b: True,
                               re.compile(r"^close-on:(?P<gate>.*)$", re.M), body, "apollo", 1)
    assert seen == [1] and kb.list_comments(conn, tid) == [] and _rows(conn) == []


# --- verbs ----------------------------------------------------------------------------------------

def test_pr_opened_links_the_card_its_branch_names(conn, capsys):
    tid = _card(conn)
    for _ in range(2):
        assert _cli("records", "pr-opened", REPO, "11", "--head-ref", f"daedalus/{tid}-topic") == 0
    assert _rows(conn) == [_row(tid, 11, source="opened")]
    for ref in ("feature/x", f"daedalus/fix-{tid}", f"{tid}/topic"):
        assert _cli("records", "pr-opened", REPO, "12", "--head-ref", ref) == 0
    assert len(_rows(conn)) == 1
    assert _cli("records", "pr-opened", REPO, "12", "--head-ref", "w/t_00000000-x") != 0   # a card on no board
    _handback(conn, tid)
    assert _rows(conn) == [_row(tid, 11, source="opened")]


def test_only_an_operator_takes_a_pr_or_declares_a_base(conn, monkeypatch, capsys):
    a, b = _card(conn, "a"), _card(conn, "b")
    _handback(conn, a)
    link = ("records", "pr-link", b, OWN, "--role", "implements")
    _operator(monkeypatch, proven=False)
    assert _cli(*link) == 0
    assert _rows(conn) == [_row(a, 11), _row(b, 11, "works_on", "verb")]
    assert _cli("records", "pr-link", b, OWN, "--role", "works_on", "--base", "release") != 0
    assert _cli("records", "pr-link", a, OWN, "--role", "works_on") != 0
    _operator(monkeypatch)
    assert _cli(*link, "--base", "release") == 0
    assert _rows(conn) == [_row(a, 11, end="reassigned"), _row(b, 11, source="verb")]
    assert conn.execute("SELECT base_ref FROM card_prs WHERE task_id = ?", (b,)).fetchone()[0] == "release"
    last = [e.payload for e in kb.list_events(conn, b) if e.kind == "card_pr_linked"][-1]
    assert (last["proof"], last["taken_from"], last["base_ref"]) == ("operator", a, "release")
    assert _cli("records", "pr-link", b, OWN, "--role", "works_on") == 0
    assert _rows(conn)[1] == _row(b, 11, "works_on", "verb")


# --- reads ----------------------------------------------------------------------------------------

def test_reads_cover_every_board_and_two_implementers_raise(conn):
    a = _card(conn)
    _handback(conn, a)
    assert krp.implementer_card(REPO, 11).task_id == a and krp.implementer_card(REPO, 12) is None
    kb.create_board("other")
    with kb.connect_closing(board="other") as other:
        b = kb.create_task(other, title="b", assignee="worker", board="other")
        assert kb.claim_task(other, b)
        _handback(other, b)
    assert [(c.task_id, c.board) for c in krp.cards_for_pr(REPO.upper(), 11)] == [(a, "default"), (b, "other")]
    assert [c.number for c in krp.prs_for_card(b)] == [11]
    with pytest.raises(krp.AmbiguousOwner) as both:
        krp.implementer_card(REPO, 11)
    assert {c.task_id for c in both.value.cards} == {a, b}


def test_a_board_that_cannot_answer_raises(home, conn):
    _card(conn)
    kb.create_board("other")
    db = kb.kanban_db_path(board="other")
    with kb.connect_closing(board="other") as other:
        kb.create_task(other, title="b", board="other")
    rec.make_legacy(db)
    with pytest.raises(kr.RecordsAbsent):
        krp.prs_for_card("t_00000000")
    db.write_bytes(b"not a database" * 100)
    with pytest.raises(kr.RecordsUnreadable):
        krp.cards_for_pr(REPO, 11)


# --- Linear ---------------------------------------------------------------------------------------

def _facts(conn):
    return [tuple(r) for r in conn.execute("SELECT repo, number, role, source, run_id, end_reason FROM card_prs")]


def _linear(home, name, fake):
    kb.init_db(home / name)
    conn = kb.connect(home / name)
    transport = wire._transport(conn, fake)
    e = cap.enrollment(conn)
    linear = intake.Enrollment(wire.NS, wire.ORG, wire.TEAM)
    return conn, transport, lin.InEnrollment(e.namespace, e.enrollment_id, linear)


def _poll_all(conn, enr, transport):
    lin.rebuild(conn, enr, transport)
    (card,) = kb.list_tasks(conn)
    return card.id


def test_linear_rebuild_gives_back_a_person_s_approval_row(home, monkeypatch):
    """A comment a person wrote in Linear has its source there: the polled and the rebuilt board hold the same row."""
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    a, transport, enr = _linear(home, "a.db", fake)
    tid = kb.create_task(a, title="alpha card", body="synthetic fixture note")
    assert lo.flush(a, tid, transport).status == lo.CONFIRMED
    fake.person_comment(wire._rid(a, "card", tid), "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", _approve(OWN))
    lin.poll(a, enr, transport)
    b, transport, enr = _linear(home, "b.db", fake)
    _poll_all(b, enr, transport)
    assert _facts(a) == _facts(b) == [(REPO.lower(), 11, "works_on", "stamp", None, None)]


def test_linear_rebuild_lacks_the_rows_with_no_source_there(home, monkeypatch):
    """Runs, verbs and this app's own comments are not in Linear: their rows exist on the local board only."""
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    a, transport, _enr = _linear(home, "a.db", fake)
    tid = _card(a, "alpha card")
    kb.add_comment(a, tid, "lane-a", _approve(MENTION))
    with kb.write_txn(a):
        krp._link(a, tid, krp._one_ref(f"{REPO}#13"), role="implements", source="opened")
    _handback(a, tid)
    lo.flush(a, tid, transport)
    fake.person_edit(wire._rid(a, "card", tid))
    b, transport, enr = _linear(home, "b.db", fake)
    _poll_all(b, enr, transport)
    assert {f[3] for f in _facts(a)} == {"stamp", "opened", "handback"} and _facts(b) == []
