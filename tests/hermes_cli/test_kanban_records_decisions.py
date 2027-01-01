"""D1 A3: the grammar runs at the comment write, not in a reader."""
import contextlib
import sqlite3
import sys

import pytest

from hermes_cli import kanban_db as kb, kanban_identity as ident, kanban_linear_in as lin, kanban_linear_out as lo
from tests.hermes_cli import kanban_records_board as rec, test_kanban_linear_transport as wire
from tests.hermes_cli.test_kanban_records_reviews import _linear

CAP = "OPERATOR OVERRIDE: round cap"


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = rec.isolate(tmp_path, monkeypatch)
    rec.switch(path, decisions="shadow")
    kb.init_db()
    return path


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def rows(conn):
    return [tuple(r) for r in conn.execute("SELECT kind, subject, value, proof, source_msg FROM decisions ORDER BY id")]


def test_only_prose_at_line_start(conn):
    tid = kb.create_task(conn, title="round cap")
    for body in (f"say {CAP}", f"> {CAP}", f"`{CAP}`", f"    {CAP}", f"```text\n{CAP}\n```",
                 f"~~~~\n~~~\n{CAP}\n~~~~", f"changes requested (review): ```\n{CAP}\n```",
                 f"```\nchanges requested (review): ```\n{CAP}\n```",
                 "prism-verdict: abc fixed\nprism-ruling: out of scope\nprism-scope: pr", "APOLLO NEEDS A RULING"):
        kb.add_comment(conn, tid, "bot", body)
    assert rows(conn) == []
    for body in (f"first\n{CAP}", f"changes requested (operator send-back, apollo): {CAP}"):
        kb.add_comment(conn, tid, "bot", body)
    assert rows(conn) == [("round_cap", "card", "lifted", "machine", None)] * 2


@pytest.mark.parametrize("body, count", [
    (f"changes requested (review):     {CAP}", 0),
    (f"- Example:\n  ```\n  sample\n```\n{CAP}\n```", 0),
    (f"> ```text\n> example\n> ```\n\n{CAP}", 1),
    (f"Edited in Linear: {CAP}", 0),
    (f"Intro\nchanges requested (review): ```\n{CAP}\n```", 0),
    (f"Intro\nchanges requested (review): ~~~\nchanges requested (review): ~~~\n{CAP}\n~~~\n{CAP}", 1),
    (f"{CAP} — approved for this round", 1),
    (f"{CAP}s", 0),
    (f"```text\nexample\n  ```\n{CAP}", 1),
    (f"   ~~~~\n  ~~~\n{CAP}\n ~~~~~\n{CAP}", 1),
    (f"changes requested (operator send-back, apollo: retry (CI)): ```text\n{CAP}\n```", 0),
    (f"changes requested (operator send-back, apollo: retry (CI)): {CAP}", 1),
    (f"changes requested (operator send-back, apollo: retry (CI): now): ```text\n{CAP}\n```", 0),
    (f"changes requested (review): example (quoted): {CAP}", 0),
])
def test_send_back_and_fence_boundaries(conn, body, count):
    tid = kb.create_task(conn, title="fence boundaries")
    kb.add_comment(conn, tid, "bot", body)
    assert rows(conn) == [("round_cap", "card", "lifted", "machine", None)] * count


def test_send_back_is_not_a_ruling(conn):
    tid = kb.create_task(conn, title="one more round")
    kb.add_comment(conn, tid, "bot", "changes requested (human review lane): OPERATOR OVERRIDE: one more round")
    assert rows(conn) == []
    kb.add_comment(conn, tid, "bot", "changes requested (human review lane): redo\nOPERATOR CUT RULING: stop here")
    assert rows(conn) == [("ruling", "card", "answered", "machine", None)]


def test_ruling_waivers_and_proof(conn):
    tid = kb.create_task(conn, title="question")
    assert kb.claim_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    assert kb.block_task(conn, tid, kind="needs_input", reason="waiting")
    block = conn.execute("SELECT max(id) FROM task_events WHERE kind='blocked'").fetchone()[0]
    cid = kb.add_comment(conn, tid, "apollo", "APOLLO ANSWERED (Discord msg 1585327520876728400): yes\n"
                         "OPERATOR CUT RULING: yes\nOPERATOR OVERRIDE: proceed\nfixes-main-red: gate\n"
                         "ungraded-run: job\nnever-run-list-add: step", run_id=run)
    assert rows(conn) == [("ruling", str(block), "answered", "worker_run", msg)
                          for msg in ("1585327520876728400", None, None)] + [
        ("waiver", step, "waived", "worker_run", None) for step in ("gate", "job", "step")]
    assert [tuple(r) for r in conn.execute("SELECT DISTINCT comment_id, run_id FROM decisions")] == [(cid, run)]


