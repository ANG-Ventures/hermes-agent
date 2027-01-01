"""Review waits follow the board, never route it."""
import json
import time

import pytest

from hermes_cli import kanban_db as kb, kanban_db_waits as waits, kanban_wait_backfill as backfill
from tests.hermes_cli import kanban_records_board as rec


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    rec.switch(home, waits="on", reviews="on", prs="shadow")
    kb.init_db()
    return home


@pytest.fixture
def c(home):
    with kb.connect_closing() as conn:
        yield conn


def review(c, reviewer="human:one", **metadata):
    tid = kb.create_task(c, title="turn", assignee="builder")
    assert kb.claim_task(c, tid)
    assert kb.request_review(c, tid, summary="ready", reviewer=reviewer, metadata=metadata, force=True)
    return tid


def turn(c, tid, kind, actor=None):
    rows = waits.open_waits(c, tid, scope="review")
    assert [(w.kind, w.on_actor) for w in rows] == [(kind, actor)]
    assert waits.card_turn(c, tid) == rows[0]
    return rows[0].id


def approve(c, tid, pr="o/r#11"):
    kb.add_comment(c, tid, "worker", 'review_coverage: ' + json.dumps(
        {"verdict": "APPROVE", "head_sha": "a" * 40, **({"pr": pr} if pr else {})}))


def test_review_missing_task_writes_nothing(c):
    assert waits._review(c, "t_deadbeef", "review", apply=True) is False
    assert c.execute("SELECT count(*) FROM task_waits").fetchone()[0] == 0


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_approval_sendback_and_new_episode(c, home, mode):
    rec.switch(home, waits=mode, reviews="on", prs="shadow")
    tid = review(c)
    turn(c, tid, "verdict", "human:one")
    approve(c, tid)
    turn(c, tid, "land")
    if mode == "shadow":
        rec.switch(home, waits=mode, reviews="off", prs="shadow")
    coverage = dict(lenses=dict.fromkeys(("contract", "execution", "mutation"), "done"),
                    findings=1, items=["fix"], review_minutes=1, batch_id="n/a: one reader", head_sha="a" * 40)
    ok, why = kb.request_changes(c, tid, reason="fix", claimer="reviewer", coverage=json.dumps(coverage))
    assert ok, why
    assert waits.card_turn(c, tid) is None
    assert kb.claim_task(c, tid)
    assert kb.request_review(c, tid, summary="again", reviewer="human:two", force=True)
    turn(c, tid, "verdict", "human:two")
    assert kb.complete_task(c, tid, summary="done")
    assert waits.card_turn(c, tid) is None


def test_review_lookup_skips_unrelated_merged_history(c):
    tid = review(c, pr_url=[f"https://github.com/ANG-Ventures/hermes-home/pull/{n}" for n in (21, 22)])
    c.execute(
        "INSERT INTO card_prs(task_id,repo,number,role,source,created_at,ended_at,end_reason) "
        "SELECT 'other','o/r',value,'implements','verb',1,2,'merged' FROM json_each(?)",
        (json.dumps(list(range(1, 10001))),),
    )
    # Count VM work, not elapsed time: a scan costs over 1,000 callbacks.
    callbacks = []
    c.set_progress_handler(lambda: callbacks.append(1) or 0, 100)
    try:
        prs = waits._review_prs(c, (json.dumps([tid]),))
    finally:
        c.set_progress_handler(None, 0)
    assert prs == {tid: ("ang-ventures/hermes-home", 21, None)}
    assert len(callbacks) < 20


