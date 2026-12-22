"""Fork canary K17: a worker is never started in a workspace whose volume went away after the card was claimed.

``_dispatch_once_locked`` re-checks the admitted mount after it has made the workspace and before it spawns, on the
ready lane and on the review lane. A refusal puts the card back where it was and counts no failure.

RED: drop the ``if protected is not None: validate_mount(...)`` block of either lane: the worker is spawned on the
bare mount point.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_workspace as kbw


@pytest.fixture
def volume(tmp_path, monkeypatch):
    """``workspaces_root`` on a volume that unmounts right after a workspace is made on it."""
    home = tmp_path / ".hermes"
    home.mkdir()
    for key in [k for k in os.environ if k.startswith(("HERMES_KANBAN", "HERMES_SESSION"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    root = tmp_path / "volume" / "workspaces"
    root.mkdir(parents=True)
    (home / "config.yaml").write_text(
        f"kanban:\n  workspaces_root: {root}\n  workspaces_root_require_mount: true\n", encoding="utf-8")
    state = {"mounted": True, "unmount_after_resolve": False}
    monkeypatch.setattr(os.path, "ismount", lambda p: state["mounted"] and Path(p) == root.parent)
    real_resolve = kbw.resolve_workspace

    def resolve(task, **kw):
        workspace = real_resolve(task, **kw)
        if state["unmount_after_resolve"]:
            state["mounted"] = False
        return workspace

    monkeypatch.setattr(kbw, "resolve_workspace", resolve)
    kb.init_db()
    return state


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_no_worker_starts_on_a_volume_lost_after_the_claim(volume, lane):
    spawned = []

    def spawn(task, workspace, **_kw):
        spawned.append((task.id, str(workspace)))
        return None

    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="mount race", assignee="default")
        if lane == "review":
            claimed = kb.claim_task(conn, card)
            assert kb.request_review(conn, card, reviewer="default", expected_run_id=claimed.current_run_id)
        volume["unmount_after_resolve"] = True
        result = kbd.dispatch_once(conn, spawn_fn=spawn, board="default")

        assert volume["mounted"] is False, "the dispatcher never reached the workspace step"
        assert spawned == [], "a worker was started on an unmounted volume"
        task = kb.get_task(conn, card)
        assert (task.status, task.consecutive_failures, task.current_run_id) == (lane, 0, None)
        assert [r.outcome for r in kb.list_runs(conn, card)][-1] == "workspace_refused"
        assert "workspaces_root_unmounted" in dict(result.workspace_refused)[card]
