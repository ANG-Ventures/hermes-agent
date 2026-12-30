"""Landing records and parity with a legacy release on a copy of the board."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from gateway import kanban_owner_wake as wake
from hermes_cli import kanban_after_merge as am, kanban_db as kb, kanban_db_capture as cap
from hermes_cli import kanban_continuation as continuation, kanban_db_dispatch as dispatch
from hermes_cli import kanban_db_graph as graph, kanban_linear_out as out, kanban_linear_relations as relations
from hermes_cli import kanban_release_readers as release_readers, kanban_session_closeout as closeout, kanban_status_move as move
from tests.hermes_cli.test_kanban_after_merge import kanban_home, _oracle, _parent_with_pr


@pytest.fixture
def board(kanban_home):
    (kanban_home / "config.yaml").write_text("records: {landing: 'on'}\n")
    with kb.connect() as conn:
        yield conn


def pair(conn):
    parent = _parent_with_pr(conn)
    child = kb.create_task(conn, title="check", assignee="daedalus", parents=[parent], parents_kind="after-merge")
    conn.execute("UPDATE tasks SET session_id='demo' WHERE id=?", (child,))
    conn.execute("UPDATE tasks SET origin_host='other' WHERE id=?", (parent,))
    return parent, child


def answers(conn, parent, child, home):
    pool = SimpleNamespace(pool_hosts=[SimpleNamespace(name="here", profiles=["daedalus"])])
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (child,)).fetchone()
    return {
        "dashboard": move._parents_blocking_ready(conn, child),
        "linear": out._gating_parents(conn, child),
        "relations": relations._gating(conn, child, parent),
        "capture": sorted(cap.linear_required_by(conn, child)),
        "graph": next(c["waiting"] for c in graph.lane_cards("default", "daedalus") if c["id"] == parent),
        "closeout": next(c["open_parents"] for c in closeout.load_cards(home, ["demo"])[0] if c["id"] == child),
        "placement": dispatch._linked_ids(conn, [child], mode="kinds"),
        "continuation": continuation.origin_hard_refusal(conn, row, pool, "here"),
        "wake": wake.gated_ready_children(kb, conn, parent),
        "archive": [r["id"] for r in kb._waiting_children(conn, parent)],
        "claim": kb._parents_satisfied(conn, child),
    }


def test_reader_parity(board, kanban_home):
    p, c = pair(board)
    before = answers(board, p, c, kanban_home)
    board.execute("INSERT INTO task_link_releases VALUES (?,?,1,'merged')", (p, c))
    released = answers(board, p, c, kanban_home)
    board.execute("UPDATE task_links SET kind='derived-from'")
    legacy = answers(board, p, c, kanban_home)
    # Apollo ruling B (850327): placement and split-brain safety use raw provenance.
    assert released.pop("placement") == before["placement"] == {c: ("after-merge", p)}
    assert released.pop("continuation") == before["continuation"] == f"split brain: {c} state on here, {p} state on other"
    assert legacy.pop("placement") == {} and legacy.pop("continuation") is None
    assert released == legacy


def test_release(board):
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    assert kb.parent_links(board, c) == [(p, "after-merge")]
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == []
    kb.recompute_ready(board)
    assert kb.claim_task(board, c)


def test_wake(board):
    p, c = pair(board)
    board.execute("INSERT INTO task_link_releases VALUES (?,?,1,'merged')", (p, c))
    board.execute("UPDATE tasks SET status='done' WHERE id=?", (p,))
    assert not wake.gated_ready_children(kb, board, p)


def test_checkpoint(board):
    from hermes_cli import kanban_linear_checkpoint as cp
    p, c = pair(board)
    board.execute("INSERT INTO task_link_releases VALUES (?,?,1,'merged')", (p, c))
    held = cp._withheld([(p, c, "after-merge")], {p}, {c}, {}, {p, c}, conn=board)
    assert held["kinds"] == {"after-merge": 1}


def test_unknown_and_unreadable(board):
    from hermes_cli.kanban_card_state import card_landing
    p, c = pair(board)
    assert card_landing(board, p) == "unknown"  # PR in run text is not a row
    board.execute("UPDATE tasks SET status='done' WHERE id=?", (p,))
    board.execute("DROP TABLE card_prs")
    assert card_landing(board, p) == "unknown"
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == []
    assert am.release_prless_closed_parents(board) == []
    assert not kb._parents_satisfied(board, c)


def test_landing(board, monkeypatch):
    from hermes_cli import kanban_pr_gate as gate, kanban_open_pr as lint
    from hermes_cli.kanban_card_state import card_landing
    p = kb.create_task(board, title="work", body="no-pr: measurement")
    assert card_landing(board, p) == "not_expected"
    for number, role in enumerate(["implements", "implements", "works_on"], 1):
        board.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) "
                      "VALUES (?,'ang-ventures/hermes-agent',?,?,'verb',1)", (p, number, role))
    board.execute("UPDATE tasks SET status='done',completed_at=1 WHERE id=?", (p,))
    oracle = _oracle("OPEN")
    assert len(lint.find_done_with_open_pr(board, now=2, query_fn=oracle)[0]["open_prs"]) == 2
    monkeypatch.setattr(gate, "query_pr", oracle)
    assert card_landing(board, p) == "pending"
    monkeypatch.setattr(gate, "query_pr", lambda repo, n: {"state": "MERGED", "mergeCommitSha": str(n) * 40})
    monkeypatch.setattr(gate, "is_deployed", lambda tree, sha: sha.startswith("1"))
    assert card_landing(board, p) == "merged"
    monkeypatch.setattr(gate, "is_deployed", lambda tree, sha: True)
    assert card_landing(board, p) == "live"


def test_linear_rebuild(board, kanban_home):
    from tests.hermes_cli import test_kanban_linear_in as rig
    p = kb.create_task(board, title="first")
    c = kb.create_task(board, title="next", parents=[p], parents_kind="after-merge")
    assert kb.complete_task(board, p, summary="finished")
    kb.recompute_ready(board)
    rebuilt, enrollment = rig._new_board(kanban_home, "rebuilt.db")
    page = rig.lin.Page(tuple(rig._issue(issue, task_id=tid, title=kb.get_task(board, tid).title)
                              for issue, tid in [(rig.ISSUE_D, p), (rig.ISSUE_N, c)]), "end")
    # kanban_linear_rebuild provides the lock; linear_in.rebuild runs intake at cursor zero.
    rig.lin.rebuild(rebuilt, enrollment, rig.FakeTransport({None: page}))
    ids = [rig.intake.candidate_task_id(rig.INTAKE, i) for i in (rig.ISSUE_D, rig.ISSUE_N)]
    assert [kb.get_task(rebuilt, i).status for i in ids] == ["blocked", "blocked"]
    def snapshot(db, pair):
        closes = [db.execute("SELECT close_kind FROM tasks WHERE id=?", (i,)).fetchone()[0] for i in pair]
        releases = [r[0] for r in db.execute("SELECT released_why FROM task_link_releases WHERE parent_id=? AND child_id=?", pair)]
        return {"tasks.close_kind": closes, "task_link_releases": releases}
    a, b = snapshot(board, (p, c)), snapshot(rebuilt, ids)
    assert [(k, a[k], b[k]) for k in a if a[k] != b[k]] == [
        ("tasks.close_kind", ["completed", None], [None, None]),
        ("task_link_releases", ["parent_closed_without_pr"], [])]
    # Neither is missed. Both cards came back open, where close_kind is NULL by definition, and no edge came back, so
    # there is nothing a release row could satisfy: the readers answer the same with the old rows put in.
    assert kb.parent_links(rebuilt, ids[1]) == []
    def read():
        return kb.gating_parents(rebuilt, ids[1]), kb.unsatisfied_parents(rebuilt, ids[1]), move._parents_blocking_ready(rebuilt, ids[1])
    without = read()
    rebuilt.execute("INSERT INTO task_link_releases VALUES (?,?,1,'merged')", ids)
    assert read() == without == ([], [], [])


def test_linear_rebuild_keeps_the_records_of_a_card_it_finds(board):
    from tests.hermes_cli import test_kanban_linear_in as rig
    db, enrollment = rig._new_board(kb.kanban_home(), "kept.db")
    p, c = pair(db)
    assert am.release_merged_edges(db, query_fn=_oracle("MERGED")) == [(p, c)]
    assert kb.complete_task(db, p, summary="finished", metadata={"no_pr": True, "close_kind": "not_needed"})
    rig._confirm_all(db, enrollment)
    release = tuple(db.execute("SELECT * FROM task_link_releases").fetchone())
    page = rig.lin.Page(tuple(rig._issue(issue, task_id=tid, title="from Linear")
                              for issue, tid in [(rig.ISSUE_D, p), (rig.ISSUE_N, c)]), "end")
    rig.lin.rebuild(db, enrollment, rig.FakeTransport({None: page}))
    assert kb.get_task(db, p).title == "from Linear"
    assert close_kind(db, p) == "not_needed"
    assert tuple(db.execute("SELECT * FROM task_link_releases").fetchone()) == release
    assert kb._parents_satisfied(db, c)


@pytest.mark.parametrize("value,write", [("on", False), ("invalid", False), ("shadow", True)])
def test_legacy_mode(board, kanban_home, value, write):
    (kanban_home / "config.yaml").write_text(f"records: {{landing: {value}}}\n")
    p = kb.create_task(board, title="first")
    c = kb.create_task(board, title="next", parents=[p], parents_kind="after-merge")
    assert kb.complete_task(board, p, summary="finished")
    kb.recompute_ready(board)
    assert kb.parent_links(board, c) == [(p, "derived-from")]
    assert bool(board.execute("SELECT * FROM task_link_releases").fetchall()) is write
    assert board.execute("SELECT close_kind FROM tasks WHERE id=?", (p,)).fetchone()[0] == ("completed" if write else None)


def test_relink_and_unlink(board):
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    kb.recompute_ready(board)
    assert kb.unsatisfied_parents(board, c) == []
    assert kb.link_tasks(board, p, c, kind="after-merge")
    assert not kb._parents_satisfied(board, c)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    assert kb.unlink_tasks(board, p, c)
    assert not board.execute("SELECT 1 FROM task_link_releases").fetchall()


def test_superseded_and_archive(board):
    def kind(tid):
        return board.execute("SELECT close_kind FROM tasks WHERE id=?", (tid,)).fetchone()[0]
    a = kb.create_task(board, title="first", assignee="daedalus")
    assert kb.claim_task(board, a)
    assert kb.complete_task(board, a, superseded_by="t_0c5ac29a -> #889")
    assert kind(a) == "superseded"
    assert kb.archive_task(board, a) and kind(a) == "superseded"
    b = kb.create_task(board, title="discard")
    assert kb.archive_task(board, b) and kind(b) == "abandoned"


def test_record_only_parent_is_not_prless(board):
    p = kb.create_task(board, title="first")
    c = kb.create_task(board, title="next", parents=[p], parents_kind="after-merge")
    board.execute("UPDATE tasks SET status='done' WHERE id=?", (p,))
    board.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) "
                  "VALUES (?,'ang-ventures/hermes-agent',4,'implements','verb',1)", (p,))
    assert not am.release_prless_closed_parents(board)
    assert not am.release_merged_edges(board, query_fn=_oracle("OPEN"))
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]


def close_kind(conn, task):
    return conn.execute("SELECT close_kind FROM tasks WHERE id=?", (task,)).fetchone()[0]


@pytest.mark.parametrize("target,kind", [("done", "completed"), ("archived", "abandoned"), ("todo", None)])
def test_triage_close(board, target, kind):
    task = kb.create_task(board, title="decide", triage=True)
    assert kb.triage_resolve_task(board, task, to=target, reason="decision")[0]
    assert close_kind(board, task) == kind


def test_archive_historical_done(board):
    task = kb.create_task(board, title="historical")
    board.execute("UPDATE tasks SET status='done' WHERE id=?", (task,))
    assert kb.archive_task(board, task)
    assert close_kind(board, task) == "completed"


def test_capture_and_dashboard_share_landing_read(kanban_home):
    from unittest.mock import patch

    (kanban_home / "config.yaml").write_text("records: {landing: 'off'}\n")
    with kb.connect() as setup:
        parent, child = pair(setup)
    # The age: a slow machine must not add a read.
    with (kb.connect() as conn, patch.object(release_readers, "_LANDING_AGE_S", 3600),
          patch.object(kb.record_switch, "mode", wraps=kb.record_switch.mode) as mode):
        for _ in range(50):
            assert set(cap.linear_required_by(conn, child)) == {parent, child}
            assert [row["id"] for row in move._parents_blocking_ready(conn, child)] == [parent]
        assert sum(call.args == ("landing",) for call in mode.call_args_list) <= 1


def test_landing_reads_per_tick(board, kanban_home, monkeypatch):
    parent = kb.create_task(board, title="gate")
    kids = [kb.create_task(board, title=f"child {i}", parents=[parent], parents_kind="after-merge")
            for i in range(12)]
    board.executemany("INSERT INTO task_link_releases VALUES (?,?,1,'merged')", [(parent, k) for k in kids])
    reads = []
    mode = kb.record_switch.mode

    def count(name, **kwargs):
        if name == "landing":
            reads.append(name)
        return mode(name, **kwargs)

    monkeypatch.setattr(kb.record_switch, "mode", count)
    monkeypatch.setattr(release_readers, "_LANDING_AGE_S", 3600)
    for value in ("off", "on"):
        (kanban_home / "config.yaml").write_text(f"records: {{landing: '{value}'}}\n")
        reads.clear()
        assert kb.recompute_ready(board) == (len(kids) if value == "on" else 0)
        assert [kb._parents_satisfied(board, k) for k in kids] == [value == "on"] * len(kids)
        assert len(reads) <= 3


def test_direct_reopen_clears_kind_at_status_change(board):
    task = kb.create_task(board, title="finished")
    assert kb.complete_task(board, task, summary="local", metadata={"no_pr": True})
    assert close_kind(board, task) == "completed"
    board.execute("CREATE TEMP TABLE reopened(kind TEXT)")
    board.execute("""CREATE TEMP TRIGGER observe_reopen AFTER UPDATE OF status ON tasks
                     WHEN OLD.status='done' AND NEW.status='todo'
                     BEGIN INSERT INTO reopened VALUES (NEW.close_kind); END""")
    assert move._apply_status(board, task, "todo", None, "unexpected status")
    assert close_kind(board, task) is None
    assert board.execute("SELECT kind FROM reopened").fetchone()[0] is None


def test_direct_reopen(board):
    parent = kb.create_task(board, title="first")
    child = kb.create_task(board, title="second", parents=[parent])
    for task in (parent, child):
        assert kb.complete_task(board, task, summary="local", metadata={"no_pr": True})
        kb.recompute_ready(board)
        assert close_kind(board, task) == "completed"
    assert move._set_status_direct(board, parent, "ready")
    assert [close_kind(board, task) for task in (parent, child)] == [None, None]


def test_partial_lint(board):
    from hermes_cli import kanban_open_pr as lint
    task = kb.create_task(board, title="mixed")
    board.execute("UPDATE tasks SET status='done',completed_at=1,result=? WHERE id=?",
                  ("ANG-Ventures/hermes-agent#1 ANG-Ventures/hermes-agent#2", task))
    board.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at,ended_at,end_reason) "
                  "VALUES (?,'ang-ventures/hermes-agent',1,'implements','verb',1,2,'merged')", (task,))
    oracle = _oracle("OPEN")
    assert lint.find_done_with_open_pr(board, now=2, query_fn=oracle)[0]["open_prs"] == ["ANG-Ventures/hermes-agent#2"]


@pytest.mark.parametrize("states", [("OPEN", "CLOSED"), ("CLOSED", "OPEN")])
def test_mixed_landing(board, monkeypatch, states):
    from hermes_cli import kanban_pr_gate as gate, kanban_card_state as landing
    task = kb.create_task(board, title="mixed")
    for number in (1, 2):
        board.execute("INSERT INTO card_prs(task_id,repo,number,role,source,created_at) "
                      "VALUES (?,'ang-ventures/hermes-agent',?,'implements','verb',1)", (task, number))
    monkeypatch.setattr(gate, "query_pr", lambda repo, n: {"state": states[n-1]})
    assert landing.card_landing(board, task) == "abandoned"


def test_rollback_relink(board, kanban_home):
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    kb.recompute_ready(board)
    # Operator undo must also work when the old runtime handles the next link.
    board.executescript("""BEGIN IMMEDIATE;
        UPDATE task_links SET kind='derived-from' WHERE kind='after-merge' AND EXISTS
          (SELECT 1 FROM task_link_releases r WHERE r.parent_id=task_links.parent_id AND r.child_id=task_links.child_id);
        DELETE FROM task_link_releases;
        COMMIT;""")
    config = kanban_home / "config.yaml"
    config.write_text("records: {landing: 'off'}\n")
    assert kb.link_tasks(board, p, c, kind="after-merge")
    config.write_text("records: {landing: 'on'}\n")
    assert not kb._parents_satisfied(board, c)

@pytest.mark.parametrize("kind", ["superseded", "external"])
def test_historical_reason(board, kanban_home, kind):
    cfg = kanban_home / "config.yaml"
    cfg.write_text("records: {landing: 'off'}\n")
    task = kb.create_task(board, title="historical", assignee="daedalus")
    assert kb.claim_task(board, task)
    args = (dict(superseded_by="t_0c5ac29a -> #889") if kind == "superseded" else
            dict(external="https://example.org/issues/1", watcher="watch"))
    assert kb.complete_task(board, task, **args)
    assert close_kind(board, task) is None
    cfg.write_text("records: {landing: 'on'}\n")
    assert kb.archive_task(board, task)
    assert close_kind(board, task) == kind


def test_shadow_delete_failure(board, kanban_home):
    cfg = kanban_home / "config.yaml"
    cfg.write_text("records: {landing: shadow}\n")
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    board.execute("UPDATE task_runs SET metadata=replace(metadata, '4242', '4243') WHERE task_id=?", (p,))
    board.execute("PRAGMA max_page_count=" + str(board.execute("PRAGMA page_count").fetchone()[0] + 100))
    kb.link_tasks(board, p, c, kind="after-merge")
    # The relink forgets the row in its own transaction, so the full file that stops a shadow write does not matter.
    assert not board.execute("SELECT 1 FROM task_link_releases").fetchone()
    cfg.write_text("records: {landing: 'on'}\n")
    assert not kb._parents_satisfied(board, c)
    assert am.release_merged_edges(board, query_fn=_oracle("OPEN")) == []


def test_linear_overlay(board):
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    kb.recompute_ready(board)
    before = tuple(board.execute("SELECT * FROM task_link_releases").fetchone())
    cap.enroll(board, "overlay")
    board.execute(relations._DDL)
    sync = relations._Run(board, None, frozenset({"person"}), False)
    row = relations._Row(c, "issue", "P-1", "relation", "1", p)
    assert sync._link(row, "person") == ""
    assert kb.parent_links(board, c) == [(p, "blocks")] and not kb._parents_satisfied(board, c)
    row, = relations._rows(board)
    sync.rows = {(c, row.blocker): row}
    sync._gone(row, relations.CardRelations("2", {}, True, {row.name: [("rb", "person", "2")]}))
    assert kb.parent_links(board, c) == [(p, "after-merge")]
    assert tuple(board.execute("SELECT * FROM task_link_releases").fetchone()) == before
    assert kb.get_task(board, c).status == "ready"


def switch(home, mode):
    (home / "config.yaml").write_text(f"records: {{landing: '{mode}'}}\n")


def test_relink_under_off_forgets_the_release(board):
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    switch(kb.kanban_home(), "off")
    board.execute("UPDATE task_runs SET metadata=replace(metadata, '4242', '4243') WHERE task_id=?", (p,))
    kb.link_tasks(board, p, c, kind="after-merge")
    switch(kb.kanban_home(), "on")
    with kb.connect_closing() as conn:
        assert not kb._parents_satisfied(conn, c)
        assert am.release_merged_edges(conn, query_fn=_oracle("OPEN")) == []


def test_unlink_under_off_forgets_the_release(board):
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    switch(kb.kanban_home(), "off")
    assert kb.unlink_tasks(board, p, c)
    assert not board.execute("SELECT 1 FROM task_link_releases").fetchone()


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_unknown_close_kind_is_refused(board, mode):
    from hermes_cli import kanban_card_state as landing
    task = kb.create_task(board, title="closed")
    landing.record_close(board, task, "duplicate")
    switch(kb.kanban_home(), mode)
    with pytest.raises(ValueError, match="mistyped"):
        landing.record_close(board, task, "mistyped")
    assert close_kind(board, task) == "duplicate"


@pytest.mark.parametrize("mode", ["shadow", "on"])
@pytest.mark.parametrize("claimed,stored", [("external", "completed"), ("superseded", "completed"), ("mistyped", "completed"),
                                            (["external"], "completed"), ("duplicate", "duplicate")])
def test_metadata_cannot_claim_evidence(board, mode, claimed, stored):
    switch(kb.kanban_home(), mode)
    task = kb.create_task(board, title="closed")
    assert kb.complete_task(board, task, summary="finished", metadata={"close_kind": claimed, "no_pr": True})
    assert kb.latest_run(board, task).outcome == "completed"
    assert close_kind(board, task) == stored


@pytest.mark.parametrize("mode", ["off", "shadow", "on"])
def test_archive_of_a_vanished_card(board, mode):
    switch(kb.kanban_home(), mode)
    task = kb.create_task(board, title="gone")
    board.execute("DELETE FROM tasks WHERE id=?", (task,))
    assert kb.archive_task(board, task) is False


def test_archive_of_a_card_reopened_under_off(board):
    task = kb.create_task(board, title="again")
    assert kb.complete_task(board, task, summary="local", metadata={"no_pr": True})
    switch(kb.kanban_home(), "off")
    assert kb.reopen_task(board, task, actor="apollo", reason="not finished")[0]
    assert close_kind(board, task) == "completed"
    switch(kb.kanban_home(), "on")
    assert kb.archive_task(board, task)
    assert close_kind(board, task) == "abandoned"


def test_archive_keeps_the_reason_of_a_done_card(board):
    task = kb.create_task(board, title="twice")
    assert kb.complete_task(board, task, summary="same as another", metadata={"no_pr": True, "close_kind": "duplicate"})
    assert kb.archive_task(board, task)
    assert close_kind(board, task) == "duplicate"


@pytest.mark.parametrize("first,then", [("off", "on"), ("on", "off")])
def test_held_connection_follows_a_flip(board, monkeypatch, first, then):
    """The linear-watch daemon reads through one connection for as long as it runs, and never ticks."""
    p, c = pair(board)
    board.execute("INSERT INTO task_link_releases VALUES (?,?,1,'merged')", (p, c))
    clock = [kb.time.monotonic()]
    monkeypatch.setattr(kb.time, "monotonic", lambda: clock[0])
    switch(kb.kanban_home(), first)
    with kb.connect_closing(readonly=True) as held:
        assert out._gating_parents(held, c) == ([] if first == "on" else [p])
        switch(kb.kanban_home(), then)
        clock[0] += 1   # the shortest dispatcher tick there is
        assert out._gating_parents(held, c) == ([] if then == "on" else [p])


def test_closeout_reads_the_switch_of_its_root(board, tmp_path, monkeypatch):
    p, c = pair(board)
    board.execute("UPDATE tasks SET status='review' WHERE id=?", (p,))
    board.execute("INSERT INTO task_link_releases VALUES (?,?,1,'merged')", (p, c))
    root, caller = kb.kanban_home(), tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(caller))

    def open_parents():
        return next(card["open_parents"] for card in closeout.load_cards(root, ["demo"])[0] if card["id"] == c)

    switch(caller, "off")
    assert open_parents() == []
    switch(caller, "on")
    switch(root, "off")
    assert open_parents() == [p]


def undo(capsys, *argv):
    import argparse
    from hermes_cli import kanban
    parser = argparse.ArgumentParser()
    kanban.build_parser(parser.add_subparsers())
    capsys.readouterr()
    rc = kanban.kanban_command(parser.parse_args(["kanban", *argv]))
    said = capsys.readouterr()
    return rc, said.out + said.err


def test_undo_restores_the_old_form_on_every_board(board, capsys):
    kb.create_board("second")
    pairs = {}
    for slug in ("default", "second"):
        with kb.connect_closing(board=slug) as conn:
            pairs[slug] = pair(conn)
            assert am.release_merged_edges(conn, query_fn=_oracle("MERGED")) == [pairs[slug]]
            done = kb.create_task(conn, title="done")
            assert kb.complete_task(conn, done, summary="local", metadata={"no_pr": True})
    rc, said = undo(capsys, "records", "landing-undo", "--apply")
    assert rc == 1 and "set it to 'off' first" in said

    switch(kb.kanban_home(), "off")
    with kb.connect_closing() as conn:   # the fault: released, and yet waiting
        assert not kb._parents_satisfied(conn, pairs["default"][1])
    rc, said = undo(capsys, "records", "landing-undo")
    assert rc == 0 and said.count("to change: 1 released edges, 1 release rows, 1 close kinds") == 2
    assert not list(kb.kanban_home().rglob("*.before-landing-undo-*"))

    rc, said = undo(capsys, "records", "landing-undo", "--apply")
    assert rc == 0 and said.count("changed: 1 released edges, 1 release rows, 1 close kinds") == 2
    from hermes_cli import kanban_records as records
    for slug, (p, c) in pairs.items():
        with kb.connect_closing(board=slug) as conn:
            assert kb.parent_links(conn, c) == [(p, "derived-from")] and kb._parents_satisfied(conn, c)
            assert not any(records.landing_left(conn).values())
    backups = list(kb.kanban_home().rglob("*.before-landing-undo-*"))
    assert len(backups) == 2
    for backup in backups:   # each holds its board as it was
        with kb.connect_readonly(backup) as conn:
            assert all(n == 1 for n in records.landing_left(conn).values())
    # Nothing is left: a second run changes nothing and copies nothing.
    assert undo(capsys, "records", "landing-undo", "--apply")[0] == 0
    assert len(list(kb.kanban_home().rglob("*.before-landing-undo-*"))) == 2


def test_undo_changes_nothing_without_its_backup(board, capsys, monkeypatch):
    from hermes_cli import kanban_records as records
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    switch(kb.kanban_home(), "off")
    before = records.landing_left(board)

    def full(**kw):
        raise OSError("no space")

    monkeypatch.setattr(records.tempfile, "mkstemp", full)
    rc, said = undo(capsys, "records", "landing-undo", "--apply")
    assert rc == 1 and "nothing changed: OSError: no space" in said
    assert records.landing_left(board) == before


@pytest.mark.parametrize("missing", [("TABLE task_link_releases", "close_kind"), ("TABLE task_link_releases",), ("close_kind",)])
def test_undo_leaves_a_board_from_before_the_records_byte_equal(board, capsys, missing):
    """No table or no column: nothing to undo, and neither the count nor --apply may migrate the file."""
    switch(kb.kanban_home(), "off")
    kb.create_board("old")
    path = kb.kanban_db_path(board="old")
    with kb.connect_closing(path) as conn:
        kb.create_task(conn, title="old card")
        for what in missing:
            conn.execute(f"DROP {what}" if what.startswith("TABLE") else f"ALTER TABLE tasks DROP COLUMN {what}")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    kb._INITIALIZED_PATHS.clear()   # as in a new process: the next writable open would migrate
    before = path.read_bytes()
    for argv in ((), ("--apply",)):
        rc, said = undo(capsys, "records", "landing-undo", *argv)
        assert rc == 0 and said.count("0 released edges, 0 release rows, 0 close kinds") == 2, said
        assert path.read_bytes() == before
    assert not list(path.parent.glob("*before-landing-undo*"))


def test_undo_refuses_a_pinned_board_of_another_home(board, capsys, tmp_path, monkeypatch):
    from hermes_cli import kanban_records as records
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    other = tmp_path / "other"
    other.mkdir()
    switch(other, "on")   # not the switch this process reads
    board.execute("VACUUM INTO ?", (str(other / "kanban.db"),))
    switch(kb.kanban_home(), "off")
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX")  # kanban-sandbox: off — the sandbox ignores the pin under test; both homes are under tmp_path
    monkeypatch.setenv("HERMES_KANBAN_DB", str(other / "kanban.db"))
    rc, said = undo(capsys, "records", "landing-undo", "--apply")
    assert rc != 0 and "belongs to another home" in said
    with kb.connect_readonly(other / "kanban.db") as conn:
        assert records.landing_left(conn)["released edges"] == 1


def test_undo_backup_keeps_the_locks_of_this_process(board, capsys):
    """/kanban runs in the gateway, beside the dispatcher's connection: the backup may not drop that one's lock."""
    import subprocess
    import sys
    from hermes_cli import kanban_records as records
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    path = kb.kanban_db_path()
    assert board.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    board.execute("BEGIN IMMEDIATE")
    with pytest.MonkeyPatch.context() as mp:   # stop after the backup: the change itself waits for the lock
        mp.setattr(records, "undo_landing", lambda conn: {})
        mp.setattr(kb, "connect_closing", lambda *a, **kw: nullcontext())
        said = records._undo_board(path, apply=True)
    assert "; backup " in said
    other = subprocess.run([sys.executable, "-c", "import sqlite3,sys; sqlite3.connect(sys.argv[1], timeout=0)"
                            ".execute('BEGIN IMMEDIATE')", str(path)], capture_output=True, text=True)
    assert "database is locked" in other.stderr
    board.execute("ROLLBACK")


def test_undo_leaves_shadow_edges_alone(board, capsys):
    """A shadow row says what would have been released; the edge itself was rewritten by the release, or never."""
    p, c = pair(board)
    board.execute("INSERT INTO task_link_releases VALUES (?,?,1,'shadow:merged')", (p, c))
    switch(kb.kanban_home(), "off")
    assert undo(capsys, "records", "landing-undo", "--apply")[0] == 0
    assert kb.parent_links(board, c) == [(p, "after-merge")]
    assert not board.execute("SELECT 1 FROM task_link_releases").fetchone()


@pytest.mark.usefixtures("kanban_home")
@pytest.mark.parametrize("broken", ["default", "second"])
def test_undo_goes_on_past_a_broken_board(capsys, broken):
    switch(kb.kanban_home(), "on")
    kb.create_board("second")
    healthy = "second" if broken == "default" else "default"
    with kb.connect_closing(board=healthy) as conn:
        p, c = pair(conn)
        assert am.release_merged_edges(conn, query_fn=_oracle("MERGED")) == [(p, c)]
    bad = kb.kanban_db_path(broken)
    for side in ("-wal", "-shm"):
        bad.with_name(bad.name + side).unlink(missing_ok=True)
    bad.write_bytes(b"not a database" * 500)
    switch(kb.kanban_home(), "off")
    rc, said = undo(capsys, "records", "landing-undo", "--apply")
    assert rc == 1 and f"{bad}: nothing changed" in said
    with kb.connect_closing(board=healthy) as conn:
        assert kb.parent_links(conn, c) == [(p, "derived-from")]


def test_undo_runs_in_the_same_second_keep_their_own_backup(board, capsys, monkeypatch):
    """The second run finishes between the first one's choice of a name and its copy."""
    from hermes_cli import kanban_records as records
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    switch(kb.kanban_home(), "off")
    make, names = records.tempfile.mkstemp, []
    monkeypatch.setattr(records.time, "strftime", lambda *a: "20270101T000000Z")

    def make_and_overlap(**kw):
        made = make(**kw)
        names.append(made[1])
        if len(names) == 1:
            assert undo(capsys, "records", "landing-undo", "--apply")[0] == 0
        return made

    monkeypatch.setattr(records.tempfile, "mkstemp", make_and_overlap)
    assert undo(capsys, "records", "landing-undo", "--apply")[0] == 0
    assert len(set(names)) == 2
    with kb.connect_readonly(kb.Path(names[1])) as conn:   # the copy taken before anything changed
        assert records.landing_left(conn)["released edges"] == 1