def test_checks_handoff_survives_comments_and_repair(c):
    target = "ang-ventures/hermes-home#21"
    tid = review(c, pr_url=target)
    waits.close_waits(c, tid, scope="review", state="released")
    checks = waits.open_wait(c, tid, scope="review", kind="checks", target=target, source="event")
    kb.add_comment(c, tid, "worker", "[review-hold] checks settled")
    assert turn(c, tid, "checks") == checks
    assert waits.reconcile(c, [tid]) == []
    assert turn(c, tid, "checks") == checks
    verdict = waits.open_wait(c, tid, scope="review", kind="verdict", target=target, on_actor="human:two")
    kb.add_comment(c, tid, "worker", "retrying close")
    assert not waits.pending_repairs(c)
    assert [w.id for w in waits.open_waits(c, tid)] == [checks, verdict]
    assert waits.close_waits(c, tid, ids=[checks], state="released") == 1
    kb.add_comment(c, tid, "worker", "handed over")
    assert waits.reconcile(c, [tid]) == []
    assert turn(c, tid, "verdict", "human:two") == verdict
    approve(c, tid, target)
    turn(c, tid, "land")


def test_hold_assignment_and_review_claim_return(c, monkeypatch):
    monkeypatch.setattr(kb, "configured_review_hold_assignee", lambda: "_review-hold")
    tid = review(c, "_review-hold")
    turn(c, tid, "checks")
    assert kb.assign_task(c, tid, "human:one")
    wid = turn(c, tid, "verdict", "human:one")
    assert kb.claim_review_task(c, tid)
    kb.add_comment(c, tid, "worker", "reading")
    assert not waits.pending_repairs(c)
    assert kb.release_unbound_review_claim(c, tid, reason="return")
    assert turn(c, tid, "verdict", "human:one") == wid


def test_approval_while_claimed_survives_return(c):
    tid = review(c)
    assert kb.claim_review_task(c, tid)
    approve(c, tid)
    wid = turn(c, tid, "land")
    assert kb.release_unbound_review_claim(c, tid, reason="return")
    assert turn(c, tid, "land") == wid


def test_all_own_merges_and_open_evidence(c, home, monkeypatch):
    from hermes_cli import kanban_records
    from tests.hermes_cli.test_kanban_records_prs import _cli

    rec.switch(home, waits="on", reviews="on", prs="shadow", close="on")
    tid = review(c)
    approve(c, tid, None)
    c.execute("INSERT INTO close_conditions(task_id,kind,state,set_by,proof,set_at) "
              "VALUES (?, 'evidence','open','operator','operator',1)", (tid,))
    kb.add_comment(c, tid, "worker", "no PRs yet")
    turn(c, tid, "land")
    for n, role in [(21, "implements"), (22, "implements"), (23, "works_on")]:
        c.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) VALUES (?,'o/r',?,?, 'verb',1)",
                  (tid, n, role))
    c.execute("UPDATE card_prs SET ended_at=2,end_reason='merged' WHERE role='implements' AND number!=22")
    kb.add_comment(c, tid, "worker", "partial")
    turn(c, tid, "land")
    c.execute("UPDATE card_prs SET ended_at=3,end_reason='merged' WHERE number=22")
    assert kb.recompute_ready(c, repair_waits=True) == 0
    turn(c, tid, "live_evidence")
    assert not waits.pending_repairs(c)
    monkeypatch.setattr(kanban_records, "caller_proof", lambda: ("apollo", "operator"))
    assert _cli("records", "close", "met", tid, "verified") == 0
    assert kb.get_task(c, tid).status == "review"
    turn(c, tid, "verdict", "human:one")
    assert not waits.pending_repairs(c)


def test_off_preview_apply_and_undo(c, home):
    rec.switch(home, waits="off")
    tid = review(c)
    assert not waits.open_waits(c, tid)
    assert not waits.pending_repairs(c)
    rec.switch(home, waits="on")
    assert backfill.main(["--check"]) == 1
    assert not waits.open_waits(c, tid)
    assert backfill.main(["--apply"]) == 0
    turn(c, tid, "verdict", "human:one")
    assert backfill.main(["--check"]) == 0
    rec.switch(home, waits="off")
    assert backfill.main(["--undo"]) == 0
    assert waits.card_turn(c, tid) is None


