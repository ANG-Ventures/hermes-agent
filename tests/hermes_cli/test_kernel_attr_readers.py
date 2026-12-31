"""Kernel consumers of scope, factory declarations and durable link releases."""
import sqlite3

import pytest

from hermes_cli import kanban_after_merge as am, kanban_attr_backfill as backfill, kanban_branch_base as base
from hermes_cli import kanban_db as kb, kanban_db_attrs as attrs, kanban_records as records
from tests.hermes_cli import test_kanban_after_merge as after_merge
from tests.hermes_cli.test_card_landing import undo as verb
from tests.hermes_cli.test_kanban_after_merge import _oracle, _parent_with_pr

kanban_home = after_merge.kanban_home


@pytest.fixture
def board(kanban_home):
    (kanban_home / "config.yaml").write_text("records: {attrs: 'on', landing: 'on'}\n")
    with kb.connect() as conn:
        yield conn


def test_handback_uses_only_active_rows(board, monkeypatch):
    tid = kb.create_task(board, title="scope", body="Compare src/old.py", assignee="builder")
    seen = []
    monkeypatch.setattr(base, "enforce_handoff", lambda _, **kw: seen.append(kw["scope"]))
    task = kb.get_task(board, tid)
    kb._enforce_branch_base(board, task, {})
    attrs.set_attr(board, tid, "scope_path", "lib/new.py", source="flag")
    kb._enforce_branch_base(board, task, {})
    attrs.remove_attr(board, tid, "scope_path")
    attrs.set_attr(board, tid, "scope_path", "any", source="operator")
    kb._enforce_branch_base(board, task, {})
    assert seen == [[], ["lib/new.py"], []]
    board.execute("DROP TABLE task_attrs")
    with pytest.raises(records.RecordsUnreadable):
        kb._enforce_branch_base(board, task, {})
    assert len(seen) == 3


def test_shadow_reports_scope_without_changing_it(kanban_home, monkeypatch, caplog):
    (kanban_home / "config.yaml").write_text("records: {attrs: shadow}\n")
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="scope", body="Compare src/old.py", assignee="builder")
        seen = []
        monkeypatch.setattr(base, "enforce_handoff", lambda _, **kw: seen.append(kw["scope"]))
        kb._enforce_branch_base(conn, kb.get_task(conn, tid), {})
        assert seen == [["src/old.py"]]
        assert "scope_path differs" in caplog.text


def test_factory_reads_attributes_before_insert(board, monkeypatch):
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")
    monkeypatch.setattr(kb, "_factory_first_cfg", lambda: (True, {"org/project"}))
    parse = attrs.attrs_from_body
    monkeypatch.setattr(attrs, "attrs_from_body", lambda body: parse("Repo: org/project"))
    with pytest.raises(kb.FactoryFirstError):
        kb.check_factory_first("implement", "")
    for line in ("kind: fix-round", "factory-fallback: " + "x" * kb.FACTORY_FALLBACK_MIN_CHARS):
        monkeypatch.setattr(attrs, "attrs_from_body", lambda body: parse("Repo: org/project\n" + line))
        kb.check_factory_first("implement", "Repo: org/project\n" + line)


@pytest.mark.parametrize("declaration", ["kind: host,", "kind: host, unknown", "kind: host\nkind: code"])
def test_factory_preserves_whole_kind_lines(board, monkeypatch, declaration):
    monkeypatch.setattr(kb, "factory_intake", lambda: "open")
    monkeypatch.setattr(kb, "_factory_first_cfg", lambda: (True, {"org/project"}))
    body = "Repo: org/project\n" + declaration
    if declaration == "kind: host\nkind: code":
        kb.check_factory_first("implement", body)
    else:
        with pytest.raises(kb.FactoryFirstError):
            kb.check_factory_first("implement", body)


