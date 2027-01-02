"""``pr_authors``: who worked on a PR, kept apart from which card has it. The row answers need no run metadata."""
from __future__ import annotations

import json
import sqlite3

import pytest

from tests.hermes_cli import kanban_records_board as rec
from tests.hermes_cli.test_kanban_records_prs import _cli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_open_pr as op
from hermes_cli import kanban_records_prs as krp
from hermes_cli import kanban_sign_grants as grants
from hermes_cli import record_switch

REPO = "ang-ventures/hermes-home"
PR, OTHER = f"{REPO}#11", f"{REPO}#12"
APPROVE = "review_coverage: " + json.dumps({"verdict": "approve", "head_sha": "a" * 40, "pr": PR})


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = rec.isolate(tmp_path, monkeypatch)
    monkeypatch.setattr(op, "query_pr_state", lambda repo, number: {"state": "MERGED"})
    kb.init_db()
    return home


@pytest.fixture
def conn(home):
    with kb.connect_closing() as c:
        yield c


def _run(conn, tid, profile, metadata):
    conn.execute("UPDATE tasks SET status = 'ready', assignee = ? WHERE id = ?", (profile, tid))
    assert kb.claim_task(conn, tid)
    assert kb.complete_task(conn, tid, summary="ok", metadata=metadata, force=True)


def _cards(conn):
    """owner: built the PR, then another profile took the card over. helper: approved it, then pushed to it.
    reader: approved another PR, and names it only as the survivor of its own work."""
    cards = {name: kb.create_task(conn, title=name, assignee="worker") for name in ("owner", "helper", "reader")}
    _run(conn, cards["owner"], "worker", {"pr_url": PR})
    _run(conn, cards["owner"], "builder", {"note": "read only"})
    conn.execute("DELETE FROM card_prs WHERE task_id != ?", (cards["owner"],))
    krp._link(conn, cards["helper"], krp._one_ref(PR), role=krp.WORKS_ON, source="stamp")
    _run(conn, cards["helper"], "second", {"pr_url": PR})
    krp._link(conn, cards["reader"], krp._one_ref(OTHER), role=krp.WORKS_ON, source="stamp")
    _run(conn, cards["reader"], "third", {"survivor": {"refs": [{"pr": OTHER}]}})
    return cards


def _signs(conn, cards):
    out = {(name, who): grants.authored_pr_keys(conn, [who], task_id=tid)
           for name, tid in cards.items() for who in ("worker", "builder", "second", "third")}
    out.update({who: grants.authored_pr_keys(conn, [who], candidates=[PR]) for who in ("worker", "builder", "second", "third")})
    return out


def _mode(home, mode):
    rec.switch(home, prs=mode)
    record_switch.mode("prs", fresh=True)


def _forget(conn):
    conn.execute("UPDATE task_runs SET metadata = NULL")


@pytest.mark.parametrize("rebuilt", [False, True])
def test_signing_needs_no_metadata(home, conn, rebuilt):
    cards = _cards(conn)
    _mode(home, "on")
    if rebuilt:
        conn.execute("DELETE FROM pr_authors")
        assert _cli("--board", "default", "records", "rebuild", "--check") == 1
        assert _cli("--board", "default", "records", "rebuild", "--apply") == 0
        assert _cli("--board", "default", "records", "rebuild", "--check") == 0
    before = _signs(conn, cards)
    _forget(conn)
    assert _signs(conn, cards) == before
    assert before["helper", "second"] == {PR} == before["second"]      # a helper may not sign for what it pushed to
    assert before["owner", "worker"] == {PR} == before["owner", "builder"]   # nor may who took the card over
    # Survivor evidence is somebody else's work. (The rebuild also gives the card an ``implements`` row for it, as the
    # text reads it, so there the refusal stands.)
    assert not conn.execute("SELECT 1 FROM pr_authors WHERE profile = 'third'").fetchone()
    assert rebuilt or not before["reader", "third"]


@pytest.mark.parametrize("rebuilt", [False, True])
def test_supersession_needs_no_metadata(home, conn, rebuilt):
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"pr_url": f"https://github.com/{PR.replace('#', '/pull/')}",
                              "survivor": {"refs": [{"pr": f"{REPO}#13"}]}})
    if rebuilt:
        conn.execute("DELETE FROM pr_authors")
        assert _cli("--board", "default", "records", "rebuild", "--apply") == 0
    legacy = [pr for run in kb.list_runs(conn, tid) for pr in op.authored_pr_refs(run.metadata)]
    assert op.extract_pr_refs(*krp.own_work(conn, tid)) == op.extract_pr_refs(*legacy) != []
    _forget(conn)
    assert krp.own_work(conn, tid) == [PR]


@pytest.mark.parametrize("name", ["apollo", "apollo/operator", "human"])
def test_an_unproven_operator_name_is_in_no_author_row(home, conn, monkeypatch, name):
    """Who types the hand-back is not the author: the row has the profile stored on the run. What the caller says in a
    comment is recorded under the comment's stored author (#2778)."""
    monkeypatch.setenv("HERMES_PROFILE", name)
    monkeypatch.delenv(kb.OPERATOR_TOKEN_ENV, raising=False)
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert _cli("--board", "default", "comment", tid, APPROVE) == 0
    assert _cli("--board", "default", "complete", tid, "--summary", "ok", "--metadata", json.dumps({"pr_url": PR})) == 0
    rows = conn.execute("SELECT a.profile, r.profile FROM pr_authors a JOIN task_runs r ON r.id = a.run_id").fetchall()
    assert [tuple(r) for r in rows] == [("worker", "worker")]
    said = conn.execute("SELECT author FROM task_comments UNION ALL SELECT by_actor FROM pr_verdicts").fetchall()
    assert [r[0] for r in said] == [f"unverified:{name}"] * 2
    assert not grants.authored_pr_keys(conn, [name, f"unverified:{name}"], task_id=tid, candidates=[PR])