def test_only_target_or_card_wide_approval_moves_turn(c):
    tid = review(c, pr_url=["ANG-Ventures/hermes-home#21", "ANG-Ventures/hermes-home#22"])
    approve(c, tid, "ang-ventures/hermes-home#22")
    assert waits.card_turn(c, tid).target == "ang-ventures/hermes-home#21"
    turn(c, tid, "verdict", "human:one")
    approve(c, tid, "ang-ventures/hermes-home#21")
    turn(c, tid, "land")
    review(c)
    queries = []
    c.set_trace_callback(queries.append)
    try:
        assert not waits.pending_repairs(c)
    finally:
        c.set_trace_callback(None)
    assert len([q for q in queries if "FROM card_prs" in q]) == 1


def test_blocking_comment_cannot_approve_its_own_target(c, monkeypatch):
    from hermes_cli import kanban_identity

    monkeypatch.setattr(kanban_identity, "operator_label_proven", lambda name: name == "apollo")
    tid = review(c, pr_url="ANG-Ventures/hermes-home#11")
    approve(c, tid, "ang-ventures/hermes-home#11")
    turn(c, tid, "land")
    kb.add_comment(c, tid, "apollo", "BLOCKED: red\nreview_coverage: " + json.dumps(
        {"verdict": "APPROVE", "head_sha": "a" * 40, "pr": "ANG-Ventures/hermes-home#11"}))
    assert c.execute("SELECT head_sha FROM pr_verdicts ORDER BY id DESC LIMIT 1").fetchone()[0] is None
    turn(c, tid, "verdict", "human:one")


def test_review_reconcile_preserves_declared_verdict(c):
    tid = kb.create_task(c, title="turn")
    waits.open_wait(c, tid, scope="review", kind="verdict", target="o/r#1", on_actor="apollo")
    before = waits.card_turn(c, tid)
    assert before
    waits.reconcile(c, [tid])
    assert waits.card_turn(c, tid) == before
    kb.add_comment(c, tid, "worker", "unrelated")
    assert not waits.pending_repairs(c)
    assert waits.card_turn(c, tid) == before


def test_backfill_during_review_claim(c, home):
    rec.switch(home, waits="off")
    tid = review(c)
    assert kb.claim_review_task(c, tid)
    rec.switch(home, waits="on")
    assert waits.pending_repairs(c) == [tid]
    assert backfill.main(["--apply"]) == 0
    wid = turn(c, tid, "verdict", "human:one")
    assert kb.release_unbound_review_claim(c, tid, reason="return")
    assert turn(c, tid, "verdict", "human:one") == wid


def declare(c, tid, who, target="o/r#1"):
    kb.card_records("waits", ["open", tid, f"verdict:{target}"], conn=c, on=who)
    return next(w.id for w in waits.open_waits(c, tid, scope="review") if w.source == "declared")


def test_declared_verdict_is_the_only_turn_and_outlives_events(c):
    tid = review(c)
    turn(c, tid, "verdict", "human:one")
    wid = declare(c, tid, "human:two")
    assert turn(c, tid, "verdict", "human:two") == wid
    kb.add_comment(c, tid, "worker", "unrelated")
    assert not waits.pending_repairs(c)
    assert turn(c, tid, "verdict", "human:two") == wid


def test_assignment_to_somebody_else_replaces_a_declared_verdict(c):
    tid = review(c)
    declare(c, tid, "human:two")
    assert kb.assign_task(c, tid, "human:three")
    turn(c, tid, "verdict", "human:three")


def test_approval_with_hold_keeps_the_reviewers_turn(c, home):
    rec.switch(home, waits="on", reviews="on", prs="shadow", holds="on")
    tid = review(c)
    kb.add_comment(c, tid, "worker", "read\nreview_coverage: " + json.dumps(
        {"verdict": "APPROVE", "head_sha": "a" * 40, "pr": "o/r#11", "hold": True, "reason": "after the freeze"}))
    turn(c, tid, "verdict", "human:one")
    c.execute("UPDATE pr_holds SET lifted_at=1, lifted_by='human:one'")
    kb.recompute_ready(c, repair_waits=True)
    turn(c, tid, "land")


