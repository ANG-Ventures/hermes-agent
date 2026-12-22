"""Board resolution under an env pin: the cases of upstream's t_3f1c63a5 file that hold on the fork.

Fork rule (operator ruling 2026-12-22, fork-permanent): ``HERMES_KANBAN_DB`` outranks an explicit board for
every caller, and a contradiction with the live pin is refused out loud. Upstream lets an explicit board win
for unfenced callers; its six cases for that rule are not carried here.
"""
import os
import tempfile
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_constants import get_default_hermes_root

pytestmark = pytest.mark.usefixtures("kanban_pins")  # pins a kanban path on purpose (t_65791cd2)


@pytest.fixture(autouse=True)
def _clean_env_board(monkeypatch):
    """Remove env vars that would pin the board during these tests."""
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    monkeypatch.delenv("HERMES_DELEGATED_CHILD_CONTEXT", raising=False)


def test_none_board_falls_back_to_kanban_db_env(monkeypatch, tmp_path):
    """When no board is passed, HERMES_KANBAN_DB should still win (back-compat
    for dispatcher-spawned workers with no board= override)."""
    pinned = tmp_path / "pinned.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    path = kb.kanban_db_path(board=None)
    assert path == pinned, f"None board with env pin should use env, got {path}"


def test_explicit_board_does_not_mutate_env(monkeypatch, tmp_path):
    """Calling kanban_db_path(board=...) must not alter env state — a
    subsequent call without board= must still honor the original env pin."""
    pinned = tmp_path / "pinned.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    _ = kb.kanban_db_path(board="sycode-trading")
    path2 = kb.kanban_db_path()
    assert path2 == pinned, (
        f"env pin should survive after explicit-board call, got {path2}"
    )


def test_explicit_board_works_without_any_env(monkeypatch):
    """Explicit board= should resolve correctly even without env vars."""
    path = kb.kanban_db_path(board="sycode-trading")
    assert "sycode-trading" in str(path), (
        f"explicit board should work without env, got {path}"
    )


# ---------------------------------------------------------------------------
# Fenced callers keep the pinned path (side-effect screen on PR#131913).
#
# The env pins are the dispatcher's worker isolation (5ec6baa: "workers
# physically cannot see other boards"), and kanban_path_is_fenced checks the
# PINNED path / fenced root. A dispatched worker (HERMES_KANBAN_TASK) or a
# delegated child / descendant (HERMES_DELEGATED_CHILD_CONTEXT) passing
# board=<other> resolves through the pin; machine flows that enumerate boards
# (gateway notifier / watcher / dispatcher ticks) do too.
# ---------------------------------------------------------------------------

def test_dispatched_worker_board_arg_stays_pinned(monkeypatch, tmp_path):
    """A dispatched worker (HERMES_KANBAN_TASK, the dispatcher's own injection)
    cannot resolve its way to another board: each env pin wins over board= for
    its own resolver."""
    pinned = tmp_path / "worker-pinned.db"
    pinned_workspaces = tmp_path / "worker-pinned-workspaces"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(pinned_workspaces))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_3f1c63a5")
    assert kb.kanban_db_path(board="other-board") == pinned
    assert kb.workspaces_root(board="other-board") == pinned_workspaces


def test_delegated_child_board_arg_stays_pinned(monkeypatch, tmp_path):
    """A delegated child / spawned descendant (HERMES_DELEGATED_CHILD_CONTEXT
    marker) passing an explicit board= resolves through the pin, so
    kanban_path_is_fenced still catches the resolved path."""
    from agent.delegation_context import DELEGATED_CHILD_ENV_MARKER, kanban_path_is_fenced

    pinned = tmp_path / "worker-pinned.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    monkeypatch.setenv(DELEGATED_CHILD_ENV_MARKER, str(tmp_path))  # fenced root
    path = kb.kanban_db_path(board="other-board")
    assert path == pinned
    assert kanban_path_is_fenced(path), (
        "the explicit board escaped the dispatcher's pin-based fence"
    )


def test_pin_first_board_resolution_maps_every_slug_to_the_pin(monkeypatch, tmp_path):
    """Machine flows (gateway notifier/watcher/dispatcher ticks) enumerate board
    slugs; inside pin_first_board_resolution() every slug must map to the
    pinned DB, and with no pin set the context must change nothing."""
    pinned = tmp_path / "pinned.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    with kb.pin_first_board_resolution():
        assert kb.kanban_db_path(board="default") == pinned
        assert kb.kanban_db_path(board="sycode-trading") == pinned
        assert kb.kanban_db_path(board=None) == pinned


def test_pin_first_board_resolution_without_pin_keeps_explicit_board(monkeypatch, tmp_path):
    """pin_first_board_resolution() is a no-op when no pin is set: multi-board
    notifier/dispatcher ticks on an unpinned box must keep resolving each slug
    to its own physical DB."""
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    with kb.pin_first_board_resolution():
        assert "sycode-trading" in str(kb.kanban_db_path(board="sycode-trading"))


def test_notifier_seam_connect_lands_on_pinned_db(monkeypatch, tmp_path):
    """Integration seam (the screen's repro shape): with HERMES_KANBAN_DB
    pinned, the notifier's per-slug connect(board=slug) inside the machine-flow
    context must open the pinned DB — the writes the worker made via
    connect() (no board) live there."""
    from hermes_cli import kanban_db_connect as kbc

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    pinned = tmp_path / "board.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    kb.init_db()
    with kbc.connect() as conn:  # what the dispatcher/notifier box writes
        kb.create_task(conn, title="pinned task", assignee="worker")
    # The notifier polls every enumerated slug; before the fix this opened
    # each slug's own (empty) DB and found nothing.
    with kb.pin_first_board_resolution():
        for slug in ("default", "some-other-board"):
            with kbc.connect(board=slug) as conn:
                rows = conn.execute("SELECT title FROM tasks").fetchall()
            assert any(r[0] == "pinned task" for r in rows), (
                f"per-slug connect lost the pinned DB for board={slug!r}"
            )