def test_a_pr_named_only_as_the_reviewed_one_is_no_own_work(conn):
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"pr": PR})
    assert conn.execute("SELECT profile, own FROM pr_authors").fetchall()[0][:] == ("worker", 0)
    assert krp.own_work(conn, tid) == [] and krp.authored(conn, ["worker"], tid, []) == {(tid, REPO, 11)}


def test_authorship_outlives_the_link_and_ends_with_a_mistake(home, conn):
    _mode(home, "on")
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"pr_url": PR})
    conn.execute("UPDATE card_prs SET ended_at = 1, end_reason = 'mistake'")
    assert not grants.authored_pr_keys(conn, ["worker"], task_id=tid)
    conn.execute("DELETE FROM card_prs")
    assert grants.authored_pr_keys(conn, ["worker"], task_id=tid) == {PR}
    assert grants.authored_pr_keys(conn, ["worker"], candidates=[PR]) == {PR}


def test_an_edit_replaces_the_authors_and_a_deleted_card_takes_them_along(conn):
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"pr_url": PR})
    assert kb.edit_task(conn, tid, result="r", metadata={"pr_url": OTHER})
    assert krp.own_work(conn, tid) == [OTHER]
    assert kb.delete_task(conn, tid) and not conn.execute("SELECT 1 FROM pr_authors").fetchone()


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_a_failing_author_row_takes_the_hand_back_back(home, conn, monkeypatch, mode):
    _mode(home, mode)
    tid = kb.create_task(conn, title="t", assignee="worker")
    assert kb.claim_task(conn, tid)

    def refused(*args, **kwargs):
        raise sqlite3.OperationalError("boom")
    monkeypatch.setattr(krp, "write_authors", refused)
    with pytest.raises(sqlite3.OperationalError):
        kb.complete_task(conn, tid, summary="ok", metadata={"pr_url": PR}, force=True)
    assert kb.get_task(conn, tid).status == "running" and kb.list_runs(conn, tid)[-1].ended_at is None


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_off_and_shadow_read_the_metadata(home, conn, mode):
    cards = _cards(conn)
    _mode(home, mode)
    before = _signs(conn, cards)
    conn.execute("DELETE FROM pr_authors")
    assert _signs(conn, cards) == before and before["helper", "second"] == {PR}


def test_a_rebuild_adds_the_pr_an_older_process_edited_in(conn):
    """The gateways restart one by one: an older one can edit a hand-back whose author rows are there."""
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"pr_url": PR})
    conn.execute("UPDATE task_runs SET metadata = ? WHERE task_id = ?", (json.dumps({"own_prs": [PR, OTHER]}), tid))
    assert _cli("--board", "default", "records", "rebuild", "--check") == 1
    assert _cli("--board", "default", "records", "rebuild", "--apply") == 0
    assert krp.own_work(conn, tid) == [PR, OTHER]
    assert [r[0] for r in conn.execute("SELECT source FROM pr_authors ORDER BY number")] == ["handback", "rebuilt"]


def test_an_edit_of_the_result_alone_keeps_the_authors(conn):
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"pr_url": PR})
    _forget(conn)
    assert kb.edit_task(conn, tid, result="corrected")
    assert krp.own_work(conn, tid) == [PR]


@pytest.mark.parametrize("number", [2**63, 99999999999999999999])
def test_a_number_no_row_can_hold_does_not_refuse_the_hand_back(conn, number):
    """Somebody else's PR, mistyped: the hand-back is taken, and the PR beside it gets its row, now and in a rebuild."""
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"pr": f"other/repo#{number}", "pr_url": PR})
    assert kb.edit_task(conn, tid, result="r", metadata={"pr": f"other/repo#{number}", "pr_url": PR})
    assert krp.authored(conn, ["worker"], tid, []) == {(tid, REPO, 11)}
    conn.execute("DELETE FROM pr_authors")
    assert _cli("--board", "default", "records", "rebuild", "--apply") == 0
    assert _cli("--board", "default", "records", "rebuild", "--check") == 0
    assert krp.authored(conn, ["worker"], tid, []) == {(tid, REPO, 11)}


def test_a_routed_run_from_before_own_prs_is_an_author_for_signing_only(conn):
    tid = kb.create_task(conn, title="t", assignee="worker")
    _run(conn, tid, "worker", {"note": "x"})
    run = kb.list_runs(conn, tid)[-1].id
    krp.write_authors(conn, run, tid, "worker", {"auto_routed_open_prs": [PR]}, source="handback", at=1)
    krp.write_authors(conn, run, tid, "worker", {"auto_routed_open_prs": [OTHER], "own_prs": []}, source="handback", at=1)
    assert krp.authored(conn, ["worker"], tid, []) == {(tid, REPO, 11)} and krp.own_work(conn, tid) == []


def test_undo_takes_only_the_rebuilt_authors_back(conn):
    old, new = (kb.create_task(conn, title=t, assignee="worker") for t in ("old", "new"))
    _run(conn, old, "worker", {"pr_url": PR})
    conn.execute("DELETE FROM pr_authors")
    _run(conn, new, "worker", {"pr_url": OTHER})
    assert _cli("--board", "default", "records", "rebuild", "--apply") == 0
    assert krp.own_work(conn, old) == [PR]
    assert _cli("--board", "default", "records", "rebuild", "--undo", "--apply") == 0
    assert krp.own_work(conn, old) == [] and krp.own_work(conn, new) == [OTHER]
