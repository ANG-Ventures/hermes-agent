"""``records.prs``, ``reviews`` and ``decisions``: every board gets the rows, whatever its config says, and a board whose
history was rebuilt answers from the rows as it does from the text."""
from __future__ import annotations

import json
import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_records_prs import _cli
from tests.hermes_cli.test_kanban_records_reviews import LENSES
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as dbc
from hermes_cli import kanban_identity as ident
from hermes_cli import kanban_journal as journal
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_pr_owner as owner
from hermes_cli import kanban_records as kr
from hermes_cli import kanban_records_decisions as krd
from hermes_cli import kanban_records_prs as krp
from hermes_cli import kanban_records_rebuild as rebuild
from hermes_cli import kanban_records_reviews as krv
from hermes_cli import record_switch

PR = "ang-ventures/hermes-home#11"
OTHER = "ang-ventures/hermes-home#12"
NAMES = ("prs", "reviews", "decisions")
TABLES = ("card_prs", "review_cycles", "review_assignments", "pr_verdicts", "decisions")
APPROVE = "review_coverage: " + json.dumps({"verdict": "approve", "head_sha": "a" * 40, "pr": PR})
RED = {"source": "ci-red", "reason": "red", "summary": "s"}
CONFIGS = [None, dict.fromkeys(NAMES, "off"), dict.fromkeys(NAMES, "shadow"), dict.fromkeys(NAMES, "on")]


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: name == "apollo")
    monkeypatch.setattr(op, "query_pr_state", lambda repo, number: {"state": "OPEN"})
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def _switch(home, modes):
    if modes:
        rec.switch(home, **modes)
    for name in NAMES:
        record_switch.mode(name, fresh=True)


def _card(conn, pr=PR, assignee="worker", reviewer="human:one"):
    tid = kb.create_task(conn, title="t", assignee=assignee)
    assert kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, summary="ready", metadata={"pr_url": pr}, reviewer=reviewer, force=True)
    return tid


def _counts(conn):
    return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}


@pytest.mark.parametrize("modes", CONFIGS)
def test_every_board_gets_the_rows(home, conn, modes):
    _switch(home, modes)
    tid = _card(conn)
    kb.add_comment(conn, tid, "worker", APPROVE)
    kb.add_comment(conn, tid, "apollo", "OPERATOR OVERRIDE: round cap")
    assert _counts(conn) == dict.fromkeys(TABLES, 1)


@pytest.mark.parametrize("modes", CONFIGS[:3])
@pytest.mark.parametrize("module, name, act", [
    (krp, "_link", lambda c, t: kb.complete_task(c, t, summary="ok", metadata={"pr_url": OTHER}, force=True)),
    (krv, "_conclude", lambda c, t: kb.complete_task(c, t, summary="ok", force=True)),
    (krv, "_close", lambda c, t: kb.request_sendback(c, t, payload=RED)),
    (krv, "_close", lambda c, t: kb.archive_task(c, t)),
    (krv, "_add", lambda c, t: kb.add_comment(c, t, "worker", APPROVE)),
    (krv, "_seen", lambda c, t: kb.block_task(c, t, kind="needs_input", reason="wait")),
])
def test_a_refused_row_takes_the_whole_write_back(home, conn, monkeypatch, modes, module, name, act):
    _switch(home, modes)
    tid = _card(conn)
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%fts%'")]

    def board():
        return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}

    before, lines = board(), len(list(journal.read_entries(None)))
    real = getattr(module, name)

    def written_then_refused(*args, **kwargs):
        real(*args, **kwargs)
        raise sqlite3.OperationalError("boom")
    monkeypatch.setattr(module, name, written_then_refused)
    with pytest.raises(sqlite3.OperationalError):
        act(conn, tid)
    assert not conn.in_transaction and board() == before
    assert len(list(journal.read_entries(None))) == lines


def test_a_board_without_the_tables_refuses_the_write_and_gets_them_at_the_next_open(home, conn):
    tid = _card(conn)
    for table in TABLES:
        conn.execute(f"DROP TABLE {table}")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        kb.archive_task(conn, tid)
    assert kb.get_task(conn, tid).status == "review"
    with kb.connect_closing() as again:
        assert kb.archive_task(again, tid) and _counts(again)["review_cycles"] == 0