def test_model_comments_and_refusal(conn, monkeypatch):
    from hermes_cli import model_registry

    monkeypatch.setattr(model_registry, "_fetch_catalog", lambda *a, **kw: ("claude-alr/claude-sonnet-5-5",))
    model = "claude-sonnet-4-8"
    tid = kb.create_task(conn, title="forced", assignee="w", model_override=model, provider_override="claude-alr",
                         force_model_reason="lag")
    other = kb.create_task(conn, title="another")
    assert kb.set_model_override(conn, other, model, "claude-alr", force_model_reason="lag")
    third = kb.create_task(conn, title="third")
    assert kb.set_task_model(conn, third, "claude-alr/" + model, force_model_reason="lag")
    with pytest.raises(kb.FlagshipAssigneeRefused):
        kb.add_comment(conn, tid, "worker", "flagship override: no")
    # The edit verb keeps the whole model with an unknown provider. Preserve the exact dispatch token.
    tokens = ["claude-alr/" + model, "claude-alr/" + model, "?/claude-alr/" + model]
    assert [r[:3] for r in rows(conn)] == [("model_route", token, "allowed") for token in tokens]
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: name == "apollo")
    kb.authorize_flagship(conn, tid, "apollo", "approved")
    assert rows(conn)[-1] == ("model_route", "flagship", "allowed", "operator", None)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_failure_boundary(home, conn, mode, caplog):
    rec.switch(home, decisions=mode)
    tid = kb.create_task(conn, title="atomicity")
    conn.execute("CREATE TRIGGER reject_second BEFORE INSERT ON decisions WHEN NEW.kind='waiver' "
                 "BEGIN SELECT RAISE(ABORT, 'no waiver'); END")
    with pytest.raises(sqlite3.IntegrityError):
        kb.add_comment(conn, tid, "bot", CAP + "\nungraded-run: step")
    assert rows(conn) == [] and kb.list_comments(conn, tid) == []
    with rec.older_writers(), pytest.raises(sqlite3.IntegrityError) if mode == "on" else contextlib.nullcontext():
        kb.add_comment(conn, tid, "bot", CAP + "\nungraded-run: step")
    assert rows(conn) == []
    assert len(kb.list_comments(conn, tid)) == int(mode != "on")
    assert caplog.text.count("decisions failed in shadow") == int(mode == "shadow")


def test_newest_across_boards_and_reopened(conn):
    from hermes_cli.kanban_records_decisions import decision, decisions

    tid = kb.create_task(conn, title="first")
    kb.add_comment(conn, tid, "bot", CAP)
    conn.execute("UPDATE decisions SET created_at=1")
    kb.create_board("other")
    with kb.connect_closing(board="other") as other:
        second = kb.create_task(other, title="copy", board="other")
        other.execute("UPDATE tasks SET id=? WHERE id=?", (tid, second))
        kb.add_comment(other, tid, "bot", CAP)
        assert decision(tid, "round_cap", "card", proofs={"machine"}).board == "other"
        assert decision(tid, "round_cap", "card", proofs={"machine"}, conn=conn).board == "default"
        other.execute("UPDATE decisions SET value='reopened'")
        assert decision(tid, "round_cap", "card", proofs={"machine"}) is None
        assert [r.value for r in decisions(task_id=tid, kind="round_cap")] == ["reopened", "lifted"]


def test_a_lower_proof_neither_answers_nor_withdraws(conn, monkeypatch):
    from hermes_cli.kanban_records_decisions import decision

    def ask(*proofs):
        row = decision(tid, "round_cap", "card", proofs=proofs, conn=conn)
        return row and (row.by_actor, row.proof)

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: name == "apollo")
    tid = kb.create_task(conn, title="whose word")
    assert kb.claim_task(conn, tid)
    run = kb.get_task(conn, tid).current_run_id
    kb.add_comment(conn, tid, "apollo", CAP)
    for author, proof, how in (("bot", "machine", {}), ("worker", "worker_run", {"run_id": run}),
                               ("apollo", "unverified", {"unproven_author": True})):
        kb.add_comment(conn, tid, author, CAP, **how)
        assert ask("operator", proof) == (author, proof)
        assert ask("operator") == ("apollo", "operator")
        conn.execute("UPDATE decisions SET value='reopened' WHERE id=(SELECT MAX(id) FROM decisions)")
        assert ask("operator", proof) is None
        assert ask("operator") == ("apollo", "operator")
    kb.add_comment(conn, tid, "apollo", CAP)
    conn.execute("UPDATE decisions SET value='reopened' WHERE id=(SELECT MAX(id) FROM decisions)")
    assert ask("operator") is None
    with pytest.raises(TypeError):
        decision(tid, "round_cap", "card", conn=conn)


