"""A completion routed to ``review`` keeps the worker's artifacts and prose (FleetReview #1447).

The open-PR route stages scratch-workspace artifacts as attachments, so a bare human approval
(which cleans the workspace) still delivers them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_open_pr as op

SUMMARY = "shipped the readout"
PR = {"pr_url": "https://github.com/o/r/pull/7"}


@pytest.fixture
def pr_state(monkeypatch):
    """The routed PR's state on GitHub: OPEN at handoff, set to MERGED before the approval."""
    state = {"s": "OPEN"}
    monkeypatch.setenv("KANBAN_HANDOFF_FRESHNESS", "0")
    monkeypatch.setattr(op, "FLEET_OWNERS", op.FLEET_OWNERS | {"o"})
    monkeypatch.setattr(op, "_default_query", lambda: (lambda repo, number: {"state": state["s"]}))
    monkeypatch.setattr("hermes_cli.kanban_survivor.preserve", lambda *a, **k: None)
    return state


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pr_state):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    with kb.connect() as c:
        yield c


def _claimed(conn):
    tid = kb.create_task(conn, title="arm + readout", assignee="daedalus")
    kb.claim_task(conn, tid)
    return tid


def _status(conn, tid):
    return conn.execute("SELECT status, assignee FROM tasks WHERE id=?", (tid,)).fetchone()