def test_release_survives_pruning(board):
    parent = _parent_with_pr(board)
    child = kb.create_task(board, title="check", assignee="builder", initial_status="blocked",
                           parents=[parent], parents_kind="after-merge")
    assert am.release_merged_edges(board, query_fn=_oracle("MERGED")) == [(parent, child)]
    board.execute("DELETE FROM task_events WHERE task_id=? AND kind='after_merge_released'", (child,))
    assert kb.recompute_ready(board) == 1
    assert kb.get_task(board, child).status == "ready"


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("replacement", [None, "removed", "derived-from"])
def test_legacy_release_at_cutover(board, kanban_home, mode, replacement):
    cfg = kanban_home / "config.yaml"
    cfg.write_text(f"records: {{landing: '{mode}'}}\n")
    assert kb.record_switch.mode("landing", fresh=True) == mode
    parent = kb.create_task(board, title="prless", assignee="builder")
    child = kb.create_task(board, title="held", assignee="human", initial_status="blocked",
                           parents=[parent], parents_kind="after-merge")
    assert kb.claim_task(board, parent)
    assert kb.complete_task(board, parent, summary="done")
    kb.recompute_ready(board)
    assert kb.parent_links(board, child) == [(parent, "derived-from")]
    if replacement:
        assert kb.unlink_tasks(board, parent, child)
        if replacement == "derived-from":
            kb.link_tasks(board, parent, child, kind=replacement)
    cfg.write_text("records: {landing: 'on'}\n")
    assert kb.record_switch.mode("landing", fresh=True) == "on"
    assert kb.assign_task(board, child, "builder")
    kb.recompute_ready(board)
    assert kb.get_task(board, child).status == ("blocked" if replacement else "ready")
    if not replacement:
        assert kb.parent_links(board, child) == [(parent, "after-merge")]
        board.execute("DELETE FROM task_events WHERE task_id=? AND kind='after_merge_released'", (child,))
        assert kb._creation_dependency_released(board, child)


def test_event_alone_cannot_release_creation_hold(board):
    child = kb.create_task(board, title="hold", assignee="builder", initial_status="blocked")
    kb._append_event(board, child, "after_merge_released", {})
    assert kb.recompute_ready(board) == 0
    assert kb.get_task(board, child).status == "blocked"


def _released(board, **child):
    """A done parent whose edge was released, and its child."""
    parent = kb.create_task(board, title="prless", assignee="builder")
    child = kb.create_task(board, title="gated", assignee="builder", parents=[parent],
                           parents_kind="after-merge", **child)
    assert kb.claim_task(board, parent) and kb.complete_task(board, parent, summary="done")
    return child


@pytest.mark.parametrize("held", ["todo", "ready", "blocked"])
def test_unreadable_releases_hold_only_the_cards_that_need_them(board, all_assignees_spawnable, caplog, held):
    child = _released(board, **({"initial_status": "blocked"} if held == "blocked" else {}))
    board.execute("UPDATE tasks SET status=? WHERE id=?", (held, child))
    parent = kb.create_task(board, title="plain parent", assignee="human")
    kb.claim_task(board, parent)
    due = kb.create_task(board, title="plain child", assignee="builder", parents=[parent])
    board.execute("UPDATE tasks SET status='done' WHERE id=?", (parent,))
    assert board.execute("SELECT count(*) FROM task_link_releases").fetchone()[0] == 1
    # Dropping the table is no use here: the tick's own schema check puts an empty one back.
    board.set_authorizer(lambda action, table, *_: sqlite3.SQLITE_DENY if table == "task_link_releases"
                         and action == sqlite3.SQLITE_READ else sqlite3.SQLITE_OK)
    spawned = []
    for _ in range(2):
        caplog.clear()
        kb._kbd.dispatch_once(board, spawn_fn=lambda task, *a, **kw: spawned.append(task.id))
        assert [r.message for r in caplog.records if "task_link_releases" in r.message
                and r.name == "hermes_cli.kanban_release_readers"] == [
            "kanban tick: the after-merge releases cannot be read; the cards behind such an edge stay held "
            "(DatabaseError: access to task_link_releases.released_why is prohibited)"]
        assert not [r for r in caplog.records if "after-merge release failed" in r.message]
    assert spawned == [due]
    assert kb.get_task(board, child).status == ("blocked" if held == "blocked" else "todo")
    # Outside a tick a reader still says that it cannot answer, and the card goes on once the releases read again.
    with pytest.raises(sqlite3.DatabaseError):
        kb.gating_parents(board, child)
    board.set_authorizer(None)
    kb._kbd.dispatch_once(board, spawn_fn=lambda task, *a, **kw: spawned.append(task.id))
    assert spawned == [due, child]


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("actor, status", [("linear:user-1", "ready"), ("apollo", "blocked")])
def test_only_a_board_relink_voids_a_legacy_release(board, kanban_home, mode, actor, status):
    """Linear lays a ``blocks`` over the released edge and gives the old link back; a person on the board decides anew."""
    cfg = kanban_home / "config.yaml"
    cfg.write_text(f"records: {{landing: '{mode}'}}\n")
    assert kb.record_switch.mode("landing", fresh=True) == mode
    parent = kb.create_task(board, title="prless", assignee="builder")
    child = kb.create_task(board, title="held", assignee="human", initial_status="blocked",
                           parents=[parent], parents_kind="after-merge")
    assert kb.claim_task(board, parent) and kb.complete_task(board, parent, summary="done")
    kb.recompute_ready(board)
    with kb.event_actor(actor):
        kb.link_tasks(board, parent, child, kind="blocks")
        kb.link_tasks(board, parent, child, kind="derived-from")
    cfg.write_text("records: {landing: 'on'}\n")
    assert kb.record_switch.mode("landing", fresh=True) == "on"
    assert kb.assign_task(board, child, "builder")
    kb.recompute_ready(board)
    assert kb.get_task(board, child).status == status


