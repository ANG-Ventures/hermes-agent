"""A ready card is decided with the board's dispatch lock handed back and started under it, never on facts that moved
in between (t_64d384ee, ``hermes_cli.kanban_ready_turns``); a tick resolves each profile's model route once."""
from __future__ import annotations

from pathlib import Path

import pytest

import utils.files
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_ready_turns
from hermes_cli import kanban_skill_resolve
from hermes_cli import kanban_tick_steps
from hermes_cli import model_policy
from hermes_cli import model_registry
from hermes_cli.config_backend import ConfigBackendUnavailable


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


@pytest.fixture
def claims_tried(monkeypatch):
    """The cards the tick tried to claim. A host slot is booked before that, so the claim's own check comes too late."""
    tried = []
    real = kb.gated_claim
    monkeypatch.setattr(kb, "gated_claim", lambda conn, task_id, *a, **k: tried.append(task_id) or real(conn, task_id, *a, **k))
    return tried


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
        kanban_home, all_assignees_spawnable, in_the_gap, claims_tried, change):
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        decided = in_the_gap(change)
        assert _tick(conn) == []
        assert decided == [(task_id, True)], "the card was not decided with the board lock handed back"
        assert claims_tried == []


def test_a_rehomed_card_is_decided_again_under_the_lock_and_starts_as_it_is_now(
        kanban_home, all_assignees_spawnable, in_the_gap):
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        decided = in_the_gap(_set("session_id", "new-home"))
        started = _tick(conn)
        assert decided == [(task_id, True), (task_id, False)]
        assert [t.session_id for t in started] == ["new-home"]


def test_a_card_reassigned_before_its_turn_is_not_tried_for_the_old_assignee(
        kanban_home, all_assignees_spawnable, claims_tried, monkeypatch):
    """The write lands after routing and before the turn's first read, so both of the turn's reads agree on it."""
    real, pending = kanban_ready_turns.card_facts, [_set("assignee", "beta")]

    def read(conn, task_id):
        if pending:
            with kbc.connect() as other:
                pending.pop()(other, task_id)
        return real(conn, task_id)

    monkeypatch.setattr(kanban_ready_turns, "card_facts", read)
    with kbc.connect() as conn:
        kb.create_task(conn, title="A", assignee="alpha")
        assert _tick(conn) == []
        assert claims_tried == []
        assert [t.assignee for t in _tick(conn)] == ["beta"]


@pytest.mark.parametrize("claimed", [False, True])
def test_a_refused_cards_files_are_cleaned_up_under_the_lock_and_only_while_it_is_unclaimed(
        kanban_home, all_assignees_spawnable, monkeypatch, tmp_path, claimed):
    dropped = []

    def refused(conn, task_id, *a, **k):
        if claimed and _lock_free():        # in the card's turn, not in the sweep before routing
            with kbc.connect() as other:
                _claim(other, task_id)
        return True

    monkeypatch.setattr(kb, "_workspace_admission_refused", refused)
    monkeypatch.setattr(kbd, "_drop_refused_carry", lambda conn, row, *a: dropped.append((row["id"], _lock_free())))
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        _set("workspace_path", str(tmp_path / "ws"))(conn, task_id)
        assert _tick(conn) == []
        assert dropped == ([] if claimed else [(task_id, False)])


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
    # The memo's stamp changes once more when a fresh file turns 2 s old; on a loaded host that fell inside the tick.
    monkeypatch.setattr(utils.files, "RACY_MTIME_WINDOW_NS", 0)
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


@pytest.mark.parametrize("edited", ["config.yaml", ".env"])
def test_a_profile_edited_to_a_flagship_during_the_tick_starts_no_card_after_the_edit(
        kanban_home, all_assignees_spawnable, in_the_gap, edited):
    """An unpinned worker reads its model at startup, so the gate must not answer from before the edit."""
    alpha = kanban_home / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    texts = {"config.yaml": "model:\n  default: {}\n", ".env": "ALPHA_MODEL={}\n"}
    (alpha / ".env").write_text(texts[".env"].format("claude-opus-5-5"), encoding="utf-8")
    (alpha / "config.yaml").write_text(
        texts["config.yaml"].format("claude-opus-5-5" if edited == "config.yaml" else "${ALPHA_MODEL}"), encoding="utf-8")
    with kbc.connect() as conn:
        first, second = (kb.create_task(conn, title=t, assignee="alpha") for t in "AB")
        in_the_gap(lambda c, t: (alpha / edited).write_text(texts[edited].format("claude-fable-5"), encoding="utf-8"))
        assert [t.id for t in _tick(conn)] == [first]
        assert kb.get_task(conn, second).status != "running"


@pytest.mark.parametrize("claimed", [False, True])
@pytest.mark.parametrize("gate", ["pin", "skills"])
def test_a_refusal_on_facts_that_moved_neither_blocks_the_card_nor_ends_its_new_run(
        kanban_home, all_assignees_spawnable, monkeypatch, gate, claimed):
    """The card is repaired (and perhaps started by an admit) after a blocking gate read it and before it writes."""
    (kanban_home / "profiles" / "alpha").mkdir(parents=True)
    column = {"pin": "model_override", "skills": "skills"}[gate]
    where, name, verdict = {
        "pin": (model_registry, "invalid_pin_reason", "unknown model"),
        "skills": (kanban_skill_resolve, "unresolved_skills", ["no-such-skill"]),
    }[gate]
    monkeypatch.setattr(kb, "_kanban_worker_skill_available", lambda home: False)
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="A", assignee="alpha")
        _set(column, {"pin": "no-such-model", "skills": '["no-such-skill"]'}[gate])(conn, task_id)

        def refuse(*a, **k):
            with kbc.connect() as other:
                _set(column, None)(other, task_id)
                if claimed:
                    _claim(other, task_id)
            return verdict

        monkeypatch.setattr(where, name, refuse)
        # The skills are a column the card is routed on (next tick); a repaired pin starts in its second turn.
        starts = gate == "pin" and not claimed
        assert [t.id for t in _tick(conn)] == ([task_id] if starts else [])
        task = kb.get_task(conn, task_id)
        assert task.status == ("running" if claimed or starts else "ready")
        assert (task.current_run_id is not None) == (claimed or starts)


def test_the_managed_scope_is_read_as_local_files_whatever_backend_holds_the_profiles(
        kanban_home, tmp_path, monkeypatch):
    """A remote config backend serves profile homes only, and refuses a managed directory as one."""
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text("model: {}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))

    def profile_only(path):
        if Path(path).parent == managed:
            raise ConfigBackendUnavailable("not a profile home")
        return (1,)

    monkeypatch.setattr(kanban_tick_steps, "config_cache_version_or_none", profile_only)
    answers = iter(["old", "new"])
    with kanban_tick_steps.scope():
        def ask():
            return kanban_tick_steps.route_memo("model", kanban_home, lambda: next(answers))
        assert [ask(), ask()] == ["old", "old"]
        (managed / "config.yaml").write_text("model: {default: other}\n", encoding="utf-8")
        assert ask() == "new"