def _kinds(conn, tid):
    return [r["kind"] for r in conn.execute(
        "SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]


def _scratch_task(conn):
    tid = kb.create_task(conn, title="arm + readout", assignee="daedalus")
    ws = kbw.resolve_workspace(kb.get_task(conn, tid))
    kbw.set_workspace_path(conn, tid, ws)
    kb.claim_task(conn, tid)
    artifact = ws / "readout.md"
    artifact.write_bytes(b"readout-bytes")
    return tid, ws, artifact


def _assert_artifact_survives_bare_approval(conn, tid, ws, artifact):
    attachments = kb.list_attachments(conn, tid)
    assert [a.filename for a in attachments] == ["readout.md"]
    stored = Path(attachments[0].stored_path)
    assert stored.parent == kb.task_attachments_dir(tid).resolve()
    routed = kb.latest_run(conn, tid)
    assert routed.metadata["artifacts"] == [str(stored)]
    # Human approves from review WITHOUT repeating the implementer's metadata.
    assert kb.complete_task(conn, tid, summary="approved")
    assert _status(conn, tid)["status"] == "done"
    assert not ws.exists(), "scratch workspace is still cleaned up"
    assert stored.read_bytes() == b"readout-bytes"
    assert [a.filename for a in kb.list_attachments(conn, tid)] == ["readout.md"]


def test_open_pr_route_preserves_scratch_artifacts(conn, pr_state):
    tid, ws, artifact = _scratch_task(conn)
    assert kb.complete_task(conn, tid, summary=SUMMARY,
                            metadata={**PR, "artifacts": [str(artifact)]})
    assert _status(conn, tid)["status"] == "review"
    pr_state["s"] = "MERGED"
    _assert_artifact_survives_bare_approval(conn, tid, ws, artifact)


def test_refused_route_leaves_no_orphan_copies(conn, pr_state):
    tid, ws, artifact = _scratch_task(conn)
    # Stale run id: request_review refuses; nothing may be attached or copied.
    assert not kb.complete_task(conn, tid, summary=SUMMARY, expected_run_id=999999,
                                metadata={**PR, "artifacts": [str(artifact)]})
    assert kb.list_attachments(conn, tid) == []
    att_dir = kb.task_attachments_dir(tid)
    assert not att_dir.exists() or list(att_dir.iterdir()) == []
    assert artifact.exists()


def test_routed_handoff_keeps_summary_and_result(conn, pr_state):
    tid = _claimed(conn)
    details = "journal_legs=39 legs_total=0; root cause: x-hermes-lane not forwarded"
    assert kb.complete_task(conn, tid, summary=SUMMARY,
                            result=details, metadata=PR)
    assert _status(conn, tid)["status"] == "review"
    routed = kb.latest_run(conn, tid)
    assert SUMMARY in routed.summary and details in routed.summary


def test_open_pr_route_promotes_prose_named_artifact(conn, pr_state):
    tid, ws, artifact = _scratch_task(conn)
    assert kb.complete_task(conn, tid, summary=f"{SUMMARY} Readout: {artifact}",
                            metadata=PR)
    assert _status(conn, tid)["status"] == "review"
    pr_state["s"] = "MERGED"
    _assert_artifact_survives_bare_approval(conn, tid, ws, artifact)


def test_bare_approval_event_carries_routed_artifacts(conn, pr_state):
    tid, ws, artifact = _scratch_task(conn)
    assert kb.complete_task(conn, tid, summary=SUMMARY,
                            metadata={**PR, "artifacts": [str(artifact)]})
    stored = kb.list_attachments(conn, tid)[0].stored_path
    pr_state["s"] = "MERGED"
    assert kb.complete_task(conn, tid, summary="approved")
    completed = [e for e in kb.list_events(conn, tid) if e.kind == "completed"][-1]
    assert completed.payload["artifacts"] == [stored]
    # No duplicate attachment row for the carried copy.
    assert len(kb.list_attachments(conn, tid)) == 1


@pytest.mark.allow_dangling_staged_refs  # deletes the staged copy on purpose (simulated race)
def test_vanished_copy_after_route_does_not_fail_the_route(conn, monkeypatch):
    tid, ws, artifact = _scratch_task(conn)
    real = kb.request_review

    def racing_request_review(*a, **k):
        out = real(*a, **k)
        for p in k["metadata"]["artifacts"]:
            Path(p).unlink()
        return out

    monkeypatch.setattr(kb, "request_review", racing_request_review)
    assert kb.complete_task(conn, tid, summary=SUMMARY,
                            metadata={**PR, "artifacts": [str(artifact)]})
    assert _status(conn, tid)["status"] == "review"
    assert kb.list_attachments(conn, tid) == []
    assert "routed_artifact_missing" in _kinds(conn, tid)


def test_reviewer_artifact_is_merged_with_routed_artifacts(conn, pr_state):
    # Approval that brings its own artifact must not drop the implementer's.
    tid, ws, artifact = _scratch_task(conn)
    assert kb.complete_task(conn, tid, summary=SUMMARY,
                            metadata={**PR, "artifacts": [str(artifact)]})
    routed = kb.list_attachments(conn, tid)[0].stored_path
    review_note = ws / "review.md"
    review_note.write_bytes(b"review-bytes")
    pr_state["s"] = "MERGED"
    assert kb.complete_task(conn, tid, summary="approved",
                            metadata={"artifacts": [str(review_note)]})
    assert _status(conn, tid)["status"] == "done"
    completed = [e for e in kb.list_events(conn, tid) if e.kind == "completed"][-1]
    arts = completed.payload["artifacts"]
    assert arts[0] == routed and len(arts) == 2
    assert Path(arts[1]).read_bytes() == b"review-bytes"
    # One attachment row per file: the carried copy is not re-registered.
    names = sorted(a.filename for a in kb.list_attachments(conn, tid))
    assert names == ["readout.md", "review.md"]


def test_reviewer_repeating_routed_artifact_is_not_duplicated(conn, pr_state):
    tid, ws, artifact = _scratch_task(conn)
    assert kb.complete_task(conn, tid, summary=SUMMARY,
                            metadata={**PR, "artifacts": [str(artifact)]})
    routed = kb.list_attachments(conn, tid)[0].stored_path
    pr_state["s"] = "MERGED"
    assert kb.complete_task(conn, tid, summary="approved",
                            metadata={"artifacts": [routed]})
    completed = [e for e in kb.list_events(conn, tid) if e.kind == "completed"][-1]
    assert completed.payload["artifacts"] == [routed]
    assert len(kb.list_attachments(conn, tid)) == 1
