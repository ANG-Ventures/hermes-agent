"""D1 A7: ownership is not a mention, a branch name, or a GitHub state."""
import json
import time

import pytest

from gateway import kanban_close_gate as gate
from hermes_cli import kanban_after_merge as after, kanban_db as kb, kanban_handback_head as hh
from hermes_cli import kanban_open_pr as op, kanban_pr_freshness as fresh, kanban_pr_owner as owner
from hermes_cli import kanban_records as records, kanban_records_prs as prs
from hermes_cli import kanban_session_closeout as session, kanban_sign_grants as grants
from hermes_cli import kanban_superseded_open as successors, kanban_verb_input as verb
from hermes_cli.kanban_pr_gate import PrRef
from tests.hermes_cli import kanban_records_board as boards

REPO = "ang-ventures/hermes-agent"
OTHER = PrRef(REPO, 11)
OWN = PrRef(REPO, 22)


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = boards.isolate(tmp_path, monkeypatch)
    boards.switch(home, prs="on")
    kb.init_db()
    with kb.connect_closing() as c:
        tid = kb.create_task(c, title=f"See {OTHER}", assignee="worker")
        assert kb.claim_task(c, tid)
        md = json.dumps({"pr_url": str(OTHER)})
        c.execute("UPDATE task_runs SET metadata=? WHERE task_id=?", (md, tid))
        c.execute("UPDATE tasks SET status='done', completed_at=? WHERE id=?", (int(time.time()), tid))
        run = c.execute("SELECT id FROM task_runs WHERE task_id=?", (tid,)).fetchone()[0]
        prs._link(c, tid, OWN, role="implements", source="handback", run_id=run)
        c.commit()
        monkeypatch.setattr(fresh, "worker_draft_repos", lambda: {REPO})
        monkeypatch.setattr(hh, "_default_reader", lambda: lambda repo, n: {"head": str(n)})
        yield c, tid, {"id": tid, "runs": [{"metadata": md}]}, home


def test_owner_and_helpers(board):
    c, tid, _, _ = board
    prs._link(c, tid, PrRef(REPO, 33), role="works_on", source="verb")
    c.commit()
    assert owner.card_pr_targets(c, tid) == {(REPO, 22), (REPO, 33)}
    assert not owner.pr_cards(c, (REPO, 11))
    assert owner.pr_cards(c, (REPO, 33)) == [(tid, "done", "worker")]
    assert grants.card_pr_keys(c, tid) == {str(OWN)}
    c.execute("INSERT INTO pr_authors SELECT run_id, repo, number, task_id, 'worker', 1, 'handback', 1 FROM card_prs "
              "WHERE number = 22")
    assert grants.authored_pr_keys(c, ["worker"], task_id=tid) == {str(OWN), f"{REPO}#33"}   # a helper pushes too
    assert grants.authored_pr_keys(c, ["worker"], candidates=[str(OTHER), str(OWN)]) == {str(OWN)}
    c.execute("DELETE FROM pr_authors")   # a run without author rows, from before them: its metadata still counts
    assert grants.authored_pr_keys(c, ["worker"], candidates=[str(OTHER), str(OWN)]) == {str(OWN), str(OTHER)}
    assert not grants.authored_pr_keys(c, ["someone"], task_id=tid)


