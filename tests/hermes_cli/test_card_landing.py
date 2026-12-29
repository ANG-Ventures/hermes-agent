"""Landing records and parity with a legacy release on a copy of the board."""
from types import SimpleNamespace

import pytest

from gateway import kanban_owner_wake as wake
from hermes_cli import kanban_after_merge as am, kanban_db as kb, kanban_db_capture as cap
from hermes_cli import kanban_continuation as continuation, kanban_db_dispatch as dispatch
from hermes_cli import kanban_db_graph as graph, kanban_linear_out as out, kanban_linear_relations as relations
from hermes_cli import kanban_session_closeout as closeout, kanban_status_move as move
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
    print({k: (before[k], released[k], legacy[k]) for k in before})
    assert released == legacy


def test_release(board):
    p, c = pair(board)
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(p, c)]
    assert kb.parent_links(board, c) == [(p, "after-merge")]
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == []
    kb.recompute_ready(board)
    assert kb.claim_task(board, c)
