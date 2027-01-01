"""``card_prs`` (ontology D1, slice A1): which writes give a card a PR row, and what the reads answer."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli import test_kanban_linear_transport as wire
from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_identity as ident
from hermes_cli import kanban_journal as journal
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


def test_an_older_build_with_the_switch_off_writes_nothing(home, conn, capsys):
    rec.switch(home, prs="off")
    with rec.older_writers():
        tid = _card(conn)
        kb.add_comment(conn, tid, "worker", _approve(MENTION))
        _handback(conn, tid)
        assert _cli("records", "pr-opened", REPO, "11", "--head-ref", f"w/{tid}-x") == 0
        assert _cli("records", "pr-link", tid, OWN, "--role", "implements") == 1
    assert _rows(conn) == [] and "records.prs is off" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_failing_writer_fails_the_board_write_whatever_the_switch_says(home, conn, monkeypatch, mode):
    def half_then_fail(conn, task_id, ref, **kw):
        conn.execute("INSERT INTO card_prs (task_id, repo, number, role, source, created_at) "
                     "VALUES (?, 'x/y', 1, 'r', 's', 1)", (task_id,))
        raise sqlite3.OperationalError("boom")
    rec.switch(home, prs=mode)
    tid = _card(conn)
    monkeypatch.setattr(krp, "_link", half_then_fail)
    with pytest.raises(sqlite3.OperationalError):
        _handback(conn, tid)
    assert kb.get_task(conn, tid).status == "running" and _rows(conn) == []
    with rec.older_writers(), contextlib.nullcontext() if mode != "on" else pytest.raises(sqlite3.OperationalError):
        _handback(conn, tid)
    assert kb.get_task(conn, tid).status == ("running" if mode == "on" else "done") and _rows(conn) == []


def _late(monkeypatch, act):
    """``act`` runs after the commit of the next board write and before its shadow rows, which a
    board only has while the break-glass is set."""
    rec.switch(kb.kanban_home(), prs="shadow", mandatory_writes="shadow")
    real = kr._own_transaction

    def late(*args):
        monkeypatch.setattr(kr, "_own_transaction", real)
        act()
        real(*args)
    monkeypatch.setattr(kr, "_own_transaction", late)


def test_a_shadow_row_that_fails_leaves_the_committed_board_write_and_one_warning(conn, monkeypatch, caplog):
    """The table refuses the row, after the caller's commit: another connection already sees the hand-back."""
    tid, seen = _card(conn), []
    conn.execute("CREATE TRIGGER no BEFORE INSERT ON card_prs BEGIN SELECT RAISE(ABORT, 'no'); END")

    def look():
        with kb.connect_closing() as other:
            seen.append((kb.get_task(other, tid).status, conn.in_transaction))
    _late(monkeypatch, look)
    _handback(conn, tid)
    assert seen == [("done", False)] and kb.get_task(conn, tid).status == "done" and _rows(conn) == []
    assert caplog.text.count("prs failed in shadow") == 1


def test_a_shadow_row_tells_the_handback_it_was_made_for(conn, monkeypatch):
    """Another process hands the card back again, with another PR, before the first row is written."""
    tid = _card(conn)

    def other_process():
        with kb.connect_closing() as other:
            other.execute("UPDATE task_runs SET metadata = ? WHERE task_id = ?", (json.dumps({"pr_url": MENTION}), tid))
            assert kb.claim_review_task(other, tid)
            _handback(other, tid, "request_review", pr=MENTION)
    run = kb.get_task(conn, tid).current_run_id
    _late(monkeypatch, other_process)
    _handback(conn, tid, "request_review")
    assert sorted(r[2:4] for r in _rows(conn)) == [(11, "implements"), (12, "implements")]
    assert conn.execute("SELECT run_id FROM card_prs WHERE number = 11").fetchone()[0] == run


def _send_back(conn, tid, **extra):
    record = {"lenses": dict.fromkeys(("contract", "execution", "mutation"), "done"), "findings": 1,
              "items": ["one finding"], "review_minutes": 1, "batch_id": "n/a: one reader", "head_sha": "a" * 40, **extra}
    return kb.request_changes(conn, tid, reason="fix x", claimer="reviewer", coverage=json.dumps(record))


