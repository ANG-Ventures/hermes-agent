"""A ready card is decided with the board's dispatch lock handed back and started under it, never on facts that moved
in between (t_64d384ee, ``hermes_cli.kanban_ready_turns``); a tick resolves each profile's model route once."""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import model_policy


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_memory_pressure_level", lambda *a, **k: "ok")
    kb.init_db()
    return home


def _lock_free() -> bool:
    with kbc._dispatch_tick_lock(kb.kanban_db_path(board="default")) as held:
        return held


@pytest.fixture
def in_the_gap(monkeypatch):
    """``arm(do)``: ``do(conn, task_id)`` runs once on a connection of its own, right after the respawn guard has read
    the first card and before the tick takes the lock for it. Returns what each decision saw of the lock."""
    free_at_decision: list[tuple[str, bool]] = []
    real = kbd.check_respawn_guard

    def arm(do):
        pending = [do]

        def guard(conn, task_id, **kw):
            answer = real(conn, task_id, **kw)
            free_at_decision.append((task_id, _lock_free()))
            if pending:
                with kbc.connect() as other:
                    pending.pop()(other, task_id)
            return answer

        monkeypatch.setattr(kbd, "check_respawn_guard", guard)
        return free_at_decision

    return arm


def _tick(conn, **kw):
    started = []
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace: started.append(task), **kw)
    return started


def _claim(conn, task_id):
    assert kb.claim_task(conn, task_id, claimer="another-host:1") is not None


def _set(column, value):
    def write(conn, task_id):
        with kb.write_txn(conn):
            conn.execute(f"UPDATE tasks SET {column} = ? WHERE id = ?", (value, task_id))
    return write


@pytest.mark.parametrize("change", [
    pytest.param(lambda c, t: kb.complete_task(c, t, summary="closed by hand"), id="closed"),
    pytest.param(lambda c, t: kb.block_task(c, t, reason="wait", kind="needs_input"), id="blocked"),
    pytest.param(_claim, id="claimed_by_another_tick"),
    pytest.param(_set("body", "host: ci-box\n"), id="pinned_to_another_host"),
])
def test_a_card_that_moved_while_it_was_decided_is_not_started(
        kanban_home, all_assignees_spawnable, in_the_gap, monkeypatch, change):
    """Not even tried: a host slot is booked before the claim, so the claim's own check comes too late."""
    tried = []
    real = kb.gated_claim
    monkeypatch.setattr(kb, "gated_claim", lambda conn, task_id, *a, **k: tried.append(task_id) or real(conn, task_id, *a, **k))
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        decided = in_the_gap(change)
        assert _tick(conn) == []
        assert decided == [(task_id, True)], "the card was not decided with the board lock handed back"
        assert tried == []


def test_a_rehomed_card_is_decided_again_under_the_lock_and_starts_as_it_is_now(
        kanban_home, all_assignees_spawnable, in_the_gap):
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        decided = in_the_gap(_set("session_id", "new-home"))
        started = _tick(conn)
        assert decided == [(task_id, True), (task_id, False)]
        assert [t.session_id for t in started] == ["new-home"]


def test_a_card_claimed_elsewhere_in_the_gap_counts_against_the_cap(
        kanban_home, all_assignees_spawnable, in_the_gap):
    """The admit's card takes alpha's only slot after A passed the cap: A is asked again and waits."""
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        in_the_gap(lambda c, _t: _claim(c, kb.create_task(c, title="B", assignee="alpha")))
        assert _tick(conn, max_in_progress_per_profile=1) == []
        assert kb.get_task(conn, task_id).status == "ready"


def test_the_kill_switch_decides_under_the_lock(kanban_home, all_assignees_spawnable, in_the_gap):
    (kanban_home / "config.yaml").write_text("kanban:\n  dispatch:\n    narrow_lock: false\n", encoding="utf-8")
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        decided = in_the_gap(lambda c, t: None)
        assert len(_tick(conn)) == 1
        assert decided == [(task_id, False)]


def test_a_tick_resolves_a_profiles_route_once_and_the_next_tick_again(
        kanban_home, all_assignees_spawnable, monkeypatch):
    (kanban_home / "profiles" / "alpha").mkdir(parents=True)
    (kanban_home / "profiles" / "alpha" / "config.yaml").write_text("model:\n  default: some-model\n", encoding="utf-8")
    reads = []
    real = model_policy._resolve_profile_default_model

    def resolve(home):
        reads.append(home)
        if len(reads) == 1:
            raise OSError("unreadable once")
        return real(home)

    with kbc.connect() as conn:
        for i in range(4):
            kb.create_task(conn, title=f"card {i}", assignee="alpha")
        monkeypatch.setattr(model_policy, "_resolve_profile_default_model", resolve)
        # The first card's read fails, so that card is refused and nothing is kept; the second one reads for the rest.
        assert len(_tick(conn)) == 3
        assert len(reads) == 2
        assert len(_tick(conn)) == 1
        assert len(reads) == 3
