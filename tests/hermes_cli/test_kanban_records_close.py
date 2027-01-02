"""Close records do not change card state or take a worker's word for a release."""
import contextlib
import json
import sqlite3

import pytest

from hermes_cli import kanban_db as kb, kanban_identity as ident, kanban_records as records
from hermes_cli import kanban_linear_in as lin, kanban_linear_out as lo
from hermes_cli import kanban_journal as journal, kanban_records_close as close, kanban_sign_grants as grants
from tests.hermes_cli import kanban_records_board as rec, test_kanban_linear_transport as wire
from tests.hermes_cli.test_kanban_records_prs import _cli
from tests.hermes_cli.test_kanban_records_reviews import _linear


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = rec.isolate(tmp_path, monkeypatch)
    rec.switch(path, close="on")
    kb.init_db()
    return path


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def test_done_when(home, conn, caplog):
    args = dict(title="first", body="intro\n## Done when\nendpoint answers")
    with pytest.raises(ValueError, match="--close-when.*merge.*manual.*evidence"):
        kb.create_task(conn, **args)
    assert not kb.list_tasks(conn)
    rec.switch(home, close="shadow")
    tid = kb.create_task(conn, **args)
    assert tid in caplog.text and "--close-when" in caplog.text
    rec.switch(home, close="off")
    caplog.clear()
    kb.create_task(conn, **args)
    assert "--close-when" not in caplog.text


def test_tool(conn):
    from tools.kanban_tools import _handle_create

    args = dict(title="check", assignee="worker", unhomed=True, board="default")
    bad = _handle_create(dict(args, close_when="later"))
    assert all(word in bad for word in ("merge", "manual", "evidence")), bad
    assert not kb.list_tasks(conn)
    out = json.loads(_handle_create(dict(args, close_when="evidence: page loads")))
    assert out.get("task_id"), out
    from hermes_cli.kanban_records_close import close_condition
    assert close_condition(out["task_id"]).detail == "page loads"


def test_comments(conn, monkeypatch):
    tid = kb.create_task(conn, title="close")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    for gate, kind, detail in [("manual: read", "manual", "read"), ("watcher ready", "evidence", "watcher ready"),
                               ("merged", "merge", None)]:
        cid = kb.add_comment(conn, tid, "apollo", "approved\nclose-on: " + gate)
        row = conn.execute("SELECT kind, detail, proof, comment_id FROM close_conditions").fetchone()
        assert row and tuple(row) == (kind, detail, "operator", cid)
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: "worker")
    kb.add_comment(conn, tid, "apollo", "close-on: manual: ignore")
    assert conn.execute("SELECT comment_id FROM close_conditions").fetchone()[0] == cid


def test_worker_offers_but_cannot_release(conn, monkeypatch):
    tid = kb.create_task(conn, title="check", close_when="evidence: observe")
    monkeypatch.setattr(records, "caller_proof", lambda: ("worker", "worker_run"))
    monkeypatch.setattr(records, "own_run", lambda c, t: 10)
    assert _cli("records", "close", "met", tid, "observed") != 0
    assert _cli("records", "close", "waive", tid, "ignore") != 0
    assert _cli("records", "close", "set", tid, "merge") != 0
    from hermes_cli.kanban_records_close import close_condition
    row = close_condition(tid)
    assert row.state == "open" and row.evidence == "observed" and row.settled_by is None
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    assert _cli("records", "close", "met", tid, "checked") == 0
    assert close_condition(tid).state == "met"
    assert _cli("records", "close", "set", tid, "manual") == 0
    assert close_condition(tid).evidence is None
    assert _cli("records", "close", "waive", tid, "cancelled") == 0
    assert close_condition(tid).state == "waived"
    assert kb.get_task(conn, tid).status != "done"