@pytest.mark.parametrize("door", ["comment", "approve", "triage", "send_back", "complete", "request_review"])
def test_a_refused_record_leaves_no_line_in_the_recovery_journal(home, conn, monkeypatch, door):
    """The journal is not rolled back, and replay restores its lines: a refused write must not have reached it."""
    from hermes_cli import kanban_pr_acceptance_store as store

    def boom(*a, **kw):
        raise sqlite3.OperationalError("boom")
    tid = kb.create_task(conn, title="b", triage=True) if door == "triage" else _card(conn)
    if door in ("approve", "send_back"):
        assert kb.request_review(conn, tid, summary="ready", reviewer="human", force=True)
    if door == "approve":   # a reviewer's approval of a named head posts its own comment
        assert kb.claim_review_task(conn, tid)
    artifact = home / "report.txt"
    if door == "request_review":   # its ``attached`` event comes before the record
        workspace = kbw.resolve_workspace(kb.get_task(conn, tid))
        kbw.set_workspace_path(conn, tid, workspace)
        artifact = workspace / "report.txt"
        artifact.write_text("x", encoding="utf-8")
    if door == "complete":   # so does the acceptance receipt of a card with a PR contract
        monkeypatch.setattr(store, "prepare_acceptance", lambda *a, **kw: ("snapshot",))
        monkeypatch.setattr(store, "record_acceptance",
                            lambda conn, tid, _a: kb._append_event(conn, tid, "pr_acceptance", {"ok": True}) or True)
    said, was = kb.list_comments(conn, tid), kb.get_task(conn, tid).status
    monkeypatch.setattr(krp, "_link", boom)
    rec.switch(home, prs="on")
    before = list(journal.read_entries(None))
    assert before
    with pytest.raises(sqlite3.OperationalError):
        if door == "comment":
            kb.add_comment(conn, tid, "worker", _approve(OWN))
        elif door == "triage":
            kb.triage_resolve_task(conn, tid, to="todo", reason="ok\n" + _approve(OWN), actor="worker")
        elif door == "send_back":
            _send_back(conn, tid, verdict="approve", pr=OWN)
        elif door == "request_review":
            kb.request_review(conn, tid, summary="ok", metadata={"pr_url": OWN, "artifacts": [str(artifact)]},
                              reviewer="human", force=True)
        else:
            kb.complete_task(conn, tid, summary="ok", metadata={"pr_url": OWN, "head_sha": "a" * 40}, force=True)
    assert kb.list_comments(conn, tid) == said and _rows(conn) == [] and kb.get_task(conn, tid).status == was
    assert [e["kind"] for e in list(journal.read_entries(None))[len(before):]] == []


@pytest.mark.parametrize("mode", ["off", "on"])
def test_a_send_back_reaches_the_journal_whole_and_in_order(home, conn, mode):
    rec.switch(home, prs=mode)
    tid = _card(conn)
    assert kb.request_review(conn, tid, summary="ready", reviewer="human", force=True)
    before = len(list(journal.read_entries(None)))
    ok, why = _send_back(conn, tid)
    assert ok, why
    kinds = [e["kind"] for e in list(journal.read_entries(None))[before:]]
    assert [k for k in kinds if k != "comment_body"] == [e.kind for e in kb.list_events(conn, tid)][-len(kinds) + 1:]
    assert kinds[0] == "claimed" and kinds[-1] == "comment_body" and "changes_requested" in kinds


def test_a_send_back_inside_a_caller_s_transaction_keeps_the_journal_order(home, conn):
    rec.switch(home, prs="on")
    tid = _card(conn)
    assert kb.request_review(conn, tid, summary="ready", reviewer="human", force=True)
    before = len(list(journal.read_entries(None)))
    with kb.write_txn(conn):
        ok, why = kb.request_changes(conn, tid, reason="fix x", claimer="apollo", operator="apollo: wrong repo",
                                     nested=True)
        assert ok, why
        kb._append_event(conn, tid, "assigned", {"assignee": "worker"})
    kinds = [e["kind"] for e in list(journal.read_entries(None))[before:]]
    assert kinds == [e.kind for e in kb.list_events(conn, tid)][-len(kinds):] and kinds[0] == "claimed"


def test_a_park_on_a_successor_ends_the_closed_pr_s_row(conn):
    from hermes_cli import kanban_superseded_open as so

    tid = _card(conn)
    _handback(conn, tid, "request_review")
    assert so.park(conn, tid, [{"closed": OWN, "successor": MENTION, "token": "CLOSED: SUPERSEDED-BY #12"}],
                   force=True, own_prs=[OWN])
    assert _rows(conn) == [_row(tid, 11, end="superseded"), _row(tid, 12)]