def test_live_queries(board):
    c, tid, card, _ = board
    assert session.card_prs(card) == [(REPO, 22)]
    assert successors.honour_successors(c, tid, [str(OTHER)]) == [str(OWN)]
    assert after._fleet_refs(c, tid) == [OWN]
    assert gate._own_pr_states(kb, c, tid, lambda repo, n: {"state": "open", "head_sha": str(n)}) == [("OPEN", "22")]
    assert verb._routed_pr_head(c, tid) == ("22", str(OWN))
    assert op.find_done_with_open_pr(c, query_fn=lambda *_: {"state": "OPEN"})[0]["open_prs"] == [str(OWN)]
    assert not op.find_done_with_open_pr(c, query_fn=lambda *_: {"state": "MERGED"})
    assert not fresh._owns_draft(OTHER, {"head": {"ref": f"worker/{tid}"}}, tid)
    assert fresh._owns_draft(OWN, {}, tid)
    c.execute("UPDATE card_prs SET ended_at=1,end_reason='merged'")
    c.commit()
    assert after._fleet_refs(c, tid) == [OWN]
    assert not fresh._owns_draft(OWN, {}, tid)


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_landing_endings_still_suppress_done_lint(board, mode):
    c, tid, _, home = board
    boards.switch(home, prs=mode, landing="on")
    c.execute("UPDATE card_prs SET ended_at=1,end_reason='merged'")
    c.commit()
    hits = op.find_done_with_open_pr(c, query_fn=lambda *_: {"state": "OPEN"})
    assert [hit["open_prs"] for hit in hits] == ([] if mode == "on" else [[str(OTHER)]])


def test_shadow_never_cuts_over(board, caplog):
    c, tid, card, home = board
    boards.switch(home, prs="shadow")
    assert session.card_prs(card) == [(REPO, 11)]
    assert owner.pr_cards(c, (REPO, 11)) == [(tid, "done", "worker")]
    assert f"record_mismatch name=prs key={tid}" in caplog.text
    c.execute("DROP TABLE card_prs")
    boards.switch(home, prs="on")
    with pytest.raises(records.RecordsUnreadable):
        session.card_prs(card)
    boards.switch(home, prs="shadow")
    assert session.card_prs(card) == [(REPO, 11)]
    boards.switch(home, prs="off")
    assert session.card_prs(card) == [(REPO, 11)]
    assert owner.card_pr_targets(c, tid) == {(REPO, 11)}


@pytest.mark.parametrize("open_only", [True, False])
def test_default_reader_still_searches_every_board(board, open_only):
    c, tid, _, _ = board
    kb.create_board("other")
    with kb.connect_closing(board="other") as other:
        second = kb.create_task(other, title="second", board="other")
        prs._link(other, second, OTHER, role="implements", source="verb")
        other.commit()
        for task, db, ref in ((tid, c, OWN), (second, other, OTHER)):
            expected = prs.cards_for_pr(ref.repo, ref.number, open_only=open_only)
            assert expected and prs.prs_for_card(task, open_only=open_only) == expected
            assert prs.prs_for_card(task, open_only=open_only, conn=None) == expected
            assert prs.prs_for_card(task, open_only=open_only, conn=db) == expected
        assert not prs.prs_for_card(second, conn=c)
    c.execute("DROP TABLE card_prs")
    with pytest.raises(records.RecordsUnreadable):
        prs.prs_for_card(tid, conn=c)


def test_snapshot_uses_own_switch_and_board(board):
    import sqlite3
    c, tid, _, home = board
    snapshot = home / "snapshot"
    snapshot.mkdir()
    boards.switch(snapshot, prs="on")
    c.execute("UPDATE tasks SET session_id='snapshot' WHERE id=?", (tid,))
    c.commit()
    with sqlite3.connect(snapshot / "kanban.db") as dest:
        c.backup(dest)
    c.execute("DELETE FROM card_prs")
    c.commit()
    for mode in ("on", "off"):
        boards.switch(home, prs=mode)
        report = session.build(snapshot, ["snapshot"], pr_query=lambda *_: "OPEN")
        assert report["states"] == {(REPO, 22): "OPEN"}
        assert next(g for g in report["gates"] if g["row"] == "6b")["status"] == "FAIL"


def test_rebase_spawn_guard_without_ownership(board, monkeypatch):
    c, tid, _, _ = board
    monkeypatch.setattr(owner, "pr_state", lambda *_: "open")
    helper = kb.create_task(c, title="fold main", idempotency_key=f"rebase:{OWN}@9339c44b")
    c.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))
    c.commit()
    assert [o["task_id"] for o in owner.spawn_owners(c, helper)] == [tid]
    assert not grants.card_pr_keys(c, helper)
    c.execute("UPDATE tasks SET status='running' WHERE id=?", (helper,))
    assert [o["task_id"] for o in owner.spawn_owners(c, tid)] == [helper]