def test_plain_comment_looks_up_no_verdict_and_no_pr(c):
    tid = review(c, pr_url="ANG-Ventures/hermes-home#21")
    queries = []
    c.set_trace_callback(queries.append)
    kb.add_comment(c, tid, "worker", "still reading")
    c.set_trace_callback(None)
    assert not [q for q in queries if "FROM card_prs" in q or "FROM pr_verdicts" in q or "FROM task_waits" in q and "review" in q]
    turn(c, tid, "verdict", "human:one")


def test_reassigned_while_parked_resumes_on_the_new_reviewer(c):
    tid = review(c, reviewer="human:one")
    waits.open_wait(c, tid, scope="review", kind="verdict", target="o/r#1", on_actor="human:one", source="declared")
    waits.supersede_projected(c, tid, waits.open_waits(c, tid, scope="review")[-1].id)
    assert kb.block_task(c, tid, kind="deferred", until=int(time.time()) + 600, reason="later")
    assert kb.assign_task(c, tid, "human:two")
    assert kb.unblock_task(c, tid)
    assert kb.get_task(c, tid).status == "review"
    turn(c, tid, "verdict", "human:two")


def test_verdict_declared_before_review_outlives_a_worker_assignment(c):
    tid = kb.create_task(c, title="turn", assignee="builder", initial_status="blocked")
    waits.open_wait(c, tid, scope="review", kind="verdict", target="o/r#1", on_actor="human:one", source="declared")
    assert kb.assign_task(c, tid, "builder2")
    assert [w.on_actor for w in waits.open_waits(c, tid, scope="review")] == ["human:one"]


def test_operator_prose_takes_the_turn_back_from_land(c, monkeypatch):
    from hermes_cli import kanban_records as rec_mod
    tid = review(c)
    approve(c, tid)
    turn(c, tid, "land")
    from hermes_cli import kanban_records_reviews as reviews
    proof = sorted(reviews._OPERATOR_PROOFS)[0]
    monkeypatch.setattr(rec_mod, "comment_proof", lambda *a, **k: proof)
    kb.add_comment(c, tid, "apollo", "CHANGES REQUESTED: please fix the tests")
    turn(c, tid, "verdict", "human:one")


@pytest.mark.parametrize("projected", [True, False])
def test_declared_verdict_ends_with_an_archived_review_claim(c, home, projected):
    tid = review(c)
    declare(c, tid, "human:one")
    assert kb.claim_review_task(c, tid)
    if not projected:
        rec.switch(home, waits="off", reviews="on", prs="shadow")
    assert kb.archive_task(c, tid)
    rec.switch(home, waits="on", reviews="on", prs="shadow")
    kb.recompute_ready(c, repair_waits=True)
    assert waits.card_turn(c, tid) is None


@pytest.mark.parametrize("to, turn_on, state", [("human:one", "human:two", "open"), ("human:three", "human:three", "withdrawn")])
def test_only_a_real_handover_of_a_parked_review_replaces_the_declared_verdict(c, to, turn_on, state):
    tid = review(c)
    wid = declare(c, tid, "human:two")
    assert kb.block_task(c, tid, kind="deferred", until=int(time.time()) + 600, reason="later")
    assert kb.assign_task(c, tid, to)
    assert c.execute("SELECT state FROM task_waits WHERE id=?", (wid,)).fetchone()[0] == state
    assert kb.unblock_task(c, tid)
    turn(c, tid, "verdict", turn_on)