@pytest.mark.parametrize("door", ["complete", "request_review"])
@pytest.mark.parametrize("had", [None, "stamp", "no run"])
def test_a_handback_between_a_commit_and_its_shadow_row_does_not_take_the_pr(conn, monkeypatch, door, had):
    """The card that handed the PR back first implements it, as with the switch on, whoever writes its row first."""
    first, second = _card(conn, "a"), _card(conn, "b")
    if had == "no run":
        second = kb.create_task(conn, title="b", assignee="worker")
    elif had:
        kb.add_comment(conn, first, "worker", _approve(OWN))

    def other_process():
        with kb.connect_closing() as other:
            _handback(other, second, door)
    _late(monkeypatch, other_process)
    _handback(conn, first, door)
    assert sorted(r[0:4:3] for r in _rows(conn)) == sorted([(first, "implements"), (second, "works_on")])
    assert [(p["pr"], p["held_by"]) for p in _conflicts(conn, second)] == [(OWN.lower(), first)]
    assert _conflicts(conn, first) == []


@pytest.mark.parametrize("seconds, holder", [(1, "first"), (0, "second")])
def test_a_branch_row_written_in_between_yields_only_when_it_is_surely_later(conn, monkeypatch, seconds, holder):
    first, second = _card(conn, "a"), _card(conn, "b")

    def opened():
        assert _cli("records", "pr-opened", REPO, "11", "--head-ref", f"w/{second}-x") == 0
        conn.execute("UPDATE card_prs SET created_at = created_at + ?", (seconds,))
    monkeypatch.setattr(krp.time, "time", lambda: 1_700_000_000.5)
    _late(monkeypatch, opened)
    _handback(conn, first)
    assert [r[0] for r in _rows(conn) if r[3] == "implements"] == [{"first": first, "second": second}[holder]]


def test_a_correction_made_in_between_stands(conn, monkeypatch):
    first, second = _card(conn, "a"), _card(conn, "b")
    _operator(monkeypatch)
    _late(monkeypatch, lambda: _cli("records", "pr-link", second, OWN, "--role", "implements"))
    _handback(conn, first)
    assert sorted(r[0:5:3] for r in _rows(conn)) == sorted([(first, "works_on"), (second, "implements")])


def test_a_card_corrected_to_works_on_takes_the_pr_from_nobody(conn, monkeypatch):
    first, second = _card(conn, "a"), _card(conn, "b")
    _operator(monkeypatch)
    assert _cli("records", "pr-link", first, OWN, "--role", "works_on") == 0

    def other_process():
        with kb.connect_closing() as other:
            _handback(other, second)
    _late(monkeypatch, other_process)
    _handback(conn, first)
    assert _rows(conn) == [_row(first, 11, "works_on", "verb"), _row(second, 11)]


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
    ok, why = _send_back(conn, tid)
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


def test_pr_opened_again_does_not_bring_back_a_pr_the_card_no_longer_has(conn, capsys):
    from hermes_cli import kanban_superseded_open as so

    tid = _card(conn)
    opened = ("records", "pr-opened", REPO, "11", "--head-ref", f"w/{tid}-x")
    assert _cli(*opened) == 0
    _handback(conn, tid, "request_review")
    assert so.park(conn, tid, [{"closed": OWN, "successor": MENTION, "token": "CLOSED: SUPERSEDED-BY #12"}],
                   force=True, own_prs=[OWN])
    before = _rows(conn)
    assert before[0] == _row(tid, 11, source="opened", end="superseded")
    assert _cli(*opened) == 0
    assert _rows(conn) == before and "already ended (superseded)" in capsys.readouterr().out


def test_pr_opened_does_not_bring_back_a_superseded_pr_that_never_had_a_row(home, conn, capsys):
    """The card was handed back before the switch was turned on: only its ``routed_pr_superseded`` event knows."""
    from hermes_cli import kanban_superseded_open as so

    rec.switch(home, prs="off")
    with rec.older_writers():
        tid = _card(conn)
        _handback(conn, tid, "request_review")
    rec.switch(home, prs="shadow")
    opened = ("records", "pr-opened", REPO, "11", "--head-ref", f"w/{tid}-x")
    assert so.park(conn, tid, [{"closed": OWN, "successor": MENTION, "token": "CLOSED: SUPERSEDED-BY #12"}],
                   force=True, own_prs=[OWN])
    assert _cli(*opened) == 0
    assert _rows(conn) == [_row(tid, 12)] and "already ended (superseded)" in capsys.readouterr().out
    assert so.park(conn, tid, [{"closed": MENTION, "successor": OWN, "token": "CLOSED: SUPERSEDED-BY #11"}],
                   force=True, own_prs=[MENTION])   # reopened: it is the card's PR again
    assert _cli(*opened) == 0
    assert _rows(conn) == [_row(tid, 12, end="superseded"), _row(tid, 11)]