def test_parked_dependency_is_not_ownership(board):
    c, tid, _, _ = board
    parent = kb.create_task(c, title="park", assignee="worker")
    keep = PrRef(REPO, 33)
    prs._link(c, parent, OTHER, role="implements", source="handback")
    prs._link(c, parent, keep, role="implements", source="handback")
    c.commit()
    targets = [{"closed": str(OTHER), "successor": str(OWN), "token": "SUPERSEDED-BY"}]
    assert successors.park(c, parent, targets, own_prs=[str(OTHER), str(keep)])
    assert prs.implementer_card(REPO, 22).task_id == tid
    assert grants.card_pr_keys(c, parent) == {str(keep)}
    assert set(after._fleet_refs(c, parent)) == {keep, OWN}
    states = gate._own_pr_states(kb, c, parent, lambda repo, n: {"state": "open", "head_sha": str(n)})
    assert set(states) == {("OPEN", "22"), ("OPEN", "33")}


@pytest.mark.parametrize("reader", ["owner", "grant"])
def test_reverse_lookup_uses_transaction(board, reader):
    c, tid, _, _ = board
    c.execute("BEGIN")
    prs._link(c, tid, OTHER, role="implements", source="handback")
    assert not prs.cards_for_pr(REPO, 11)
    if reader == "owner":
        assert owner.pr_cards(c, (REPO, 11)) == [(tid, "done", "worker")]
    else:
        assert grants.authored_pr_keys(c, ["worker"], task_id="review", candidates=[str(OTHER)]) == {str(OTHER)}


def test_abandoned_parent_is_not_prless(board):
    c, tid, _, home = board
    boards.switch(home, prs="on", landing="on")
    c.execute("UPDATE card_prs SET ended_at=2, end_reason='abandoned'")
    assert after._fleet_refs(c, tid) == [OWN]


def test_repeated_handback_routes_existing_link(board):
    c, tid, _, _ = board
    for ref in (OWN, OTHER, OWN):
        meta = {"pr_url": str(ref)}
        c.execute("UPDATE task_runs SET metadata=? WHERE task_id=?", (json.dumps(meta), tid))
        prs.record_handback(c, tid, meta, run_id=kb.latest_run(c, tid).id)
    assert verb._routed_pr_head(c, tid) == ("22", str(OWN))


def test_routed_head_prefers_latest_active(board):
    c, tid, _, _ = board
    prs._link(c, tid, OTHER, role="implements", source="handback")
    c.commit()
    assert verb._routed_pr_head(c, tid) == ("11", str(OTHER))
    c.execute("UPDATE card_prs SET ended_at=1,end_reason='merged' WHERE number=11")
    c.commit()
    assert verb._routed_pr_head(c, tid) == ("22", str(OWN))


def test_draft_shadow_ambiguity(board, caplog):
    c, tid, _, home = board
    kb.create_board("other")
    with kb.connect_closing(board="other") as other:
        second = kb.create_task(other, title="second", board="other")
        prs._link(other, second, OWN, role="implements", source="verb")
        other.commit()
    pr = {"head": {"ref": f"worker/{tid}"}}
    with pytest.raises(prs.AmbiguousOwner):
        fresh._owns_draft(OWN, pr, tid)
    boards.switch(home, prs="shadow")
    assert fresh._owns_draft(OWN, pr, tid)
    assert "AmbiguousOwner" in caplog.text


def test_reassigned_implementation_still_excludes_author(board):
    c, tid, _, _ = board
    c.execute("UPDATE card_prs SET ended_at=1,end_reason='reassigned'")
    c.commit()
    assert not grants.card_pr_keys(c, tid)
    assert grants.authored_pr_keys(c, ["worker"], candidates=[str(OWN)]) == {str(OWN)}
