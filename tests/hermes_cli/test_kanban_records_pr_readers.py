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
    assert grants.authored_pr_keys(c, ["worker"], task_id=tid) == {str(OWN)}
    assert grants.authored_pr_keys(c, ["worker"], candidates=[str(OTHER), str(OWN)]) == {str(OWN)}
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
    for mode in ("shadow", "on"):
        boards.switch(home, prs=mode)
        with pytest.raises(records.RecordsUnreadable):
            session.card_prs(card)
    boards.switch(home, prs="off")
    assert session.card_prs(card) == [(REPO, 11)]
    assert owner.card_pr_targets(c, tid) == {(REPO, 11)}