@pytest.mark.parametrize("proofs, error", [
    ("operator,not_machine", TypeError), ("operator", TypeError), ("", TypeError),
    (["operator", "not_machine"], ValueError), ({"Operator"}, ValueError)])
def test_proofs_are_exact_known_labels(conn, proofs, error):
    from hermes_cli.kanban_records_decisions import decision

    tid = kb.create_task(conn, title="whose word")
    kb.add_comment(conn, tid, "bot", CAP)
    with pytest.raises(error, match="proof"):
        decision(tid, "round_cap", "card", proofs=proofs, conn=conn)
    assert decision(tid, "round_cap", "card", proofs=iter(["operator", "machine"]), conn=conn).proof == "machine"


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_no_parser(home, conn, monkeypatch, caplog, mode):
    """A Python without markdown-it: only a comment whose marker may be a quotation is affected."""
    rec.switch(home, mandatory_writes=mode)
    monkeypatch.setitem(sys.modules, "markdown_it", None)
    tid = kb.create_task(conn, title="no parser")
    for body in ("a -> b\n> quoted\n```\ncode\n```", f"> {CAP}", CAP):
        kb.add_comment(conn, tid, "bot", body)
    assert [r[0] for r in rows(conn)] == ["round_cap"] and "decisions failed" not in caplog.text
    with pytest.raises(ModuleNotFoundError) if mode == "on" else contextlib.nullcontext():
        kb.add_comment(conn, tid, "bot", f"```\n{CAP}\n```")
    assert len(rows(conn)) == 1
    assert len(kb.list_comments(conn, tid)) == (3 if mode == "on" else 4)
    assert caplog.text.count("decisions failed in shadow") == int(mode == "shadow")