def _history(conn):
    """One card for each question the readers ask. Returns ``{name: card}``."""
    cards = {"held": _card(conn), "helper": _card(conn, assignee="second"), "answered": _card(conn, OTHER)}
    assert kb.request_sendback(conn, cards["helper"], payload=RED)[0]
    assert kb.block_task(conn, cards["answered"], kind="needs_input", reason="which one?")
    home_ref = kb.derive_session_ref("home")
    kb.add_comment(conn, cards["answered"], "apollo", "APOLLO RULED for ACE: A, msg 1585592084897988680", session_ref=home_ref)
    cards["moved"] = _card(conn, "ang-ventures/hermes-home#13")
    assert kb.block_task(conn, cards["moved"], kind="needs_input", reason="wait")
    assert kb.assign_task(conn, cards["moved"], "builder")
    cards["claimed"] = _card(conn, "ang-ventures/hermes-home#14", reviewer="reviewer")
    assert kb.claim_review_task(conn, cards["claimed"])
    cards["done"] = _card(conn, "ang-ventures/hermes-home#15")
    kb.add_comment(conn, cards["done"], "worker", APPROVE)
    assert kb.complete_task(conn, cards["done"], summary="ok", force=True)
    return cards


def _answers(conn, cards, *, rulings=True):
    """Ownership, retry, send-back and ruling answers of every card."""
    out = {}
    for name, tid in cards.items():
        task = kb.get_task(conn, tid)
        out[name] = {
            "owns": {r.lower() for r in kb._card_recorded_pr_refs(conn, tid)},
            "targets": sorted(owner.card_pr_targets(conn, tid)),
            "retry": kb._retry_status_for_run(conn, tid),
            **({"resume": kb._resume_status_from_events(conn, tid)} if task.status in ("blocked", "todo") else {}),
            "sendback": krv.sendback_target(conn, tid, task.assignee),
            "round": kb._latest_review_provenance(conn, tid),
            **({"ruled": kb._ruled_since_block(conn, tid), "home": kb.home_ruling_msg_id(conn, tid, "home")} if rulings else {}),
        }
    return out


def _compare(home, conn, cards, monkeypatch, *, rulings=True):
    _switch(home, dict.fromkeys(NAMES, "off"))
    old = _answers(conn, cards, rulings=rulings)
    _switch(home, dict.fromkeys(NAMES, "on"))
    # From here on no answer may come from the text.
    for name in ("_review_cycle_scan", "_answered_after"):
        monkeypatch.setattr(kb, name, lambda *a, **kw: pytest.fail("a legacy read"))
    monkeypatch.setattr(op, "recorded_pr_refs", lambda *a: pytest.fail("a legacy read"))
    new = _answers(conn, cards, rulings=rulings)
    # The one intended difference: two cards handed PR 11 back. The text gives it to both, the rows to the first, with
    # a ``card_pr_conflict`` event on the second (``idx_card_prs_impl``: one implementer for a PR).
    assert (old["helper"].pop("owns"), new["helper"].pop("owns")) == ({PR}, set())
    assert new == old
    return old


def test_a_fresh_unconfigured_board_answers_alike(home, conn, monkeypatch):
    cards = _history(conn)
    assert _cli("--board", "default", "records", "rebuild", "--check") == 0
    old = _compare(home, conn, cards, monkeypatch)
    assert old["answered"]["ruled"] and old["answered"]["home"] == 1585592084897988680
    assert old["held"]["sendback"] == "worker" and old["moved"]["sendback"] == "builder"
    assert old["claimed"]["retry"] == "review"


@pytest.mark.parametrize("cut", [False, True])
def test_an_upgraded_board_answers_alike_once_it_is_rebuilt(home, conn, monkeypatch, capsys, cut):
    """The rulings are not compared: nothing proves who wrote an old one, so its row is no ruling."""
    with rec.older_writers():
        cards = _history(conn)
    assert _counts(conn) == dict.fromkeys(TABLES, 0)
    check = ("--board", "default", "records", "rebuild", "--check")
    assert _cli(*check) == 1 and _counts(conn) == dict.fromkeys(TABLES, 0)
    assert "REFUSED" in capsys.readouterr().out
    if cut:
        steps, monkeypatch_s = rebuild._note_cycle, rebuild._BATCH_S
        monkeypatch.setattr(rebuild, "_BATCH_S", 0)

        def stop(c, tid, had):
            steps(c, tid, had)
            if tid == cards["answered"]:
                raise KeyboardInterrupt
        monkeypatch.setattr(rebuild, "_note_cycle", stop)
        assert _cli("--board", "default", "records", "rebuild", "--apply") == 130
        monkeypatch.setattr(rebuild, "_note_cycle", steps)
        monkeypatch.setattr(rebuild, "_BATCH_S", monkeypatch_s)
        assert _counts(conn)["card_prs"] and _cli(*check) == 1
    assert _cli("--board", "default", "records", "rebuild", "--apply") == 0
    assert _cli(*check) == 0
    _compare(home, conn, cards, monkeypatch, rulings=False)


