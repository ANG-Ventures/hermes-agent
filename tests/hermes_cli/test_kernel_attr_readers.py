"""Kernel consumers of scope, factory declarations and durable link releases."""
import pytest

from hermes_cli import kanban_after_merge as am, kanban_branch_base as base
from hermes_cli import kanban_db as kb, kanban_db_attrs as attrs, kanban_records as records
from tests.hermes_cli import test_kanban_after_merge as after_merge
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


def test_unreadable_release_table_does_not_promote(board):
    import sqlite3

    child = kb.create_task(board, title="hold", assignee="builder", initial_status="blocked")
    kb._append_event(board, child, "after_merge_released", {})
    board.execute("DROP TABLE task_link_releases")
    with pytest.raises(sqlite3.OperationalError, match="task_link_releases"):
        kb.recompute_ready(board)
    assert kb.get_task(board, child).status == "blocked"


def test_marker_has_no_effect(board, monkeypatch):
    monkeypatch.setattr(kb, "configured_review_policy", lambda: "milestone_only")
    tid = kb.create_task(board, title="[milestone] QA: wave", body="qa:required", assignee="builder")
    task = kb.claim_task(board, tid)
    assert not kb.is_milestone_card(board, tid)
    assert "sdlc-review" not in (task.skills or [])
    assert kb.request_review(board, tid, summary="verified", metadata={"tests_run": 1},
                             expected_run_id=task.current_run_id)
    assert kb.get_task(board, tid).status == "done"