def test_repeated_gate_keeps_offer(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    tid = kb.create_task(conn, title="check", close_when="evidence: page loads")
    monkeypatch.setattr(records, "caller_proof", lambda: ("worker", "worker_run"))
    monkeypatch.setattr(records, "own_run", lambda c, t: 10)
    assert _cli("records", "close", "met", tid, "HTTP 200") != 0
    assert close_condition(tid).evidence == "HTTP 200"
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    cid = kb.add_comment(conn, tid, "apollo", "Close-on: page loads")
    row = close_condition(tid)
    assert (row.state, row.evidence, row.comment_id) == ("open", "HTTP 200", cid)
    kb.add_comment(conn, tid, "apollo", "Close-on: dashboard loads")
    assert close_condition(tid).evidence is None


def test_transaction(conn, home, caplog):
    conn.execute("DROP TABLE close_conditions")
    with pytest.raises(sqlite3.OperationalError):
        kb.create_task(conn, title="rollback", close_when="manual")
    assert not kb.list_tasks(conn)
    rec.switch(home, close="shadow")
    tid = kb.create_task(conn, title="survive", close_when="manual")
    assert kb.get_task(conn, tid) and "close failed in shadow" in caplog.text


def test_linear(home, monkeypatch):
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    a, tx, enr = _linear(home, "a.db", fake)
    tid = kb.create_task(a, title="alpha card", assignee="worker", close_when="manual")
    assert lo.flush(a, tid, tx).status == lo.CONFIRMED
    fake.person_comment(wire._rid(a, "card", tid), "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", "close-on: merged")
    lin.poll(a, enr, tx)
    fake.person_edit(wire._rid(a, "card", tid))
    b, tx, enr = _linear(home, "b.db", fake)
    lin.rebuild(b, enr, tx)
    for board in (a, b):
        assert [c.body for card in kb.list_tasks(board) for c in kb.list_comments(board, card.id)] == ["close-on: merged"]
    sql = "SELECT kind FROM close_conditions"
    assert [r[0] for r in a.execute(sql)] == ["manual"]  # create flags have no Linear source
    assert list(b.execute(sql)) == []  # Linear authors are not proven operators on either board
    a.close()
    b.close()


def test_release_grant_is_checked_at_write_and_read(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    tid = kb.create_task(conn, title="live", close_when="manual")
    monkeypatch.setattr(grants, "enabled", lambda: True)
    from agent.delegation_context import delegated_child_context
    args = dict(cards=[tid], by="apollo", parent_profiles=["apollo"], child_session_ref=kb.derive_session_ref("child"),
                parent_model="same", child_model="same")
    wrong = grants.mint(conn, verbs=["verdict"], **args)["grant_id"]
    gid = grants.mint(conn, verbs=["release"], **args)["grant_id"]
    with delegated_child_context("sibling"):
        assert _cli("records", "close", "met", tid, "reason", "--grant", gid) != 0
        assert close_condition(tid).state == "open"
        assert _cli("records", "close", "waive", tid, "reason", "--grant", gid) != 0
    with delegated_child_context("child"):
        assert _cli("records", "close", "waive", tid, "reason", "--grant", wrong) != 0
        assert _cli("records", "close", "waive", tid, "reason", "--grant", gid) == 0
    assert close_condition(tid).state == "waived"
    grants.revoke(conn, gid)
    with pytest.raises(records.RecordsUnreadable):
        close_condition(tid)


def test_only_proven_closer(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    tid = kb.create_task(conn, title="live", close_when="evidence: observed")
    monkeypatch.setattr(records, "caller_proof", lambda: ("review-card-closer", "machine"))
    monkeypatch.setattr(ident, "cron_comment_receipt", lambda: ("other", "run"))
    assert _cli("records", "close", "met", tid, "checked") != 0
    monkeypatch.setattr(ident, "cron_comment_receipt", lambda: ("1cd274c546db", "run"))
    assert _cli("records", "close", "met", tid, "checked") == 0
    assert close_condition(tid).proof == "machine"


def test_grant_cannot_replace(conn, monkeypatch):
    from hermes_cli import kanban_records_close as close

    monkeypatch.setattr(records, "comment_proof", lambda *a, **kw: "grant")
    tid = kb.create_task(conn, title="grant", close_when="manual")
    kb.add_comment(conn, tid, "apollo", "close-on: merged")
    assert close.close_condition(tid).kind == "manual"


def test_automation_comment(conn, monkeypatch):
    from types import SimpleNamespace
    from hermes_cli import kanban_close_on_guard as guard, kanban_records_close as close

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    authors = SimpleNamespace(is_machine=lambda text: text.startswith("[review-merge-pass]"))
    monkeypatch.setattr(guard, "_load", lambda name: authors if name == "our_authors" else None)
    tid = kb.create_task(conn, title="machine", close_when="manual")
    kb.add_comment(conn, tid, "apollo", "[review-merge-pass]\nclose-on: merged")
    assert close.close_condition(tid).kind == "manual"


def test_coverage_precedes_plain(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    tid = kb.create_task(conn, title="coverage")
    kb.add_comment(conn, tid, "apollo", 'close-on: merged\nreview_coverage: {"close_on":"manual: pending"}')
    assert close_condition(tid).kind == "manual"


def test_active_operator_review(conn, monkeypatch):
    from hermes_cli import kanban as cli, kanban_records_close as close

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(cli, "_caller_session_id", lambda: "reviewer")
    tid = kb.create_task(conn, title="review", close_when="merge")
    conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
    task = kb.claim_review_task(conn, tid, session_ref=kb.derive_session_ref("reviewer"), operator_claim=True)
    kb.add_comment(conn, tid, "apollo", "close-on: manual: read", run_id=task.current_run_id)
    assert close.close_condition(tid).kind == "manual"
    monkeypatch.setattr(cli, "_caller_session_id", lambda: "other")
    kb.add_comment(conn, tid, "apollo", "close-on: merged", run_id=task.current_run_id)
    assert close.close_condition(tid).kind == "manual"


def test_delayed_shadow(conn, home, monkeypatch):
    from hermes_cli import kanban_records_close as close, kanban_db_connect as dbc

    rec.switch(home, close="shadow")
    tid = kb.create_task(conn, title="delayed")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    pending = []
    with monkeypatch.context() as m:
        m.setattr(dbc, "on_commit", lambda c, fn: pending.append(fn))
        kb.add_comment(conn, tid, "apollo", "close-on: merged")
    assert pending
    assert _cli("records", "close", "set", tid, "evidence: dashboard loads") == 0
    assert _cli("records", "close", "met", tid, "loaded") == 0
    for fn in pending:
        fn()
    assert close.close_condition(tid).state == "met"
    kb.add_comment(conn, tid, "apollo", "close-on: manual: again")
    assert close.close_condition(tid).kind == "manual"


def test_condition_pr_scope(conn, monkeypatch):
    from agent.delegation_context import delegated_child_context

    monkeypatch.setattr(grants, "enabled", lambda: True)
    tid = kb.create_task(conn, title="target", close_when="evidence: observe\nacme/repo#777 merged")
    other = kb.create_task(conn, title="parent work")
    conn.execute("INSERT INTO task_runs (task_id, profile, status, started_at, metadata) VALUES (?,?,?,?,?)",
                 (other, "apollo", "done", 1, json.dumps({"pr_url": "https://github.com/acme/repo/pull/777"})))
    gid = grants.mint(conn, cards=[tid], by="apollo", parent_profiles=["apollo"], verbs=["release"],
                      child_session_ref=kb.derive_session_ref("child"), parent_model="same", child_model="same")["grant_id"]
    with delegated_child_context("child"):
        assert _cli("records", "close", "met", tid, "observed", "--grant", gid) != 0


@pytest.mark.parametrize("gate", ["merged.", "**merged**"])
def test_merge_spellings(conn, monkeypatch, gate):
    from hermes_cli.kanban_records_close import close_condition

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    tid = kb.create_task(conn, title="release")
    kb.add_comment(conn, tid, "apollo", f"close-on: {gate}")
    assert close_condition(tid).kind == "merge"


def test_answer_is_not_a_gate(conn, home, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition
    from tests.hermes_cli.test_kanban_close_on_guard import CLOSE_ON_LIB, STARTS

    lib = home / "scripts" / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    (lib / "close_on.py").write_text(CLOSE_ON_LIB)
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    tid = kb.create_task(conn, title="answer", close_when="manual")
    conn.execute("INSERT INTO task_runs(task_id, profile, status, started_at, summary) VALUES (?,?,?,?,?)",
                 (tid, "worker", "done", 1, f"follow-ups:\n{STARTS}"))
    kb.add_comment(conn, tid, "apollo", STARTS + " dropped -- not worth doing")
    assert close_condition(tid).kind == "manual"


def test_repeated_gate_keeps_settlement(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    tid = kb.create_task(conn, title="repeat")
    kb.add_comment(conn, tid, "apollo", "close-on: manual: read")
    assert _cli("records", "close", "met", tid, "checked") == 0
    kb.add_comment(conn, tid, "apollo", "close-on: manual: read")
    row = close_condition(tid)
    assert (row.state, row.evidence) == ("met", "checked")


def test_cron_operator_ancestry_is_not_a_receipt(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    tid = kb.create_task(conn, title="cron", close_when="manual")
    monkeypatch.setattr(records, "caller_proof", lambda: ("default", "operator"))
    monkeypatch.setenv(ident.CRON_JOB_ID_ENV, "other")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    kb.add_comment(conn, tid, "default", "close-on: merged")
    assert close_condition(tid).kind == "manual"
    assert _cli("records", "close", "waive", tid, "skip") != 0
    assert close_condition(tid).state == "open"
    monkeypatch.setenv(ident.CRON_JOB_ID_ENV, "1cd274c546db")
    monkeypatch.setattr(ident, "cron_comment_receipt", lambda: ("1cd274c546db", "run"))
    assert _cli("records", "close", "met", tid, "checked") == 0
    assert close_condition(tid).proof == "machine"


def test_sendback_gate(conn, monkeypatch):
    from hermes_cli import kanban as cli, kanban_records_close as close
    from tests.hermes_cli.test_kanban_request_changes_coverage_journal import _coverage

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(cli, "_caller_session_id", lambda: "reviewer")
    tid = kb.create_task(conn, title="review", assignee="builder", close_when="merge")
    impl = kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, summary="ready", reviewer="human", expected_run_id=impl.current_run_id)
    task = kb.claim_review_task(conn, tid, session_ref=kb.derive_session_ref("reviewer"), operator_claim=True)
    ok, why = kb.request_changes(conn, tid, reason="rework", claimer="apollo", expected_run_id=task.current_run_id,
                                 coverage=_coverage(close_on="manual: acceptance pending"))
    assert ok, why
    assert close.close_condition(tid).kind == "manual"

def test_gateway_cron_gate(home, conn, monkeypatch):
    from gateway.session_context import set_cron_session, clear_cron_session
    from hermes_cli.kanban_records_close import close_condition

    rec.switch(home, close="shadow")
    tid = kb.create_task(conn, title="scheduled", close_when="manual")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(records, "caller_proof", lambda: ("default", "operator"))
    monkeypatch.delenv(ident.CRON_JOB_ID_ENV, raising=False)
    token = set_cron_session()
    try:
        kb.add_comment(conn, tid, "default", "close-on: merged")
        assert close_condition(tid).kind == "manual"
        assert _cli("records", "close", "waive", tid, "skip") != 0
        assert close_condition(tid).state == "open"
    finally:
        clear_cron_session(token)


def test_unproven_author_cannot_replace_gate(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    tid = kb.create_task(conn, title="dashboard", close_when="manual")
    kb.add_comment(conn, tid, "default", "close-on: merged", unproven_author=True)
    assert close_condition(tid).kind == "manual"


def test_first_gate_wins(conn, monkeypatch):
    from hermes_cli.kanban_records_close import close_condition

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    tid = kb.create_task(conn, title="multiple", close_when="merge")
    kb.add_comment(conn, tid, "apollo", "close-on: manual: acceptance pending\nclose-on: merged")
    row = close_condition(tid)
    assert (row.kind, row.detail) == ("manual", "acceptance pending")


def test_sessionless_sendback_gate(conn, monkeypatch):
    from hermes_cli import kanban as cli, kanban_records_close as close
    from tests.hermes_cli.test_kanban_request_changes_coverage_journal import _coverage

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(cli, "_caller_session_id", lambda: None)
    tid = kb.create_task(conn, title="review", assignee="builder", close_when="merge")
    impl = kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, summary="ready", reviewer="human", expected_run_id=impl.current_run_id)
    monkeypatch.setattr(kb, "_operator_caller_profiles", lambda: {"apollo"})
    ok, why = kb.request_changes(conn, tid, reason="rework", claimer="apollo", operator="Apollo: rework", session_ref=None,
                                 coverage=_coverage(close_on="manual: acceptance pending"))
    assert ok, why
    assert close.close_condition(tid).kind == "manual"


def _snapshot(conn, tmp_path):
    with sqlite3.connect(tmp_path / "snapshot.db") as copy:
        conn.backup(copy)
    copy.close()
    return tmp_path / "snapshot.db"


def _recover(conn, snapshot):
    """Lose the board, rebuild it from the snapshot and the journal tail, and open it in place of the lost one."""
    from hermes_cli.kanban_journal_replay import replay_into

    result = replay_into("default", snapshot, snapshot.with_name("recovered.db"))
    recovered = sqlite3.connect(snapshot.with_name("recovered.db"))
    recovered.backup(conn)
    recovered.close()
    return result


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_replay_applies_an_explicit_close(conn, home, monkeypatch, tmp_path, mode):
    from hermes_cli.kanban_records_close import close_condition

    rec.switch(home, close=mode)
    tid = kb.create_task(conn, title="live", close_when="evidence: page loads")
    snapshot = _snapshot(conn, tmp_path)
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    before = close_condition(tid)
    assert _recover(conn, snapshot).closes_restored == 1
    assert close_condition(tid) == before
    assert (before.state, before.evidence, before.settled_by) == ("met", "page loaded", "apollo")


@pytest.mark.parametrize("mode", ["on", "shadow"])
def test_replay_applies_a_gate_and_an_offer(conn, home, monkeypatch, tmp_path, mode):
    from hermes_cli.kanban_records_close import close_condition

    rec.switch(home, close=mode)
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    # The snapshot never had this card: its comments stay lost, and their ids stay unused.
    newer = kb.create_task(conn, title="after the snapshot")
    for n in range(5):
        kb.add_comment(conn, newer, "worker", f"note {n}")
    with monkeypatch.context() as m:
        m.setattr(ident, "operator_label_proven", lambda name: True)
        kb.add_comment(conn, tid, "apollo", "close-on: page loads")
    monkeypatch.setattr(records, "caller_proof", lambda: ("worker", "worker_run"))
    monkeypatch.setattr(records, "own_run", lambda c, t: 10)
    assert _cli("records", "close", "met", tid, "HTTP 200") != 0
    before = close_condition(tid)
    assert (before.detail, before.state, before.evidence) == ("page loads", "open", "HTTP 200")
    _recover(conn, snapshot)
    assert close_condition(tid) == before
    assert [c.id for c in kb.list_comments(conn, tid)] == [before.comment_id]


def test_a_gate_after_the_replay_still_counts(conn, monkeypatch, tmp_path):
    from hermes_cli.kanban_records_close import close_condition

    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    newer = kb.create_task(conn, title="after the snapshot")
    for n in range(5):
        kb.add_comment(conn, newer, "worker", f"note {n}")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    kb.add_comment(conn, tid, "apollo", "close-on: page loads")
    assert _cli("records", "close", "met", tid, "loaded") == 0
    _recover(conn, snapshot)
    assert close_condition(tid).state == "met"
    kb.add_comment(conn, tid, "apollo", "close-on: manual: read again")
    assert (close_condition(tid).kind, close_condition(tid).state) == ("manual", "open")


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
def test_rolled_back_shadow_row_leaves_no_line(conn, home, monkeypatch, journal_mode):
    rec.switch(home, close="shadow")
    assert conn.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0] == journal_mode

    def full(*a):
        raise sqlite3.OperationalError("almost full")

    monkeypatch.setattr(records, "_leave_room", full)
    tid = kb.create_task(conn, title="full", close_when="manual")
    assert not conn.execute("SELECT 1 FROM close_conditions").fetchone()
    assert [r["kind"] for r in journal.read_entries("default") if r["task_id"] == tid] == ["created"]


def test_replay_into_a_board_without_the_table_says_so(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="old", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    with sqlite3.connect(snapshot) as old:
        old.execute("DROP TABLE close_conditions")
    old.close()
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    assert _cli("records", "close", "waive", tid, "cancelled") == 0
    result = _recover(conn, snapshot)
    assert (result.closes_restored, result.closes_dropped) == (0, 1)
    assert "0 close conditions restored (1 dropped)" in str(result)


def test_granted_settlement_outlives_the_grant(conn, monkeypatch):
    from agent.delegation_context import delegated_child_context
    from hermes_cli.kanban_records_close import close_condition

    monkeypatch.setattr(grants, "enabled", lambda: True)
    tid = kb.create_task(conn, title="live", close_when="manual")
    gid = grants.mint(conn, cards=[tid], by="apollo", parent_profiles=["apollo"], verbs=["release"],
                      child_session_ref=kb.derive_session_ref("child"), parent_model="same", child_model="same")["grant_id"]
    with delegated_child_context("child"):
        assert _cli("records", "close", "met", tid, "read", "--grant", gid) == 0
    settled = close_condition(tid)
    expiry = "UPDATE sign_grants SET created_at = ?, expires_at = ?"
    conn.execute(expiry, (settled.settled_at - 60, settled.settled_at + 1))
    monkeypatch.setattr(kb.time, "time", lambda: settled.settled_at + 7200.0)
    assert close_condition(tid) == settled
    conn.execute(expiry, (settled.settled_at - 60, settled.settled_at))   # expired when it was written
    with pytest.raises(records.RecordsUnreadable):
        close_condition(tid)


def test_replay_keeps_grant_proof_and_a_later_revocation(conn, monkeypatch, tmp_path):
    from agent.delegation_context import delegated_child_context
    from hermes_cli.kanban_records_close import close_condition

    monkeypatch.setattr(grants, "enabled", lambda: True)
    tid = kb.create_task(conn, title="live", close_when="manual")
    gid = grants.mint(conn, cards=[tid], by="apollo", parent_profiles=["apollo"], verbs=["release"],
                      child_session_ref=kb.derive_session_ref("child"), parent_model="same", child_model="same")["grant_id"]
    snapshot = _snapshot(conn, tmp_path)
    with delegated_child_context("child"):
        assert _cli("records", "close", "met", tid, "read", "--grant", gid) == 0
    settled = close_condition(tid)
    _recover(conn, snapshot)
    assert close_condition(tid) == settled and settled.proof == "grant"
    grants.revoke(conn, gid)
    _recover(conn, snapshot)
    with pytest.raises(records.RecordsUnreadable):
        close_condition(tid)


def test_off_writes_no_row_and_no_line(conn, home, monkeypatch):
    rec.switch(home, close="off")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    tid = kb.create_task(conn, title="off", close_when="manual")
    kb.add_comment(conn, tid, "apollo", "close-on: merged")
    assert _cli("records", "close", "met", tid, "read") == 1
    assert not conn.execute("SELECT 1 FROM close_conditions").fetchone()
    assert [r["kind"] for r in journal.read_entries("default")] == ["created", "commented", "comment_body"]


@pytest.mark.parametrize("journal_mode", ["wal", "delete"])
def test_refused_verb_leaves_no_line(conn, monkeypatch, journal_mode):
    assert conn.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0] == journal_mode
    tid = kb.create_task(conn, title="live", close_when="manual")
    with pytest.raises(RuntimeError), kb.write_txn(conn):
        close._journal(conn, tid)
        raise RuntimeError("refused")
    with kb.write_txn(conn):
        close._journal(conn, tid)
    lines = [r["payload"]["seq"] for r in journal.read_entries("default") if r["kind"] == close.JOURNAL_KIND]
    assert len(lines) == 2 and lines[-1] == close.close_condition(tid).seq


def test_replay_keeps_a_snapshot_row_newer_than_the_journal(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="evidence: page loads")
    monkeypatch.setattr(records, "caller_proof", lambda: ("worker", "worker_run"))
    monkeypatch.setattr(records, "own_run", lambda c, t: 10)
    with monkeypatch.context() as m:
        m.setenv(journal.JOURNAL_DISABLED_ENV, "off")
        assert _cli("records", "close", "met", tid, "HTTP 200") != 0
    before = close.close_condition(tid)
    assert before.evidence == "HTTP 200"
    # The line of the create is in the snapshot's last second, so the watermark lets it through.
    assert _recover(conn, _snapshot(conn, tmp_path)).closes_restored == 0
    assert close.close_condition(tid) == before
    assert _cli("records", "close", "met", tid, "HTTP 204") != 0
    assert close.close_condition(tid).seq > before.seq


def _close_events(conn):
    return [json.loads(r[0]) for r in conn.execute("SELECT payload FROM task_events WHERE kind='close_record' ORDER BY id")]


def test_replay_keeps_what_a_close_covers(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    newer = kb.create_task(conn, title="after the snapshot")
    kb.add_comment(conn, newer, "worker", "lost")
    covered = kb.add_comment(conn, tid, "apollo", "covered")
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    assert _cli("records", "close", "waive", tid, "cancelled") == 0
    later = kb.add_comment(conn, tid, "apollo", "later")
    entries = list(journal.read_entries("default"))   # request_changes journals its comment after its commit
    late = [r for r in entries if r["kind"] == "comment_body" and r["payload"]["body"] == "covered"]
    monkeypatch.setattr(journal, "read_entries", lambda board: [r for r in entries if r not in late] + late)
    _recover(conn, snapshot)
    assert {c.body: c.id for c in kb.list_comments(conn, tid)} == {"covered": covered, "later": later}
    assert covered <= _close_events(conn)[0]["through_comment"] < later


def test_second_recovery_does_not_mix_up_comments(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    newer = kb.create_task(conn, title="after the snapshot")
    kb.add_comment(conn, newer, "worker", "lost")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    gate = kb.add_comment(conn, tid, "apollo", "close-on: page loads")
    kb.add_comment(conn, newer, "worker", "lost, the newest id of the board")
    _recover(conn, snapshot)
    note = kb.add_comment(conn, tid, "worker", "an ordinary note")
    _recover(conn, snapshot)
    assert {c.body: c.id for c in kb.list_comments(conn, tid)} == {"close-on: page loads": gate, "an ordinary note": note}
    assert close.close_condition(tid).comment_id == gate


def test_same_second_twin_comment_stays_covered(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    now = int(kb.time.time()) + 5
    monkeypatch.setattr(kb.time, "time", lambda: now + 0.5)
    first = kb.add_comment(conn, tid, "apollo", "looks fine")
    assert _cli("records", "close", "met", tid, "read") == 0
    twin = kb.add_comment(conn, tid, "apollo", "looks fine")
    _recover(conn, snapshot)
    assert [c.id for c in kb.list_comments(conn, tid)] == [first, twin]
    assert _close_events(conn)[0]["through_comment"] == first
    assert kb.add_comment(conn, tid, "apollo", "close-on: manual: read again") > twin
    assert close.close_condition(tid).state == "open"


def test_replay_keeps_both_comments_that_had_one_id(conn, tmp_path):
    tid = kb.create_task(conn, title="live")
    snapshot = _snapshot(conn, tmp_path)
    first = kb.add_comment(conn, tid, "worker", "before the loss")
    with sqlite3.connect(snapshot) as copy:
        copy.backup(conn)   # restored without its journal
    copy.close()
    assert kb.add_comment(conn, tid, "worker", "after it") == first
    _recover(conn, snapshot)
    assert [c.body for c in kb.list_comments(conn, tid)] == ["before the loss", "after it"]


def test_an_id_two_histories_used_does_not_move_a_later_gate(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    first = kb.add_comment(conn, tid, "worker", "before the loss")
    with sqlite3.connect(snapshot) as copy:
        copy.backup(conn)   # restored without its journal
    copy.close()
    assert kb.add_comment(conn, tid, "worker", "after it") == first
    gate = kb.add_comment(conn, tid, "apollo", "close-on: page loads")
    assert _cli("records", "close", "met", tid, "loaded") == 0
    before = close.close_condition(tid)
    _recover(conn, snapshot)
    ids = {c.body: c.id for c in kb.list_comments(conn, tid)}
    assert (ids["before the loss"], ids["close-on: page loads"]) == (first, gate)
    assert ids["after it"] > gate
    assert close.close_condition(tid) == before and before.comment_id == gate
    assert _close_events(conn)[0]["through_comment"] == gate


def test_replay_keeps_a_gate_posted_twice_in_one_second(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    now = int(kb.time.time()) + 5
    monkeypatch.setattr(kb.time, "time", lambda: now + 0.5)
    snapshot = _snapshot(conn, tmp_path)
    ids = [kb.add_comment(conn, tid, "apollo", "close-on: page loads") for _ in range(2)]
    before = close.close_condition(tid)
    assert before.comment_id == ids[1]
    _recover(conn, snapshot)
    assert [c.id for c in kb.list_comments(conn, tid)] == ids
    assert close.close_condition(tid) == before
    _recover(conn, _snapshot(conn, tmp_path))   # both are in this snapshot, in its last second: none comes twice
    assert [c.id for c in kb.list_comments(conn, tid)] == ids


def test_replay_restores_each_close_event_of_one_second(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    now = int(kb.time.time()) + 5
    monkeypatch.setattr(kb.time, "time", lambda: now + 0.5)
    assert _cli("records", "close", "set", tid, "evidence: page loads") == 0
    snapshot = _snapshot(conn, tmp_path)   # has the first of the four, and its second
    assert _cli("records", "close", "set", tid, "evidence: page is fast") == 0
    assert _cli("records", "close", "set", tid, "manual") == 0
    assert _cli("records", "close", "met", tid, "read") == 0
    before = _close_events(conn)
    assert [e["action"] for e in before] == ["set", "set", "set", "met"]
    _recover(conn, snapshot)
    assert _close_events(conn) == before
    assert close.close_condition(tid).state == "met"


def test_board_from_before_the_row_version(conn, monkeypatch, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    conn.execute("ALTER TABLE close_conditions DROP COLUMN seq")
    assert close.close_condition(tid).state == "open"   # a read migrates nothing
    snapshot = _snapshot(conn, tmp_path)
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    kb.init_db()
    assert _cli("records", "close", "met", tid, "read") == 0
    assert close.close_condition(tid).seq
    assert _recover(conn, snapshot).closes_restored == 1
    assert close.close_condition(tid).state == "met"


@pytest.mark.parametrize("version", [True, False])
def test_a_gate_rebuilt_from_its_comment(conn, monkeypatch, tmp_path, version):
    """The switch was off when the comment came, so it has no close line and replay reads the gate out of its text."""
    from hermes_cli.kanban_journal_replay import replay_into

    tid = kb.create_task(conn, title="live", close_when="merge")
    if not version:   # a snapshot from before the column
        conn.execute("ALTER TABLE close_conditions DROP COLUMN seq")
    snapshot = _snapshot(conn, tmp_path)
    journal.append("default", tid, "comment_body", {"comment_id": 7, "author": "apollo", "actor_proof": "gateway",
                                                    "body": "close-on: page loads\nOPERATOR OVERRIDE: round cap"})
    lines = list(journal.read_entries("default"))
    result = replay_into("default", snapshot, tmp_path / "recovered.db", since=lines[-1]["ts"] - 1e-6)
    assert (result.comments_restored, result.comment_record_failures) == (1, 0)
    assert list(journal.read_entries("default")) == lines   # a recovery adds nothing to the journal it reads
    with sqlite3.connect(tmp_path / "recovered.db") as db:
        assert db.execute("SELECT detail, proof, comment_id FROM close_conditions").fetchall() == [("page loads", "rebuilt", 7)]
        assert db.execute("SELECT count(*) FROM decisions").fetchone() == (1,)
    db.close()


def test_replay_applies_a_close_written_while_the_clock_was_set_back(conn, monkeypatch, tmp_path):
    """Prism 32d81436b704: the line is older than the snapshot's newest second, and stands after it in the file."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    now = int(kb.time.time()) + 5

    def clock(at):
        monkeypatch.setattr(kb.time, "time", lambda: at)
        monkeypatch.setattr(kb.time, "time_ns", lambda: int(at * 10**9))

    clock(now + 0.5)
    tid = kb.create_task(conn, title="live", close_when="evidence: page loads")
    snapshot = _snapshot(conn, tmp_path)
    clock(now - 0.5)
    kb.add_comment(conn, tid, "worker", "it loads")
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    before, events = close.close_condition(tid), _close_events(conn)
    if (before.state, len(events)) != ("met", 1):
        raise RuntimeError("the live board must be met before the recovery")   # not the expected failure
    _recover(conn, snapshot)
    assert (close.close_condition(tid), _close_events(conn)) == (before, events)
    assert [c.body for c in kb.list_comments(conn, tid)] == ["it loads"]


@pytest.mark.parametrize("journaled", [True, False])
def test_a_lost_close_stays_lost_with_the_clock_set_back(conn, monkeypatch, tmp_path, journaled):
    """The board was restored without its journal and used again. The lost close stands before what came next, and when
    the journal was off then, nothing tells the two histories apart but the time."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    now = int(kb.time.time()) + 5
    monkeypatch.setattr(kb.time, "time", lambda: now + 0.5)
    tid = kb.create_task(conn, title="live", close_when="evidence: page loads")
    first = _snapshot(conn, tmp_path)
    monkeypatch.setattr(kb.time, "time", lambda: now - 9.5)
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    with sqlite3.connect(first) as copy:
        copy.backup(conn)
    copy.close()
    with monkeypatch.context() as m:
        if not journaled:
            m.setenv(journal.JOURNAL_DISABLED_ENV, "off")
        kb.add_comment(conn, tid, "worker", "still working on it")
    _recover(conn, _snapshot(conn, tmp_path))
    assert close.close_condition(tid).state == "open" and not _close_events(conn)
    assert [c.body for c in kb.list_comments(conn, tid)] == ["still working on it"]


def test_a_comment_an_older_replay_renumbered_does_not_come_twice(conn, monkeypatch, tmp_path):
    now = int(kb.time.time()) + 5
    monkeypatch.setattr(kb.time, "time", lambda: now + 0.5)
    tid, lost = kb.create_task(conn, title="live"), kb.create_task(conn, title="lost")
    for n in range(3):
        kb.add_comment(conn, lost, "worker", f"note {n}")
    cid = kb.add_comment(conn, tid, "worker", "looks fine")
    conn.execute("DELETE FROM task_comments WHERE task_id=?", (lost,))
    conn.execute("UPDATE task_comments SET id=1 WHERE id=?", (cid,))   # as a replay before #2306 left it
    snapshot = _snapshot(conn, tmp_path)
    twin = kb.add_comment(conn, tid, "worker", "looks fine")   # a second post in that second is no copy
    _recover(conn, snapshot)
    assert [c.id for c in kb.list_comments(conn, tid)] == [1, twin]


@pytest.fixture
def clock(monkeypatch):
    """Sets the wall clock to ``at`` seconds from a whole second a little ahead."""
    now = int(kb.time.time()) + 5

    def to(at):
        monkeypatch.setattr(kb.time, "time", lambda: now + at)
        monkeypatch.setattr(kb.time, "time_ns", lambda: now * 10**9 + int(at * 10**9))
    return to


def test_a_repeated_close_event_does_not_hide_the_close_before_it(conn, monkeypatch, tmp_path, clock):
    """Prism 06c68b23dbb3: the second ``set`` writes the same event in the same second, and is not in the snapshot."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(10.5)
    one, two = (kb.create_task(conn, title=t, close_when="evidence: page loads") for t in ("one", "two"))
    clock(0.1)
    assert _cli("records", "close", "set", one, "manual") == 0
    snapshot = _snapshot(conn, tmp_path)
    clock(0.2)
    assert _cli("records", "close", "met", two, "read") == 0
    clock(0.3)
    assert _cli("records", "close", "set", one, "evidence: page is fast") == 0
    before, events = [close.close_condition(t) for t in (one, two)], _close_events(conn)
    _recover(conn, snapshot)
    assert [close.close_condition(t) for t in (one, two)] == before
    assert _close_events(conn) == events


def test_a_post_the_journal_missed_is_not_a_copy_of_the_next_one(conn, monkeypatch, tmp_path, clock):
    """Prism 5b1cd543fcc7: the snapshot's comment has no line since the journal was off, not since it was renumbered."""
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    clock(0.1)
    tid = kb.create_task(conn, title="live", close_when="manual")
    with monkeypatch.context() as m:
        m.setenv(journal.JOURNAL_DISABLED_ENV, "off")
        first = kb.add_comment(conn, tid, "apollo", "close-on: page loads")
    snapshot = _snapshot(conn, tmp_path)
    clock(0.7)
    second = kb.add_comment(conn, tid, "apollo", "close-on: page loads")
    assert close.close_condition(tid).comment_id == second
    _recover(conn, snapshot)
    assert [c.id for c in kb.list_comments(conn, tid)] == [first, second]
    assert close.close_condition(tid).comment_id == second


def _back_to(conn, snapshot):
    """Restore the live board without its journal."""
    with sqlite3.connect(snapshot) as copy:
        copy.backup(conn)
    copy.close()


@pytest.mark.parametrize("first, again", [("comment", "comment"), ("set", "set")])
def test_an_equal_event_of_a_lost_history_is_not_the_end_of_the_snapshot(
        conn, monkeypatch, tmp_path, clock, first, again):
    """Prism 139c874fa19c and 5b1cd543fcc7: card, kind, second, payload and comment id are all the same."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))

    def write(what):
        if what == "set":
            assert _cli("records", "close", "set", other, "manual") == 0
        else:
            kb.add_comment(conn, other, "worker", "looks fine")

    clock(10.5)
    tid, other = (kb.create_task(conn, title=t, close_when="evidence: page loads") for t in ("one", "two"))
    old = _snapshot(conn, tmp_path)
    clock(0.5)
    write(first)
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    _back_to(conn, old)
    with monkeypatch.context() as m:
        if again == "set":
            m.setenv(journal.JOURNAL_DISABLED_ENV, "off")
        write(again)
    before = [close.close_condition(t) for t in (tid, other)]
    assert before[0].state == "open"
    _recover(conn, _snapshot(conn, tmp_path))
    assert [close.close_condition(t) for t in (tid, other)] == before


def test_a_renumbered_comment_does_not_hide_a_later_equal_post(conn, tmp_path, clock):
    """Prism 6322b0c2df80: the line of the copy is in the snapshot's part of the journal, so replay skips it."""
    clock(0.5)
    tid, lost = kb.create_task(conn, title="live"), kb.create_task(conn, title="lost")
    for n in range(3):
        kb.add_comment(conn, lost, "worker", f"note {n}")
    cid = kb.add_comment(conn, tid, "worker", "looks fine")
    conn.execute("DELETE FROM task_comments WHERE task_id=?", (lost,))
    conn.execute("UPDATE task_comments SET id=1 WHERE id=?", (cid,))   # as a replay before #2306 left it
    clock(10.5)
    kb.create_task(conn, title="later")
    snapshot = _snapshot(conn, tmp_path)
    clock(0.5)
    twin = kb.add_comment(conn, tid, "worker", "looks fine")
    _recover(conn, snapshot)
    assert [c.id for c in kb.list_comments(conn, tid)] == [1, twin]


def test_a_comment_whose_event_names_no_id_does_not_hide_a_later_equal_post(conn, monkeypatch, tmp_path, clock):
    """Prism caef76f7ad38: the event of a send-back's review_coverage comment has only its author and length."""
    clock(0.1)
    tid = kb.create_task(conn, title="live")
    with monkeypatch.context() as m:
        m.setenv(journal.JOURNAL_DISABLED_ENV, "off")
        first = kb.add_comment(conn, tid, "worker", "looks fine")
    conn.execute("UPDATE task_events SET payload=json_remove(payload, '$.comment_id') WHERE kind='commented'")
    snapshot = _snapshot(conn, tmp_path)
    clock(0.7)
    second = kb.add_comment(conn, tid, "worker", "looks fine")
    _recover(conn, snapshot)
    assert [c.id for c in kb.list_comments(conn, tid)] == [first, second]


def test_a_recovered_board_can_be_the_next_snapshot(conn, monkeypatch, tmp_path, clock):
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(10.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    assert _cli("records", "close", "set", tid, "evidence: page loads") == 0
    _recover(conn, snapshot)
    snapshot = _snapshot(conn, tmp_path)
    clock(0.5)
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    before, events = close.close_condition(tid), _close_events(conn)
    _recover(conn, snapshot)
    assert (close.close_condition(tid), _close_events(conn)) == (before, events) and len(events) == 2


def test_close_events_keep_their_order_when_the_clock_was_set_back(conn, monkeypatch, tmp_path, clock):
    """Prism 5c01f2bbce9e: the newest close event by id says which comments a close covers."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(10.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    clock(11.5)
    assert _cli("records", "close", "set", tid, "evidence: page loads") == 0
    covered = kb.add_comment(conn, tid, "worker", "it loads")
    clock(0.5)
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    before = _close_events(conn)
    assert [(e["action"], e["through_comment"]) for e in before] == [("set", 0), ("met", covered)]
    _recover(conn, snapshot)
    assert _close_events(conn) == before


def _rewrite_lines(change):
    """Put the journal file down again as ``change`` leaves the list of its records."""
    path = journal.journal_path("default")
    lines = change([json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line])
    path.write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")


def test_a_line_that_reached_the_file_late_does_not_hide_the_close_after_it(conn, monkeypatch, tmp_path, clock):
    """Prism 758c7225212a: event A is in the snapshot, and its line got into the file behind the one of close B."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(10.5)
    tid = kb.create_task(conn, title="live", close_when="evidence: page loads")
    late = kb.create_task(conn, title="its line is late")
    snapshot = _snapshot(conn, tmp_path)
    clock(0.5)
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    before, events = close.close_condition(tid), _close_events(conn)
    _rewrite_lines(lambda lines: sorted(lines, key=lambda r: r["task_id"] == late))
    _recover(conn, snapshot)
    assert (close.close_condition(tid), _close_events(conn)) == (before, events) and before.state == "met"


def test_a_lost_close_stays_lost_when_its_time_is_ahead_of_the_board(conn, monkeypatch, tmp_path, clock):
    """Prism a55a7f73c9fc: restored without its journal, then used with the clock set back."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(0.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    old = _snapshot(conn, tmp_path)
    clock(10.5)
    assert _cli("records", "close", "met", tid, "read") == 0
    _back_to(conn, old)
    clock(-9.5)
    kb.add_comment(conn, tid, "worker", "still working on it")
    snapshot = _snapshot(conn, tmp_path)
    later = kb.add_comment(conn, tid, "worker", "after the snapshot")
    _recover(conn, snapshot)
    assert close.close_condition(tid).state == "open" and not _close_events(conn)
    assert kb.list_comments(conn, tid)[-1].id == later


@pytest.mark.parametrize("in_snapshot", [False, True])
def test_close_events_of_a_build_without_line_ids_all_come_back(conn, monkeypatch, tmp_path, clock, in_snapshot):
    """Prism d5d46a849bd9: one second has a ``set``, a comment and the ``met`` that covers it."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(0.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    clock(5.5)
    assert _cli("records", "close", "set", tid, "evidence: page loads") == 0
    conn.execute("UPDATE task_events SET line_id=NULL")
    if in_snapshot:
        snapshot = _snapshot(conn, tmp_path)
    kb.add_comment(conn, tid, "worker", "it loads")
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    before = _close_events(conn)
    assert [e["action"] for e in before] == ["set", "met"]
    _rewrite_lines(lambda lines: [{k: v for k, v in r.items() if k not in ("line_id", "mono")} for r in lines])
    for _ in range(2):   # the recovered board is a good snapshot too
        _recover(conn, snapshot)
        assert _close_events(conn) == before
        snapshot = _snapshot(conn, tmp_path)


def test_a_post_whose_id_another_card_has_is_not_a_copy_of_an_equal_one(conn, tmp_path, clock):
    """Prism 5b1cd543fcc7: id 1 is on the other card, and an equal comment, with its own event, has id 2."""
    clock(0.5)
    tid, other = kb.create_task(conn, title="live"), kb.create_task(conn, title="other")
    old = _snapshot(conn, tmp_path)
    clock(5.5)
    lost = kb.add_comment(conn, tid, "worker", "looks fine")
    _back_to(conn, old)
    assert kb.add_comment(conn, other, "worker", "unrelated") == lost
    second = kb.add_comment(conn, tid, "worker", "looks fine")
    snapshot = _snapshot(conn, tmp_path)
    # A build without ``mono`` wrote them, so the time brings the lost post back.
    _rewrite_lines(lambda lines: [{k: v for k, v in r.items() if k != "mono"} for r in lines])
    for _ in range(2):
        _recover(conn, snapshot)
        assert [c.body for c in kb.list_comments(conn, tid)] == ["looks fine"] * 2
        assert second in [c.id for c in kb.list_comments(conn, tid)]
        snapshot = _snapshot(conn, tmp_path)


def test_each_post_of_one_second_keeps_its_event(conn, tmp_path, clock):
    """Prism 0274ec72c300: the second post is in the second of the first one, which the snapshot has."""
    clock(0.2)
    tid = kb.create_task(conn, title="live")
    kb.add_comment(conn, tid, "worker", "first")
    clock(10.5)
    kb.create_task(conn, title="other")
    snapshot = _snapshot(conn, tmp_path)
    clock(0.7)
    kb.add_comment(conn, tid, "worker", "second")
    ids = [c.id for c in kb.list_comments(conn, tid)]
    sql = "SELECT json_extract(payload, '$.comment_id') FROM task_events WHERE kind='commented' ORDER BY id"
    for _ in range(2):
        _recover(conn, snapshot)
        assert [c.id for c in kb.list_comments(conn, tid)] == ids
        assert [r[0] for r in conn.execute(sql)] == ids
        snapshot = _snapshot(conn, tmp_path)


def test_a_close_line_that_waited_for_the_commit_does_not_hide_a_later_comment(conn, monkeypatch, tmp_path, clock):
    """Prism 29f10c01edb7: another process writes between the COMMIT of a close and the write of its line."""
    from hermes_cli import kanban_db_connect as dbc

    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(0.5)
    tid, other = kb.create_task(conn, title="live", close_when="manual"), kb.create_task(conn, title="other")
    run, taken = dbc._post_commit_run, []

    def paused(c):
        if c is not conn and not taken:
            taken.append(_snapshot(conn, tmp_path))
            clock(1.5)
            kb.add_comment(conn, other, "worker", "after the snapshot")
        run(c)

    monkeypatch.setattr(dbc, "_post_commit_run", paused)
    assert _cli("records", "close", "met", tid, "read") == 0
    events = [e.kind for e in kb.list_events(conn, other)]
    _recover(conn, taken[0])
    assert [c.body for c in kb.list_comments(conn, other)] == ["after the snapshot"]
    assert [e.kind for e in kb.list_events(conn, other)] == events
    assert close.close_condition(tid).state == "met"


def test_the_event_of_a_renumbered_comment_names_its_new_id(conn, tmp_path, clock):
    """Prism dd14857b159d: two posts of one id on one card, and the id on another card."""
    clock(0.5)
    tid, other = kb.create_task(conn, title="live"), kb.create_task(conn, title="other")
    old = _snapshot(conn, tmp_path)
    clock(5.5)
    ids = []
    for card, body in ((tid, "one"), (tid, "two"), (other, "three")):
        _back_to(conn, old)
        ids.append(kb.add_comment(conn, card, "worker", body))
    assert len(set(ids)) == 1
    snapshot = old
    for _ in range(2):   # the recovered board is a good snapshot too
        _recover(conn, snapshot)
        assert [[c.body for c in kb.list_comments(conn, t)] for t in (tid, other)] == [["one", "two"], ["three"]]
        for card in (tid, other):
            assert [e.payload["comment_id"] for e in kb.list_events(conn, card) if e.kind == "commented"] == [
                c.id for c in kb.list_comments(conn, card)]
        snapshot = _snapshot(conn, tmp_path)


@pytest.mark.parametrize("second", [1.2, -3600])
def test_events_keep_their_order_when_the_clock_was_set_back(conn, tmp_path, clock, second):
    """Prism 2365e8fb297a: the clock goes back between two posts, within one second or by an hour."""
    clock(0.5)
    tid = kb.create_task(conn, title="live")
    snapshot = _snapshot(conn, tmp_path)
    clock(1.8)
    first = kb.add_comment(conn, tid, "worker", "first")
    clock(second)
    again = kb.add_comment(conn, tid, "worker", "second")
    _recover(conn, snapshot)
    rows = conn.execute("SELECT json_extract(payload, '$.comment_id') FROM task_events WHERE kind='commented' ORDER BY id")
    assert [r[0] for r in rows] == [first, again]


@pytest.mark.parametrize("again", [("set", "evidence: page loads"), ("met", "read again")])
def test_a_close_of_the_same_version_in_another_history_is_not_the_end_of_the_snapshot(
        conn, monkeypatch, tmp_path, clock, again):
    """Prism 0826817851d2: restored without its journal, and closed again with the clock set back."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    monkeypatch.setattr(close.secrets, "randbelow", lambda n: 0)   # as a build without the random step wrote it
    clock(10.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    old = _snapshot(conn, tmp_path).rename(tmp_path / "old.db")
    clock(5.5)
    assert _cli("records", "close", "met", tid, "read") == 0
    snapshot, version = _snapshot(conn, tmp_path), close.close_condition(tid).seq
    _back_to(conn, old)
    clock(7.5)
    kb.add_comment(conn, tid, "worker", "between the two closes")
    assert _cli("records", "close", again[0], tid, again[1]) == 0
    before = close.close_condition(tid)
    if before.seq != version:
        raise RuntimeError("the two closes must have the same version")   # not the expected failure
    for _ in range(2):   # the recovered board is a good snapshot too
        _recover(conn, snapshot)
        assert [c.body for c in kb.list_comments(conn, tid)] == ["between the two closes"]
        assert [e["action"] for e in _close_events(conn)] == ["met", again[0]]
        assert close.close_condition(tid) == before
        snapshot = _snapshot(conn, tmp_path)


def test_an_equal_settlement_in_another_history_is_not_the_end_of_the_snapshot(conn, monkeypatch, tmp_path, clock):
    """Prism f48e47653003: same words, same second, and the clock is behind the row both histories start from."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(10.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    old = _snapshot(conn, tmp_path).rename(tmp_path / "old.db")
    clock(0.1)
    assert _cli("records", "close", "met", tid, "verified") == 0
    snapshot = _snapshot(conn, tmp_path)
    _back_to(conn, old)
    clock(0.8)
    kb.add_comment(conn, tid, "worker", "second check")
    assert _cli("records", "close", "met", tid, "verified") == 0
    before = close.close_condition(tid)
    _recover(conn, snapshot)
    assert [c.body for c in kb.list_comments(conn, tid)] == ["second check"]
    assert close.close_condition(tid) == before


def test_a_later_close_with_a_lower_version_replaces_the_snapshots(conn, monkeypatch, tmp_path, clock):
    """Prism 0e4814557cb4: restored without its journal, and the clock set back before the other close."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(10.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    old = _snapshot(conn, tmp_path).rename(tmp_path / "old.db")
    clock(110.5)
    assert _cli("records", "close", "met", tid, "yes") == 0
    snapshot, version = _snapshot(conn, tmp_path), close.close_condition(tid).seq
    _back_to(conn, old)
    clock(0.5)
    assert _cli("records", "close", "waive", tid, "no") == 0
    before = close.close_condition(tid)
    assert before.state == "waived" and before.seq < version
    for _ in range(2):   # the recovered board is a good snapshot too
        _recover(conn, snapshot)
        assert close.close_condition(tid) == before
        snapshot = _snapshot(conn, tmp_path)


def _raw_event(conn, tid):
    """As the scripts outside this repository write one."""
    conn.execute("INSERT INTO task_events(task_id, kind, payload, created_at) VALUES(?, 'mechanical_wake', '{}', ?)",
                 (tid, int(kb.time.time())))


def test_an_event_without_a_line_does_not_hide_what_came_after_it(conn, monkeypatch, tmp_path, clock):
    """Prism 32b51a38797e: it is the snapshot's newest event, and then the clock is set back."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    clock(10.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    _raw_event(conn, tid)
    snapshot = _snapshot(conn, tmp_path)
    clock(0.5)
    kb.add_comment(conn, tid, "worker", "late")
    assert _cli("records", "close", "waive", tid, "no") == 0
    before = close.close_condition(tid)
    _recover(conn, snapshot)
    assert [c.body for c in kb.list_comments(conn, tid)] == ["late"]
    assert close.close_condition(tid) == before and before.state == "waived"


def _recovered_events(conn, snapshot):
    _recover(conn, snapshot)
    return [(r[0], json.loads(r[1] or "{}")) for r in conn.execute(
        "SELECT kind, payload FROM task_events WHERE kind IN ('mechanical_wake', 'x', 'y') ORDER BY id")]


@pytest.mark.parametrize("bad", ["{not json", "[1]", "[" * 100_000, "", "null"],
                         ids=["torn", "a list", "deep", "empty", "null"])
def test_a_raw_payload_that_is_no_object_keeps_its_line_and_the_next_events(conn, tmp_path, bad):
    """Prism c1c8d54a3441: the one event stopped the scan, and every raw event behind it was lost too."""
    tid = kb.create_task(conn, title="live")
    snapshot = _snapshot(conn, tmp_path)
    with kb.write_txn(conn):
        conn.execute("INSERT INTO task_events(task_id, kind, payload, created_at) VALUES(?, 'x', ?, 7)", (tid, bad))
        _raw_event(conn, tid)
    assert _recovered_events(conn, snapshot) == [("x", {"unreadable_payload": bad}), ("mechanical_wake", {})]


def test_an_unreadable_raw_placement_does_not_replace_the_runs_placeholder(conn, tmp_path):
    """Prism c8ef3f837472: the placeholder's host was overwritten, and the raw event had no row of its own."""
    tid = kb.create_task(conn, title="live")
    add = "INSERT INTO task_events(task_id, run_id, kind, payload, created_at) VALUES(?, 77, 'placement', ?, 7)"
    placeholder = '{"reason": "unrecorded", "host": "worker-a"}'
    with kb.write_txn(conn):
        conn.execute(add, (tid, placeholder))
    snapshot = _snapshot(conn, tmp_path)
    with kb.write_txn(conn):
        conn.execute(add, (tid, "{not json"))
    _recover(conn, snapshot)
    rows = conn.execute("SELECT payload FROM task_events WHERE kind = 'placement' ORDER BY id").fetchall()
    assert [json.loads(r[0]) for r in rows] == [json.loads(placeholder), {"unreadable_payload": "{not json"}]


@pytest.mark.parametrize("held", [lambda conn: contextlib.nullcontext(), records.journal_at_commit])
@pytest.mark.parametrize("boot", ["a", ""])
def test_raw_and_other_events_of_one_transaction_come_back_in_their_order(conn, monkeypatch, tmp_path, held, boot):
    """Prism 85a2ff3f0547: the raw ones got their lines at the end, so they came back behind the others."""
    monkeypatch.setattr(journal, "_boot", lambda: boot)
    tid = kb.create_task(conn, title="live")
    snapshot = _snapshot(conn, tmp_path)
    with held(conn), kb.write_txn(conn):
        _raw_event(conn, tid)
        _raw_event(conn, tid)
        kb._append_event(conn, tid, "x")
        _raw_event(conn, tid)
        kb._append_event(conn, tid, "y")
        _raw_event(conn, tid)
    wake = "mechanical_wake"
    assert [k for k, _ in _recovered_events(conn, snapshot)] == [wake, wake, "x", wake, "y", wake]


def _adopted_event(conn, tid):
    """The handoff takes over the event that the trigger wrote, and keeps its second."""
    kb._append_event(conn, tid, "review_requested", {"summary": "done"})


@pytest.mark.parametrize("at_the_end", [lambda conn, tid: None, _adopted_event])
def test_a_slow_transaction_does_not_hide_what_came_after_an_event_without_a_line(
        conn, monkeypatch, tmp_path, clock, at_the_end):
    """Prism 1c83ffcf4c8f: the last event with a line got it ten seconds after its own second."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    mono = [0]
    monkeypatch.setattr(journal, "monotonic", lambda: ["a", mono[0] * 10**9])

    def at(wall, since_boot):
        clock(wall)
        mono[0] = since_boot
    at(0.5, 0)
    tid = kb.create_task(conn, title="live", close_when="manual")
    at(10.5, 10)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        at(20.5, 20)
        at_the_end(conn, tid)
    at(21.5, 21)
    _raw_event(conn, tid)
    snapshot = _snapshot(conn, tmp_path)
    at(5.5, 22)
    kb.add_comment(conn, tid, "worker", "late")
    at(6.5, 23)
    assert _cli("records", "close", "waive", tid, "no") == 0
    before = close.close_condition(tid)
    _recover(conn, snapshot)
    assert [c.body for c in kb.list_comments(conn, tid)] == ["late"]
    assert close.close_condition(tid) == before and before.state == "waived"


@pytest.mark.parametrize("boots", [["a"], ["a", "b"]])
def test_an_event_without_a_line_does_not_bring_back_a_lost_close(conn, monkeypatch, tmp_path, clock, boots):
    """Only the second of that event tells the lost close from a new one, also after a reboot (Prism 1c83ffcf4c8f)."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    mono = iter(range(0, 10**12, 10**10))   # ten seconds from line to line
    monkeypatch.setattr(journal, "monotonic", lambda: [boots[0], next(mono)])
    clock(0.5)
    tid = kb.create_task(conn, title="live", close_when="manual")
    old = _snapshot(conn, tmp_path).rename(tmp_path / "old.db")
    monkeypatch.setattr(journal, "monotonic", lambda: [boots[-1], next(mono)])
    clock(20.5)
    assert _cli("records", "close", "met", tid, "read") == 0
    _back_to(conn, old)
    clock(300.5)
    _raw_event(conn, tid)
    _recover(conn, _snapshot(conn, tmp_path))
    assert close.close_condition(tid).state == "open" and not _close_events(conn)


def _status_move(conn, tid):
    from hermes_cli.kanban_status_move import _set_status_direct

    assert _set_status_direct(conn, tid, "todo")


def _raw_entry_into_review(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))


def _raw_entry_in_a_verb_that_writes_records(conn, tid):
    with records.journal_at_commit(conn), kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))


def _raw_ready_for_a_person(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready', assignee='human:apollo' WHERE id=?", (tid,))


def _repair(conn, tid):
    from hermes_cli.kanban_lifecycle_repair import repair

    conn.execute("UPDATE tasks SET status='blocked', block_kind=NULL WHERE id=?", (tid,))
    assert repair(conn, apply=True)["before"] == 1


@pytest.mark.parametrize("write, kinds", [
    (_status_move, ["status"]), (_raw_entry_into_review, ["review_requested"]),
    (_raw_entry_in_a_verb_that_writes_records, ["review_requested"]),
    (_raw_ready_for_a_person, ["needs_operator"]), (_repair, ["blocked", "lifecycle_repaired"])])
def test_an_event_from_raw_sql_has_a_journal_line(conn, tmp_path, write, kinds):
    """Prism 32b51a38797e: the writers here that do not go through ``_append_event``."""
    tid = kb.create_task(conn, title="live", assignee="worker")
    snapshot, last = _snapshot(conn, tmp_path), conn.execute("SELECT max(id) FROM task_events").fetchone()[0]
    write(conn, tid)

    def events():
        return [tuple(r) for r in conn.execute("SELECT kind, payload, created_at, line_id FROM task_events WHERE id > ? "
                                               "ORDER BY id", (last,))]
    before = events()
    assert [e[0] for e in before] == kinds
    lines = [r["line_id"] for r in journal.read_entries("default") if r.get("line_id")]
    assert [e[3] for e in before] == lines[-len(kinds):]
    _recover(conn, snapshot)
    assert [(k, json.loads(p), *rest) for k, p, *rest in events()] == [(k, json.loads(p), *rest) for k, p, *rest in before]


def test_replay_into_a_board_with_the_linear_checkpoint_triggers(conn, monkeypatch, tmp_path):
    """SQLite cannot even prepare a write on such a board without the function its triggers call."""
    from hermes_cli import kanban_linear_checkpoint as checkpoint
    from hermes_cli.kanban_journal_replay import replay_into

    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    tid = kb.create_task(conn, title="live", close_when="manual")
    snapshot = _snapshot(conn, tmp_path)
    with sqlite3.connect(snapshot) as db:
        db.execute(f"CREATE TABLE {checkpoint.TABLE}(incarnation TEXT, scope TEXT)")
        db.execute(f"INSERT INTO {checkpoint.TABLE} VALUES('one', '[]')")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        made = [db.execute(sql) for name, sql in checkpoint.TRIGGERS.items()
                if name.removeprefix("kanban_checkpoint_").rpartition("_")[0] in tables]
        assert made
        with pytest.raises(sqlite3.OperationalError, match="checkpoint_dirty"):
            db.execute("DELETE FROM task_comments")
    db.close()
    kb.add_comment(conn, tid, "worker", "after the snapshot")
    assert _cli("records", "close", "met", tid, "read") == 0
    result = replay_into("default", snapshot, tmp_path / "recovered.db")
    assert (result.comments_restored, result.closes_restored) == (1, 1)


def test_an_older_build_reads_a_board_a_newer_one_opened(conn, monkeypatch):
    from hermes_cli import kanban_db_waits as waits, kanban_records_decisions as decisions
    from hermes_cli import kanban_records_pr_state as state, kanban_records_prs as prs, kanban_run_workers as workers

    tid = kb.create_task(conn, title="live", close_when="manual")
    pr = {"repo": "a/b", "number": 1}
    for table, row in {
        "card_prs": {**pr, "task_id": tid, "role": "implements", "source": "verb", "created_at": 1},
        "pr_holds": {**pr, "task_id": tid, "blocks": "all", "cause": "label", "reason": "r", "set_by": "a",
                     "set_proof": "operator", "set_at": 1},
        "decisions": {**pr, "task_id": tid, "kind": "ruling", "subject": "s", "value": "v", "by_actor": "a",
                      "proof": "operator", "created_at": 1},
        "task_waits": {"task_id": tid, "scope": "park", "kind": "ruling", "release_by": "operator", "source": "event",
                       "opened_at": 1},
        "run_workers": {"run_id": 1, "task_id": tid, "process_host": "h", "pid": 1, "fingerprint": "f",
                        "recorded_by": "worker", "state": "live", "spawned_at": 1},
        "pr_changes": {**pr, "head_sha": "c" * 40, "base_ref": "main", "merge_base": "b", "change_id": "i",
                       "proof": "first", "computed_at": 1},
    }.items():
        conn.execute(f"INSERT INTO {table}({', '.join(row)}) VALUES({', '.join('?' * len(row))})", list(row.values()))
    reads = {
        "close_conditions": lambda: [close.close_condition(tid)],
        "card_prs": lambda: prs.prs_for_card(tid) + prs.prs_for_card(tid, conn=conn),
        "pr_holds": lambda: state.active_holds("a/b", 1, "c" * 40, approval_kind="operator"),
        "decisions": lambda: decisions.decisions(task_id=tid) + decisions.decisions(task_id=tid, conn=conn),
        "task_waits": lambda: waits.open_waits(conn, tid),
        "run_workers": lambda: workers.for_run(conn, 1),
        "pr_changes": lambda: [state.change_of("a/b", 1, "c" * 40)],
    }
    before = {table: read() for table, read in reads.items()}
    for table in reads:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN from_a_newer_build TEXT DEFAULT 'x'")
    assert {table: read() for table, read in reads.items()} == before
    assert all(rows and None not in rows for rows in before.values()), before


def test_replay_does_not_bring_back_a_close_the_live_board_lost(conn, monkeypatch, tmp_path):
    """What a fix of 32d81436b704 must not do: here only the snapshot's timestamp tells the lost close from a new one."""
    monkeypatch.setattr(records, "caller_proof", lambda: ("apollo", "operator"))
    now = int(kb.time.time()) + 5
    monkeypatch.setattr(kb.time, "time", lambda: now + 0.5)
    tid = kb.create_task(conn, title="live", close_when="evidence: page loads")
    first = _snapshot(conn, tmp_path)
    monkeypatch.setattr(kb.time, "time", lambda: now + 10.5)
    assert _cli("records", "close", "met", tid, "page loaded") == 0
    with sqlite3.connect(first) as copy:
        copy.backup(conn)   # restored without its journal
    copy.close()
    monkeypatch.setattr(kb.time, "time", lambda: now + 20.5)
    kb.add_comment(conn, tid, "worker", "still working on it")
    assert close.close_condition(tid).state == "open"
    _recover(conn, _snapshot(conn, tmp_path))
    assert close.close_condition(tid).state == "open"


_ROW = {"task_id": "x", "kind": "manual", "state": "met", "set_by": "apollo", "proof": "operator", "set_at": 1, "seq": 2**62}


@pytest.mark.parametrize("age, kind, payload, bodies, dropped", [
    (0, "comment_body", {"comment_id": "abc", "author": "a", "body": "odd"}, ["odd", "good"], 0),
    (1000, "comment_body", {"comment_id": "abc", "author": "a", "body": "odd"}, ["good"], 0),   # before the snapshot
    (0, "comment_body", {"comment_id": 1.5, "author": "a", "body": "odd"}, ["odd", "good"], 0),
    (0, "comment_body", {"comment_id": 2**70, "author": "a", "body": "odd"}, ["odd", "good"], 0),
    (0, "commented", {"comment_id": {"a": 1}}, ["good"], 0),
    (0, ["comment_body"], {"comment_id": 1}, ["good"], 0),
    (0, "close_record", {"action": "met", "through_comment": "seven"}, ["good"], 0),
    (0, "close_record", {"action": ["met"], "through_comment": [7]}, ["good"], 0),
    (0, "close_condition", {k: v for k, v in _ROW.items() if k != "set_by"}, ["good"], 1),
    (0, "close_condition", "met", ["good"], 1),
    (0, "close_condition", {**_ROW, "state": "bogus"}, ["good"], 1),
    (0, "close_condition", {**_ROW, "kind": ["merge"]}, ["good"], 1),
    (0, "close_condition", {**_ROW, "evidence": {"a": 1}}, ["good"], 1),
    (0, "close_condition", {**_ROW, "set_at": 2**70}, ["good"], 1),
])
def test_one_odd_journal_line_costs_only_itself(conn, home, tmp_path, age, kind, payload, bodies, dropped):
    rec.switch(home)
    tid, other = kb.create_task(conn, title="live"), kb.create_task(conn, title="other")
    now = kb.time.time() + 5   # later than the snapshot's newest second
    if age:
        journal.append("default", tid, kind, payload, ts=now - age)
        kb.create_task(conn, title="after that line")
    snapshot = _snapshot(conn, tmp_path)
    if not age:
        journal.append("default", tid, kind, payload, ts=now)
    journal.append("default", other, "close_condition", {**_ROW, "task_id": other}, ts=now)
    journal.append("default", tid, "comment_body", {"comment_id": 7, "author": "a", "body": "good"}, ts=now)
    result = _recover(conn, snapshot)
    assert [r[0] for r in conn.execute("SELECT body FROM task_comments ORDER BY body DESC")] == bodies
    assert conn.execute("SELECT id FROM task_comments WHERE body='good'").fetchone()[0] == 7
    assert [tuple(r) for r in conn.execute("SELECT task_id, state FROM close_conditions")] == [(other, "met")]
    assert (result.closes_restored, result.closes_dropped) == (1, dropped)


def test_a_full_disk_ends_the_recovery(conn, tmp_path):
    tid = kb.create_task(conn, title="live", close_when="manual")
    with sqlite3.connect(_snapshot(conn, tmp_path)) as db:
        replay = close.Replay(db, [])
        assert replay.took("close_condition", tid, {**_ROW, "evidence": "x" * 10**6}, {})
        db.execute(f"PRAGMA max_page_count={db.execute('PRAGMA page_count').fetchone()[0]}")
        with pytest.raises(sqlite3.OperationalError, match="full"):
            replay.finish()
    db.close()