def test_undo_takes_a_seeded_ended_review_back(home, conn):
    with rec.older_writers():
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="ok", force=True)
    base = ("--board", "default", "records", "rebuild")
    assert _cli(*base, "--apply") == 0 and _counts(conn)["review_cycles"] == 1
    assert _cli(*base, "--undo", "--apply") == 0 and _counts(conn)["review_cycles"] == 0


@pytest.mark.parametrize("scope", [("--open-cards",), ("--since", "2026-01-01")])
def test_a_check_of_some_cards_never_calls_the_board_complete(home, conn, capsys, scope):
    with rec.older_writers():
        assert kb.complete_task(conn, _card(conn), summary="ok", force=True)
    assert _cli("--board", "default", "records", "rebuild", "--check", *scope) == 1
    assert "complete:" not in capsys.readouterr().out


def test_an_archived_file_from_before_the_tables_is_rebuilt_in_place(home, conn, tmp_path):
    """Its board is no longer open anywhere, so no process adds the tables. The file is checked by its path."""
    with rec.older_writers():
        cards = _history(conn)
    path = tmp_path / "archived.db"
    with sqlite3.connect(path) as archived:
        conn.backup(archived)
        for table in (*TABLES, "close_conditions", "pr_holds", "pr_links"):
            archived.execute(f"DROP TABLE {table}")
    archived.close()
    into = ("--board", "default", "records", "rebuild", "--into", str(path))
    assert _cli(*into, "--check") == 1 and _cli(*into, "--apply") == 0 and _cli(*into, "--check") == 0
    with sqlite3.connect(path) as archived:
        assert archived.execute("SELECT count(*) FROM review_cycles").fetchone()[0] == len(cards)
    archived.close()


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_the_readers_of_off_and_shadow_answer_as_before(home, conn, mode):
    """The same history written by a build with switched writers and by this one: every answer is the same, also for
    the second card of a PR."""
    _switch(home, dict.fromkeys(NAMES, mode))
    with rec.older_writers():
        before = _history(conn)
        old = _answers(conn, before)
        for tid in before.values():   # out of the way: one PR, one implementer
            assert kb.delete_task(conn, tid)
    now = _history(conn)
    assert _answers(conn, now) == old


def test_a_ruling_in_any_comment_door_is_a_row(home, conn, monkeypatch):
    tid = _card(conn)
    monkeypatch.setattr(kb, "_operator_send_back_refusal", lambda *a: None)
    ruling = "OPERATOR OVERRIDE: go on"
    with kb.write_txn(conn):
        kb._insert_comment(conn, tid, "apollo", ruling, 1)
    conn.execute("UPDATE tasks SET status = 'triage' WHERE id = ?", (tid,))
    assert kb.triage_resolve_task(conn, tid, to="todo", reason="APOLLO for ACE: go, msg 1585592084897988680", actor="apollo")[0]
    got = [(d.subject, d.value) for d in krd.decisions(task_id=tid)]
    assert sorted(got) == [("card", "answered"), ("home", "cited")]


def test_who_ended_a_review_is_worked_out_before_the_lock(home, conn, monkeypatch):
    tid, locked, real = _card(conn), [], kr.caller_proof
    ask = ident.worker_ancestor_profile
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: locked.append(conn.in_transaction) or ask())
    assert real()
    locked.clear()
    assert kb.complete_task(conn, tid, summary="ok", force=True)
    assert locked and not any(locked)


def test_an_edited_handback_links_its_pr(home, conn):
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid) and kb.complete_task(conn, tid, summary="ok", force=True)
    assert kb.edit_task(conn, tid, result="ok", metadata={"pr_url": PR})
    assert [(r.repo + "#" + str(r.number), r.role) for r in krp.prs_for_card(tid)] == [(PR, "implements")]


def _prs(conn, tid):
    return {f"{r.repo}#{r.number}": r.role for r in krp.prs_for_card(tid, conn=conn)}