def test_a_works_on_correction_of_a_works_on_row_holds_too(conn, monkeypatch):
    """The approval's row says ``works_on`` already; the correction still has to outlive the next hand-back."""
    tid = _card(conn)
    kb.add_comment(conn, tid, "worker", _approve(OWN))
    assert _rows(conn) == [_row(tid, 11, "works_on", "stamp")]
    _operator(monkeypatch)
    assert _cli("records", "pr-link", tid, OWN, "--role", "works_on") == 0
    assert _cli("records", "pr-opened", REPO, "11", "--head-ref", f"w/{tid}-x") == 0
    _handback(conn, tid)
    assert _rows(conn) == [_row(tid, 11, "works_on", "verb")]


def test_a_works_on_correction_outlives_pr_opened_and_a_handback(conn, monkeypatch):
    tid = _card(conn)
    _operator(monkeypatch)
    opened = ("records", "pr-opened", REPO, "11", "--head-ref", f"w/{tid}-x")
    assert _cli(*opened) == 0
    assert _cli("records", "pr-link", tid, OWN, "--role", "works_on") == 0
    assert _cli(*opened) == 0
    _handback(conn, tid)
    was = _row(tid, 11, source="opened", end="reassigned")   # it implemented the PR once: that is not erased
    assert _rows(conn) == [was, _row(tid, 11, "works_on", "verb")]
    assert _cli("records", "pr-link", tid, OWN, "--role", "implements") == 0
    assert _rows(conn) == [was, _row(tid, 11, source="verb")]


def test_a_chat_sender_who_is_no_admin_writes_no_record(conn, monkeypatch, capsys):
    """The gateway process proves operator, so the sender is checked before the verb runs."""
    tid = _card(conn)
    _operator(monkeypatch)
    for verb in (f"pr-link {tid} {OWN} --role implements", f"pr-opened {REPO} 11 --head-ref w/{tid}-x"):
        assert "/kanban records refused" in kc.run_slash(f"records {verb}", chat_admin=False)
    monkeypatch.setenv(kc.WEB_CHAT_ENV, "1")   # a CLI child started for a browser chat
    assert _cli("records", "pr-link", tid, OWN, "--role", "implements") != 0
    assert "/kanban records refused" in capsys.readouterr().err and _rows(conn) == []
    monkeypatch.delenv(kc.WEB_CHAT_ENV)
    assert "implements" in kc.run_slash(f"records pr-link {tid} {OWN} --role implements", chat_admin=True)
    assert _rows(conn) == [_row(tid, 11, source="verb")]


def test_a_run_id_in_the_environment_does_not_own_the_run(conn, monkeypatch):
    """Only a process under the worker stamped on the card's current run changes the card's role."""
    tid = _card(conn)
    run_id = kb.get_task(conn, tid).current_run_id
    assert _cli("records", "pr-opened", REPO, "11", "--head-ref", f"w/{tid}-x") == 0
    change = ("records", "pr-link", tid, OWN, "--role", "works_on")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.delenv("HERMES_KANBAN_OWNER_PID", raising=False)

    def stamp(pid, started):
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET worker_pid = ?, worker_started_at = ? WHERE id = ?",
                         (pid, started, run_id))
    mine = kbd._process_fingerprint(os.getpid())
    for pid, started in ((None, None), (os.getpid(), "unverified"), (os.getpid(), "other-boot|1"), (2 ** 22 + 1, mine)):
        stamp(pid, started)
        assert _cli(*change) != 0
    stamp(os.getpid(), mine)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (tid,))
    assert _cli(*change) != 0
    assert _rows(conn) == [_row(tid, 11, source="opened")]
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET current_run_id = ? WHERE id = ?", (run_id, tid))
    assert _cli(*change) == 0
    assert _rows(conn)[1:] == [_row(tid, 11, "works_on", "verb")]
    assert conn.execute("SELECT run_id FROM card_prs ORDER BY id DESC").fetchone()[0] == run_id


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
    assert _rows(conn)[1:] == [_row(b, 11, source="verb", end="reassigned"), _row(b, 11, "works_on", "verb")]
    assert conn.execute("SELECT base_ref FROM card_prs ORDER BY id DESC").fetchone()[0] == "release"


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