def test_dashboard_name_is_no_operator(conn, monkeypatch):
    """The dashboard's own route, in a process that holds every operator proof."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from tests.plugins.test_kanban_dashboard_plugin import _load_plugin_router

    monkeypatch.setattr(ident, "operator_label_proven", lambda name: True)
    monkeypatch.setattr(kb, "_operator_token_state", lambda: "ok")
    tid = kb.create_task(conn, title="typed in a browser")
    app = FastAPI()
    app.include_router(_load_plugin_router(), prefix="/k")
    sent = TestClient(app).post(f"/k/tasks/{tid}/comments?board=default", json={"body": CAP, "author": "apollo"})
    assert sent.status_code == 200, sent.text
    assert rows(conn) == [("round_cap", "card", "lifted", "unverified", None)]


def test_human_sendback_run_is_context_not_worker_proof(conn, monkeypatch):
    from tests.hermes_cli.test_kanban_records_reviews import _in_review, _send_back

    tid = _in_review(conn)
    _send_back(conn, tid)
    run = kb.latest_run(conn, tid).id
    monkeypatch.setattr(ident, "operator_label_proven", lambda name: name == "apollo")
    kb.add_comment(conn, tid, "apollo", f"changes requested (human review lane): {CAP}", run_id=run)
    monkeypatch.setattr(ident, "worker_ancestor_profile", lambda: "worker")
    kb.add_comment(conn, tid, "apollo", CAP, run_id=run)
    assert [tuple(r) for r in conn.execute("SELECT proof, run_id FROM decisions ORDER BY id")] == [
        ("operator", run), ("worker_run", run)]


def test_linear_edit(tmp_path, monkeypatch, all_assignees_spawnable):
    from tests.hermes_cli.test_kanban_linear_person_edits import Board, CID

    board = Board(tmp_path, monkeypatch)
    with (kb.kanban_home() / "config.yaml").open("a") as config:
        config.write("\nrecords:\n  decisions: shadow\n")
    board.fake.person_comment(board.iid, CID, "pending")
    assert board.sync()["exit"] == 0
    board.fake.person_comment_edit(CID, CAP)
    assert board.sync()["exit"] == 0
    assert board.notes()[-1][1] == "Edited in Linear: " + CAP
    assert board.rows("SELECT kind, value FROM decisions") == [("round_cap", "lifted")]


@pytest.mark.parametrize("delete", [False, True])
def test_linear_removal(tmp_path, monkeypatch, all_assignees_spawnable, delete):
    from tests.hermes_cli.test_kanban_linear_person_edits import Board, CID

    board = Board(tmp_path, monkeypatch)
    with (kb.kanban_home() / "config.yaml").open("a") as config:
        config.write("\nrecords:\n  decisions: shadow\n")
    board.fake.person_comment(board.iid, CID, CAP)
    assert board.sync()["exit"] == 0
    board.fake.person_comment(board.iid, "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", CAP)
    assert board.sync()["exit"] == 0
    other = board.rows("SELECT MAX(comment_id) FROM decisions")[0][0]
    board.fake.person_comment_edit(CID, CAP + "\nungraded-run: job")
    assert board.sync()["exit"] == 0
    if delete:
        board.fake.person_comment_delete(CID)
    else:
        board.fake.person_comment_edit(CID, "pending")
    assert board.sync()["exit"] == 0
    assert board.rows("SELECT comment_id FROM decisions") == [(other,)]


def test_linear_rebuild(home, monkeypatch):
    monkeypatch.setattr(wire.lt, "READ_DELAYS", (0.0,))
    fake = wire.FakeLinear()
    a, transport, enr = _linear(home, "a.db", fake)
    with contextlib.closing(a):
        tid = kb.create_task(a, title="alpha card", assignee="worker")
        assert lo.flush(a, tid, transport).status == lo.CONFIRMED
        rid = wire._rid(a, "card", tid)
        fake.person_comment(rid, "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", CAP)
        lin.poll(a, enr, transport)
        kb.add_comment(a, tid, "bot", "ungraded-run: local")
        lo.flush(a, tid, transport)
        fake.person_edit(rid)
        b, transport, enr = _linear(home, "b.db", fake)
        with contextlib.closing(b):
            lin.rebuild(b, enr, transport)
            assert rows(b) == rows(a)[:1] == [("round_cap", "card", "lifted", "machine", None)]
            assert rows(a)[1:] == [("waiver", "local", "waived", "machine", None)]


@pytest.mark.parametrize("session", [None, "20260926_070000_other", "20260926_070000_operator"])
def test_operator_sendback_single_override(tmp_path, monkeypatch, session):
    from hermes_cli import kanban as cli
    from tests.hermes_cli.test_kanban_review_sendback import _kinds

    rec.isolate(tmp_path, monkeypatch)
    for key in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_DELEGATED_CHILD_CONTEXT", "HERMES_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_PROFILE", "apollo")
    monkeypatch.setattr(ident, "_runs_under_operator_gateway", lambda name: True)
    kb.init_db()
    with kb.connect_closing() as conn:
        tid = kb.create_task(conn, title="parked review", assignee="builder", session_id=session)
        assert kb.claim_task(conn, tid)
        assert kb.request_review(conn, tid, summary="ready", reviewer="human", force=True)
        assert kb.get_task(conn, tid).session_id == session
        monkeypatch.setenv("HERMES_SESSION_ID", "20260926_070000_operator")
        out = cli.run_slash(f'request-changes {tid} "merge main" --operator "apollo: probe"')
        assert "Requested changes" in out, out
        events = _kinds(conn, tid)
        kinds = [kind for kind, _, _ in events]
        assert kinds[kinds.index("review_requested") + 1:] == [
            "claimed", "changes_requested", "operator_override", "commented",
        ]
        assert kinds.count("operator_override") == 1
        assert events[-2][1]["coverage_waived"] and events[-2][2] == events[-1][2]


def test_human_sendback_failure(home, conn, monkeypatch):
    import shlex
    from tests.hermes_cli.test_kanban_human_review_sendback import SESSION, _claim, _coverage_json, cli

    rec.switch(home, decisions="on")
    tid = kb.create_task(conn, title="human review", assignee="builder", session_id=SESSION)
    assert kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, summary="ready", reviewer="human", force=True)
    run = _claim(monkeypatch, tid)
    conn.execute("CREATE TRIGGER reject_waiver BEFORE INSERT ON decisions WHEN NEW.kind='waiver' "
                 "BEGIN SELECT RAISE(ABORT, 'no waiver'); END")
    out = cli.run_slash(f'request-changes {tid} "ungraded-run: job" --coverage {shlex.quote(_coverage_json())}')
    assert "no waiver" in out, out
    assert kb.get_task(conn, tid).current_run_id == run
    assert not kb.list_comments(conn, tid)