def _done(conn, pr):
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid) and kb.complete_task(conn, tid, summary="ok", metadata={"pr_url": pr}, force=True)
    return tid


def test_an_edit_that_replaces_a_pr_ends_the_link_of_the_old_one(home, conn):
    """Prism bb8f1c80f6f5. The card that had claimed the PR after the mistaken one implements it from then on."""
    tid, other = _done(conn, PR), _done(conn, PR)
    assert _prs(conn, other) == {PR: "works_on"}
    assert kb.edit_task(conn, tid, result="ok")   # no new metadata: nothing is replaced
    assert _prs(conn, tid) == {PR: "implements"}
    assert kb.edit_task(conn, tid, result="ok", metadata={"pr_url": OTHER})
    assert _prs(conn, tid) == {OTHER: "implements"} and _prs(conn, other) == {PR: "implements"}
    said = [set(kb._card_recorded_pr_refs(conn, t)) for t in (tid, other)]
    _switch(home, {"prs": "on"})
    assert [set(kb._card_recorded_pr_refs(conn, t)) for t in (tid, other)] == said
    assert _cli("--board", "default", "records", "rebuild", "--check") == 0


@pytest.mark.parametrize("backed", ["another run", "by hand"])
def test_an_edit_keeps_a_link_that_something_else_stands_behind(home, conn, backed):
    if backed == "another run":
        tid = _card(conn)
        assert kb.complete_task(conn, tid, summary="ok", metadata={"pr_url": PR}, force=True)
    else:
        tid = _done(conn, PR)
        conn.execute("UPDATE card_prs SET source = 'verb' WHERE task_id = ?", (tid,))
    assert kb.edit_task(conn, tid, result="ok", metadata={"pr_url": OTHER})
    assert _prs(conn, tid) == {PR: "implements", OTHER: "implements"}


@pytest.mark.parametrize("met", ["a review", "a ready card"])
def test_a_rebuild_restores_the_verdict_of_a_producers_send_back(home, conn, met):
    """Prism 27b0387f2e37."""
    red = {**RED, "repo": "ang-ventures/hermes-home", "pr": 11, "head": "a" * 40}
    with rec.older_writers():
        tid = _card(conn) if met == "a review" else kb.create_task(conn, title="t", assignee="worker")
        assert kb.request_sendback(conn, tid, payload=red) == (True, "requeued")
    base = ("--board", "default", "records", "rebuild")
    assert _cli(*base, "--check") == 1
    for _ in range(2):
        assert _cli(*base, "--apply") == 0 and _cli(*base, "--check") == 0
        (verdict,) = krv.verdicts("ang-ventures/hermes-home", 11)
        assert (verdict.verdict, verdict.head_sha, verdict.proof) == ("changes_requested", "a" * 40, "rebuilt")
        assert (verdict.cycle_id is None) == (met == "a ready card")
    assert _cli(*base, "--undo", "--apply") == 0
    assert _counts(conn)["pr_verdicts"] == _counts(conn)["review_cycles"] == 0


def test_a_journal_line_that_fails_does_not_fail_the_board_write(home, conn, monkeypatch, caplog):
    def refused(*a, **kw):
        raise OSError("disk full")
    tid = _card(conn)
    monkeypatch.setattr("hermes_cli.kanban_lock_time.append_journal_line", refused)
    assert kb.complete_task(conn, tid, summary="ok", force=True)
    assert kb.get_task(conn, tid).status == "done" and "disk full" in caplog.text


@pytest.mark.parametrize("glass", ["on", "shadow"])
def test_only_the_break_glass_lets_a_recorder_fail_outside_its_write(home, conn, monkeypatch, caplog, glass):
    """``records.reviews`` chooses the readers, so it does not say what a failed writer costs."""
    def refused(*a):
        raise RuntimeError("boom")
    _switch(home, {"reviews": "shadow" if glass == "on" else "off", "mandatory_writes": glass})
    tid = _card(conn)
    monkeypatch.setattr(kr, "end_named", refused)
    if glass == "on":
        with pytest.raises(RuntimeError) as failed:
            kb.complete_task(conn, tid, summary="ok", force=True)
        assert failed.value.kanban_record == "reviews"
    else:
        assert kb.complete_task(conn, tid, summary="ok", force=True) and "boom" in caplog.text
    assert kb.get_task(conn, tid).status == ("review" if glass == "on" else "done")