def _unparsable(monkeypatch):
    def broken(body):
        raise RuntimeError("cannot parse")
    monkeypatch.setattr(kb, "card_declared_scope", broken)


@pytest.mark.parametrize("mode", ["off", "shadow"])
def test_a_scope_parser_that_raises_does_not_end_the_handback(kanban_home, monkeypatch, caplog, mode):
    (kanban_home / "config.yaml").write_text(f"records: {{attrs: '{mode}'}}\n")
    with kb.connect() as conn:
        task = kb.get_task(conn, kb.create_task(conn, title="scope", body="Compare src/old.py", assignee="builder"))
        _unparsable(monkeypatch)
        kb._enforce_branch_base(conn, task, {})
    assert "branch-base guard skipped" in caplog.text


def test_scope_check_refuses_until_declared_scopes_have_rows(kanban_home, capsys):
    cfg = kanban_home / "config.yaml"
    kb.create_board("second")
    bodies = {"block": "## Declared file scope\n- src/a.py\n", "any": "scope: any\n", "prose": "Compare src/old.py",
              "none": "no paths", "closed": "## Declared file scope\n- src/b.py\n"}
    with kb.connect_closing(board="second") as conn:
        ids = {name: kb.create_task(conn, title=name, body=body, assignee="builder") for name, body in bodies.items()}
        conn.execute("UPDATE tasks SET status='done' WHERE id=?", (ids["closed"],))
    path = kb.kanban_db_path(board="second")
    rc, said = verb(capsys, "records", "scope-check", "--list-prose")
    assert rc == 1
    assert f"{path}: {ids['block']}: declared scope, no row" in said and f"{ids['any']}: declared scope, no row" in said
    assert f"{path}: {ids['prose']}: prose only" in said
    assert ids["none"] not in said and ids["closed"] not in said
    assert said.endswith("boards=2 open=4 declared_without_row=2 prose_only=1\n"
                         "REFUSED: records.attrs may not go to 'on' yet\n")
    cfg.write_text("records: {attrs: shadow}\n")
    (kanban_home / "fleet").mkdir()
    (kanban_home / "fleet" / "fleet-roles.json").write_text('{"hosts": {"ci-a": {"roles": {"kanban-worker": {}}}}}')
    assert backfill.main(["--db", str(path), "--apply"]) == 0
    capsys.readouterr()
    assert verb(capsys, "records", "scope-check") == (
        0, "boards=2 open=4 declared_without_row=0 prose_only=1\nscope rows are complete\n")


def test_scope_check_refuses_a_board_without_the_table(board, capsys):
    kb.create_task(board, title="scope", body="## Declared file scope\n- src/a.py\n", assignee="builder")
    board.execute("DROP TABLE task_attrs")
    rc, said = verb(capsys, "records", "scope-check")
    assert rc == 1 and "no table task_attrs" in said and "REFUSED" in said


def test_marker_has_no_effect(board, monkeypatch):
    monkeypatch.setattr(kb, "configured_review_policy", lambda: "milestone_only")
    tid = kb.create_task(board, title="[milestone] QA: wave", body="qa:required", assignee="builder")
    task = kb.claim_task(board, tid)
    assert not kb.is_milestone_card(board, tid)
    assert "sdlc-review" not in (task.skills or [])
    assert kb.request_review(board, tid, summary="verified", metadata={"tests_run": 1},
                             expected_run_id=task.current_run_id)
    assert kb.get_task(board, tid).status == "done"
