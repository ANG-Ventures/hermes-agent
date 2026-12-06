"""A scratch card whose persisted path is outside the pool board root (t_8a7ca846: an August Studio home path) is
re-derived under the root when placed, can be reset by the operator, and its mkdir page never sends the operator to
`fleet-host board-mounts` (t_345a724f)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_worker_hosts as kwh
from hermes_cli import kanban_worker_pool as kwp


@pytest.fixture(autouse=True)
def _clear_faults():
    kwp._board_faults.clear()
    kwp._host_faults.clear()
    yield
    kwp._board_faults.clear()
    kwp._host_faults.clear()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in tuple(__import__("os").environ):
        if key.startswith("HERMES_KANBAN_"):
            monkeypatch.delenv(key)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (home / "config.yaml").write_text(json.dumps(  # JSON is YAML
        {"kanban": {"workspaces_root": str(tmp_path / "pool-scratch"), "workspaces_root_require_mount": False}}))
    (tmp_path / "pool-scratch" / "default").mkdir(parents=True)
    kb.init_db()
    monkeypatch.setattr(kbd, "_system_memory_sample", lambda: {}, raising=False)
    monkeypatch.setattr("hermes_cli.profiles.profile_exists", lambda name: True, raising=False)
    (home / "profiles" / "alpha").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(kbd, "_default_spawn", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("real spawn")))
    return tmp_path


def _foreign_card(conn, tmp_path: Path) -> tuple[str, str]:
    tid = kb.create_task(conn, title="card", assignee="alpha")
    old = str(tmp_path / "Users" / "op" / ".hermes" / "kanban" / "boards" / "default" / "workspaces" / tid)
    conn.execute("UPDATE tasks SET workspace_path=? WHERE id=?", (old, tid))
    return tid, old


def _plan():
    host = kwp.PoolHost(name="ci-box", ssh_host="ci-box", ssh_user=kwp.SSH_USER, slots=2, capacity_pct=0.8,
                        absence="required", profiles=("alpha",), state="active", enabled=True, priority=0)
    p = kwp.plan([host], {}, probe=lambda h: kwp.HostSample(1.0, 16, boards=frozenset({"default"})))
    p.band, p.spill_reason = "paused", "load"
    return p


def test_placed_card_with_a_foreign_scratch_path_is_rederived_under_the_board_root(home):
    placed = []

    def spawn(task, workspace, *, board=None, placement=None):
        placed.append((placement.name, str(workspace)))
        return 4242

    with kb.connect_closing() as conn:
        tid, old = _foreign_card(conn, home)
        kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=8, spawn_limit=0, spawn_paused="test",
                          spillover=_plan(), reconcile_orphans=False, failure_limit=3)
        task = kb.get_task(conn, tid)
        resets = [r[0] for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='workspace_reset'", (tid,))]
    want = str(home / "pool-scratch" / "default" / tid)
    assert placed == [("ci-box", want)]
    assert task.workspace_path == want
    assert len(resets) == 1 and "foreign_host_path" in resets[0] and old in resets[0]
    assert not Path(old).exists()  # never made on the dispatcher host either


def test_workspace_reset_accepts_a_foreign_path_and_refuses_one_holding_files(home):
    with kb.connect_closing() as conn:
        tid, old = _foreign_card(conn, home)
        Path(old).mkdir(parents=True)  # the empty dir the dispatcher left on the Studio
        ok, err = kb.reset_stranded_workspace(conn, tid, actor="op")
        assert ok, err
        assert kb.get_task(conn, tid).workspace_path is None

        tid2, old2 = _foreign_card(conn, home)
        Path(old2).mkdir(parents=True)
        (Path(old2) / "notes.md").write_text("x")
        ok2, err2 = kb.reset_stranded_workspace(conn, tid2, actor="op")
        assert not ok2 and "holds files" in err2
        assert kb.get_task(conn, tid2).workspace_path == old2


def test_mkdir_page_names_board_mounts_only_for_a_path_under_the_board_root(home, monkeypatch):
    sent = []
    from hermes_cli import kanban_budget
    monkeypatch.setattr(kanban_budget, "_notify_script_path", lambda home=None: "/x/notify.py")
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv: sent.append(argv[-1]) or True)
    foreign = "/Users/op/.hermes/kanban/boards/account-health/workspaces/t_8a7ca846"
    assert kwh.note_board_fault("ace-ai", "account-health", "mkdir: Permission denied", foreign) is True
    under = str(home / "pool-scratch" / "house-voice" / "t_1")
    assert kwh.note_board_fault("ace-ai", "house-voice", "mkdir: Permission denied", under) is True
    assert "board-mounts ace-ai --apply" not in sent[0] and foreign in sent[0]
    assert "board-mounts ace-ai --apply" in sent[1]


def test_a_card_already_carried_to_its_host_keeps_its_path(home):
    """Prism eba8633b57dc: a card carried on an earlier tick holds its files at the persisted path on the carry host;
    the foreign-path reset must not re-point it."""
    placed = []

    def spawn(task, workspace, *, board=None, placement=None):
        placed.append((placement.name, str(workspace)))
        return 4242

    with kb.connect_closing() as conn:
        tid, old = _foreign_card(conn, home)
        kb._append_event(conn, tid, kwh.CARRIED_EVENT, {"host": "ci-box", "workspace": old, "path": old})
        kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=8, spawn_limit=0, spawn_paused="test",
                          spillover=_plan(), reconcile_orphans=False, failure_limit=3)
        task = kb.get_task(conn, tid)
        resets = conn.execute(
            "SELECT count(*) FROM task_events WHERE task_id=? AND kind='workspace_reset'", (tid,)).fetchone()[0]
    assert resets == 0
    assert task.workspace_path == old
    assert placed == [("ci-box", old)]


def test_workspace_reset_refuses_a_foreign_path_it_cannot_inspect(home):
    """Prism e45eefccbf07: lexists() is False on EACCES, so an unreadable parent must not read as 'absent'."""
    with kb.connect_closing() as conn:
        tid, old = _foreign_card(conn, home)
        Path(old).mkdir(parents=True)
        (Path(old) / "notes.md").write_text("x")
        private = Path(old).parent
        private.chmod(0)
        try:
            ok, err = kb.reset_stranded_workspace(conn, tid, actor="op")
        finally:
            private.chmod(0o755)
        assert not ok and "cannot be read" in err
        assert kb.get_task(conn, tid).workspace_path == old


def test_mkdir_page_for_a_nested_path_names_the_probed_dir_not_outside_root(home, monkeypatch):
    """Prism cb16458639c0: a path below a nested dir of the board root is not 'outside' it."""
    sent = []
    from hermes_cli import kanban_budget
    monkeypatch.setattr(kanban_budget, "_notify_script_path", lambda home=None: "/x/notify.py")
    monkeypatch.setattr(kanban_budget, "_run_notify", lambda argv: sent.append(argv[-1]) or True)
    nested = str(home / "pool-scratch" / "default" / "group" / "t_1")
    assert kwh.note_board_fault("ace-ai", "default", "mkdir: Permission denied", nested) is True
    assert "board-mounts ace-ai --apply" not in sent[0]
    assert "is not under the board root" not in sent[0]
    assert str(home / "pool-scratch" / "default" / "group") in sent[0]


def test_dispatch_keeps_a_foreign_path_that_may_hold_work_and_parks_once(home):
    """Operator rule (2026-12-05 20:06): a reset never drops a persisted path that may hold earlier work. Absent here,
    no owning dir here, and an earlier run handed back: the card keeps its path, is parked with ONE blocked event, and
    no host is asked to mkdir it. (A path holding files HERE never reaches this: the scan routes it local_files.)"""
    placed = []

    def spawn(task, workspace, *, board=None, placement=None):
        placed.append((placement.name, str(workspace)))
        return 4242

    with kb.connect_closing() as conn:
        tid, old = _foreign_card(conn, home)
        conn.execute("INSERT INTO task_runs(task_id, status, started_at, ended_at, outcome, summary) "
                     "VALUES (?, 'done', 1, 2, 'completed', 'did the work')", (tid,))
        for _ in range(2):
            kbd.dispatch_once(conn, spawn_fn=spawn, max_spawn=8, spawn_limit=0, spawn_paused="test",
                              spillover=_plan(), reconcile_orphans=False, failure_limit=3)
        task = kb.get_task(conn, tid)
        kinds = [r[0] for r in conn.execute("SELECT kind FROM task_events WHERE task_id=? ORDER BY id", (tid,))]
    assert placed == []
    assert task.workspace_path == old and task.status == "blocked"
    assert "workspace_reset" not in kinds and kinds.count("blocked") == 1


def test_absent_foreign_path_with_a_prior_handback_is_kept_unless_this_host_owns_it(home):
    """Absent with no owning dir here and an earlier run that handed back: the work may be on the host that ran it."""
    with kb.connect_closing() as conn:
        tid, old = _foreign_card(conn, home)
        conn.execute("INSERT INTO task_runs(task_id, status, started_at, ended_at, outcome, summary) "
                     "VALUES (?, 'done', 1, 2, 'completed', 'did the work')", (tid,))
        conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (tid,))
        ok, err = kb.reset_stranded_workspace(conn, tid, actor="op")
        assert not ok and "handed back" in err
        assert kb.get_task(conn, tid).workspace_path == old
        Path(old).parent.mkdir(parents=True)  # the owning dir is here, the card's dir is not: absent on its owner
        ok, err = kb.reset_stranded_workspace(conn, tid, actor="op")
        assert ok, err