def _reviews_refused(monkeypatch):
    def refused(*a, **kw):
        raise sqlite3.OperationalError("boom")
    monkeypatch.setattr(krv, "_seen", refused)


def test_the_break_glass_lets_the_board_write_through(home, conn, monkeypatch, caplog, capsys):
    """Without a restart, both ways; the check finds the rows that are missing since."""
    with monkeypatch.context() as broken:
        _reviews_refused(broken)
        with pytest.raises(sqlite3.Error):
            _card(conn)
        _switch(home, {"mandatory_writes": "shadow"})
        tid = _card(conn)
        assert kb.get_task(conn, tid).status == "review" and "boom" in caplog.text
        assert _counts(conn)["review_cycles"] == 0
        (home / "config.yaml").unlink()
        _switch(home, None)
        with pytest.raises(sqlite3.Error):
            _card(conn)
    assert _cli("--board", "default", "records", "rebuild", "--check") != 0
    assert "review_cycles 1," in capsys.readouterr().out


def test_the_break_glass_still_writes_the_rows_it_can(home, conn):
    _switch(home, {"mandatory_writes": "shadow"})
    tid = _card(conn)
    kb.add_comment(conn, tid, "worker", APPROVE)
    kb.add_comment(conn, tid, "apollo", "OPERATOR OVERRIDE: round cap")
    assert _counts(conn) == dict.fromkeys(TABLES, 1)


@pytest.mark.parametrize("config", ["records:\n  mandatory_writes: 'off'\n", "records:\n  mandatory_writes: false\n",
                                    "records: [\n", "records: shadow\n", ""])
def test_only_shadow_breaks_the_glass(home, conn, monkeypatch, config):
    (home / "config.yaml").write_text(config, encoding="utf-8")
    _switch(home, None)
    _reviews_refused(monkeypatch)
    with pytest.raises(sqlite3.Error):
        _card(conn)


def test_a_denied_commit_leaves_no_line_in_the_journal(home, conn):
    """On a WAL board the lines are queued under the lock and written out after COMMIT."""
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tid = _card(conn)
    rows, lines = _counts(conn), len(list(journal.read_entries(None)))
    denied = []

    def deny(action, what, *_):
        if action == sqlite3.SQLITE_TRANSACTION and what == "COMMIT":
            denied.append([fn for fn in dbc._POST_COMMIT[id(conn)][1] if isinstance(fn, journal.OpenJournal)])
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    conn.set_authorizer(deny)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            kb.add_comment(conn, tid, "worker", APPROVE)
    finally:
        conn.set_authorizer(None)
    assert denied and denied[0]   # the line was there
    assert not conn.in_transaction and _counts(conn) == rows
    assert len(list(journal.read_entries(None))) == lines
    kb.add_comment(conn, tid, "worker", APPROVE)
    assert len(list(journal.read_entries(None))) > lines


@pytest.mark.parametrize("item, how", [("plain", {}), ("fix it \u2014 \u201cnow\u201d \u2192 \u00e9", {}),
                                       ("plain", {"operator": "apollo: sweep", "operator_kind": "machine"})])
def test_a_board_is_complete_after_a_send_back_with_its_own_coverage(home, conn, item, how):
    """The check must find what the break-glass left out, not what every send-back leaves."""
    ok, why = kb.request_changes(conn, _card(conn), reason="fix", claimer="reviewer",
                                 coverage=json.dumps({**LENSES, "items": [item]}), **how)
    assert ok, why
    assert _counts(conn)["pr_verdicts"] == 2   # the comment's, and the one the review ended with
    assert _cli("--board", "default", "records", "rebuild", "--check") == 0


def test_a_ruling_in_a_send_back_has_the_proof_of_its_comment(home, conn, monkeypatch):
    """The dashboard's route: a display name inside a process that holds every operator proof."""
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(ident, "_runs_under_operator_gateway", lambda name: True)
    monkeypatch.setattr(kb, "_operator_token_state", lambda: "ok")
    said = {**LENSES, "items": ["APOLLO quotes ACE msg 1585592084897988680"]}
    ok, why = kb.request_changes(conn, _card(conn), reason="fix", claimer="default", coverage=json.dumps(said))
    assert ok, why
    assert [tuple(r) for r in conn.execute("SELECT c.actor_proof, d.proof FROM decisions d JOIN task_comments c "
                                           "ON c.id = d.comment_id")] == [("none", "unverified")]
