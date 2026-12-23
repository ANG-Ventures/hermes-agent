"""Fork canary K17: a worker is never started in a workspace whose volume went away after the card was claimed.

``_dispatch_once_locked`` re-checks the admitted mount after it has made the workspace and before it spawns, on the
ready lane and on the review lane. A refusal puts the card back where it was and counts no failure. Three checks, each
with its own test: the volume is still mounted, the path does not lead off it, the directory is still there.

RED: in either lane drop ``validate_mount(...)`` or ``validate_target(...)``: the worker is spawned. Drop
``validate_persisted(...)``: the ready lane charges the card a failed launch, the review lane's tick dies with
FileNotFoundError.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_workspace as kbw
from tests.fork_canaries._kanban_dispatcher_rig import empty_home


@pytest.fixture
def volume(tmp_path, monkeypatch):
    """``workspaces_root`` on a volume; ``after_resolve(workspace)`` runs right after a workspace is made on it."""
    home = empty_home(tmp_path, monkeypatch, "HERMES_SESSION")
    root = tmp_path / "volume" / "workspaces"
    root.mkdir(parents=True)
    (home / "config.yaml").write_text(
        f"kanban:\n  workspaces_root: {root}\n  workspaces_root_require_mount: true\n", encoding="utf-8")
    state = {"mounted": True, "after_resolve": None}
    monkeypatch.setattr(os.path, "ismount", lambda p: state["mounted"] and Path(p) == root.parent)
    real_resolve = kbw.resolve_workspace

    def resolve(task, **kw):
        workspace = real_resolve(task, **kw)
        if state["after_resolve"] is not None:
            state["after_resolve"](Path(workspace))
        return workspace

    monkeypatch.setattr(kbw, "resolve_workspace", resolve)
    kb.init_db()
    return state


def _tick_after_losing_the_workspace(volume, lane, lose, reason):
    """One dispatcher tick in which ``lose(workspace)`` runs after the claim: no worker, and the card goes back."""
    spawned, reached = [], []

    def spawn(task, workspace, **_kw):
        spawned.append((task.id, str(workspace)))
        return None

    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="mount race", assignee="default")
        if lane == "review":
            claimed = kb.claim_task(conn, card)
            assert kb.request_review(conn, card, reviewer="default", expected_run_id=claimed.current_run_id)
        volume["after_resolve"] = lambda workspace: (reached.append(workspace), lose(workspace))
        result = kbd.dispatch_once(conn, spawn_fn=spawn, board="default")

        assert len(reached) == 1, "the dispatcher never reached the workspace step"
        assert spawned == [], "a worker was started in a workspace that was lost after the claim"
        task = kb.get_task(conn, card)
        assert (task.status, task.consecutive_failures, task.current_run_id) == (lane, 0, None)
        assert [r.outcome for r in kb.list_runs(conn, card)][-1] == "workspace_refused"
        assert reason in dict(result.workspace_refused)[card]


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_no_worker_starts_on_a_volume_lost_after_the_claim(volume, lane):
    def unmount(_workspace):
        volume["mounted"] = False

    _tick_after_losing_the_workspace(volume, lane, unmount, "workspaces_root_unmounted")


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_no_worker_starts_in_a_workspace_that_leads_off_the_volume(volume, tmp_path, lane):
    def swap_for_a_symlink(workspace):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        workspace.rmdir()
        workspace.symlink_to(elsewhere, target_is_directory=True)

    _tick_after_losing_the_workspace(volume, lane, swap_for_a_symlink, "unsafe component")


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_no_worker_starts_in_a_workspace_that_is_gone(volume, lane):
    _tick_after_losing_the_workspace(volume, lane, lambda workspace: workspace.rmdir(),
                                     "stranded_by_mount_loss")