def test_declaring_the_projected_verdict_makes_it_the_operators(c):
    tid = review(c, pr_url="https://github.com/o/r/pull/1")
    wid = turn(c, tid, "verdict", "human:one")
    c.execute("UPDATE task_waits SET target='o/r#1' WHERE id=?", (wid,))
    assert kb.card_records("waits", ["open", tid, "verdict:o/r#1"], conn=c, on="human:one") == (wid,)
    assert [(w.id, w.source) for w in waits.open_waits(c, tid, scope="review")] == [(wid, "declared")]


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("again", [None, "human:one", "human:two"])
def test_send_back_while_off_ends_the_declared_verdict(c, home, again, linked):
    """The send-back leaves from the reviewer's run, so no audit row says that the card left review."""
    pr = {"pr_url": "https://github.com/ANG-Ventures/hermes-home/pull/11"} if linked else {}
    tid = review(c, **pr)
    old = waits.open_wait(c, tid, scope="review", kind="verdict", target="ANG-Ventures/hermes-home#11", on_actor="human:one")
    waits.supersede_projected(c, tid, old)
    c.execute("UPDATE task_waits SET opened_at=opened_at-60")
    rec.switch(home, waits="off", reviews="on", prs="shadow")
    coverage = dict(lenses=dict.fromkeys(("contract", "execution", "mutation"), "done"),
                    findings=1, items=["fix"], review_minutes=1, batch_id="n/a: one reader", head_sha="a" * 40)
    ok, why = kb.request_changes(c, tid, reason="fix", claimer="reviewer", coverage=json.dumps(coverage))
    assert ok, why
    if again:
        assert kb.claim_task(c, tid)
        assert kb.request_review(c, tid, summary="again", reviewer=again, force=True)
    rec.switch(home, waits="on", reviews="on", prs="shadow")
    waits.reconcile(c, [tid])
    if again:
        new = turn(c, tid, "verdict", again)
        assert new != old and waits.open_waits(c, tid, scope="review")[0].source != "declared"
        waits.reconcile(c, [tid])
        assert turn(c, tid, "verdict", again) == new
        assert kb.claim_review_task(c, tid, expect_assignee=again)
    else:
        assert waits.card_turn(c, tid) is None


@pytest.mark.parametrize("working", [False, True])
def test_send_back_before_any_review_keeps_the_declared_verdict(c, working):
    tid = kb.create_task(c, title="turn", assignee="builder")
    if working:
        assert kb.claim_task(c, tid)
    wid, = kb.card_records("waits", ["open", tid, "verdict:o/r#1"], conn=c, on="human:one")
    c.execute("UPDATE task_waits SET opened_at=opened_at-60")
    ok, how = kb.request_sendback(c, tid, payload={"source": "ci-red", "reason": "fix", "summary": "fix"})
    assert (ok, how) == (True, "in_flight" if working else "requeued")
    waits.reconcile(c, [tid])
    assert [w.id for w in waits.open_waits(c, tid, scope="review")] == [wid]


def test_send_back_before_the_first_review_does_not_end_it_when_it_parks(c):
    tid = kb.create_task(c, title="turn", assignee="builder")
    wid, = kb.card_records("waits", ["open", tid, "verdict:o/r#1"], conn=c, on="human:one")
    c.execute("UPDATE task_waits SET opened_at=opened_at-60")
    ok, how = kb.request_sendback(c, tid, payload={"source": "ci-red", "reason": "fix", "summary": "fix"})
    assert (ok, how) == (True, "requeued")
    c.execute("UPDATE task_events SET created_at=created_at-30 WHERE kind='sendback'")
    assert kb.claim_task(c, tid)
    assert kb.request_review(c, tid, summary="ready", reviewer="human:one", force=True)
    assert kb.block_task(c, tid, kind="deferred", until=int(time.time()) + 600, reason="later")
    assert kb.unblock_task(c, tid) and kb.get_task(c, tid).status == "review"
    waits.reconcile(c, [tid])
    assert [(w.id, w.target) for w in waits.open_waits(c, tid, scope="review")] == [(wid, "o/r#1")]


def test_send_back_after_a_demoted_review_ends_the_declared_verdict(c):
    tid = review(c)
    old, = kb.card_records("waits", ["open", tid, "verdict:o/r#1"], conn=c, on="human:one")
    c.execute("UPDATE task_waits SET opened_at=opened_at-60")
    c.execute("UPDATE tasks SET status='todo' WHERE id=?", (tid,))   # as a reopened parent leaves it
    assert waits._was_reviewed(c, tid, 0) is False
    ok, how = kb.request_sendback(c, tid, payload={"source": "ci-red", "reason": "fix", "summary": "fix"})
    assert (ok, how) == (True, "requeued")
    assert waits._was_reviewed(c, tid, 0) is True
