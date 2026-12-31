"""Live operator-note injection into a running kanban worker.

``tools.kanban_tools.inject_new_comments_from_env`` polls the worker's task
for comments added *after* the run started and folds them into the live turn
via the agent's OUT-OF-BAND steer channel — so a user can talk to a running
task without the block→comment→unblock dance or a restart.

Verifies: no-op off a worker, watermark seeding (history isn't re-injected),
new comments steer, and own-authored comments are skipped.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_WORKTREE = Path(__file__).resolve().parents[2]
if str(_WORKTREE) not in sys.path:
    sys.path.insert(0, str(_WORKTREE))

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
import tools.kanban_tools as kt


class FakeAgent:
    def __init__(self):
        self.steers: list[str] = []

    def steer(self, text: str) -> bool:
        self.steers.append(text)
        return True


@pytest.fixture
def worker_home(tmp_path, monkeypatch, kanban_worker):
    home = tmp_path / "hermes_home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    try:
        import hermes_constants
        hermes_constants._cached_default_hermes_root = None  # type: ignore[attr-defined]
    except Exception:
        pass
    kb._INITIALIZED_PATHS.clear()
    # Reset module-level poll state so tests don't leak into each other.
    kt._comment_watermark.clear()
    kt._comment_poll_last_attempt = float("-inf")
    return home


def _unthrottle():
    """Bypass the inter-poll rate limit for deterministic tests."""
    kt._comment_poll_last_attempt = float("-inf")


def test_noop_without_worker_env(worker_home, monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    agent = FakeAgent()
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent.steers == []


def test_seed_then_inject_new_comment(worker_home, monkeypatch):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="live task")
        kb.add_comment(conn, tid, author="desktop", body="pre-existing note")
    finally:
        conn.close()

    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_PROFILE", "worker-bot")
    agent = FakeAgent()

    # First poll seeds the watermark past the existing thread — no injection.
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent.steers == []

    conn = kbc.connect()
    try:
        kb.add_comment(conn, tid, author="desktop", body="actually use the v2 API")
    finally:
        conn.close()

    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is True
    assert len(agent.steers) == 1
    assert "v2 API" in agent.steers[0]

    # Watermark advanced — a re-poll with no new comments injects nothing.
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False
    assert len(agent.steers) == 1


def test_skips_own_authored_comments(worker_home, monkeypatch):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="echo guard")
    finally:
        conn.close()

    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_PROFILE", "worker-bot")
    agent = FakeAgent()

    _unthrottle()
    kt.inject_new_comments_from_env(agent)  # seed

    conn = kbc.connect()
    try:
        kb.add_comment(conn, tid, author="worker-bot", body="i did a thing")
    finally:
        conn.close()

    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent.steers == []


def test_delegated_child_in_worker_process_neither_receives_nor_consumes_notes(worker_home, monkeypatch):
    """A delegate_task child inherits the worker's ``HERMES_KANBAN_TASK``; operator notes
    address the worker, so the child must not be steered by them and must not advance the
    shared watermark (which would make the worker miss them) (#112817)."""
    from agent.delegation_context import delegated_child_context

    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="live task")
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_PROFILE", "worker-bot")

    worker = FakeAgent()
    _unthrottle()
    assert kt.inject_new_comments_from_env(worker) is False  # seed

    conn = kbc.connect()
    try:
        kb.add_comment(conn, tid, author="desktop", body="operator note for the worker")
    finally:
        conn.close()

    child = FakeAgent()
    with delegated_child_context():
        _unthrottle()
        assert kt.inject_new_comments_from_env(child) is False
    assert child.steers == []

    _unthrottle()
    assert kt.inject_new_comments_from_env(worker) is True
    assert "operator note" in worker.steers[0]


def test_skips_own_authored_comments_without_env_profile(worker_home, monkeypatch):
    """Own comments are skipped even when ``HERMES_PROFILE`` is absent: the
    injection filter resolves the worker's identity the same way the persisted
    write side does (env → ``HERMES_HOME``-derived active profile), so a worker's
    own notes can never steer its live turn as fake operator messages."""
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="identity echo guard")
    finally:
        conn.close()

    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_PROFILE_NAME", raising=False)
    agent = FakeAgent()

    _unthrottle()
    kt.inject_new_comments_from_env(agent)  # seed

    identity = kt._persisted_identity()
    assert identity != "worker"  # resolved from HERMES_HOME, not the generic label

    conn = kbc.connect()
    try:
        kb.add_comment(conn, tid, author=identity, body="note to self")
    finally:
        conn.close()

    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent.steers == []


def _live_worker(monkeypatch, title):
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title=title)
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_PROFILE", "worker-bot")
    agent = FakeAgent()
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False  # seed
    return tid, agent


def _comment(tid, author, body):
    conn = kbc.connect()
    try:
        kb.add_comment(conn, tid, author=author, body=body)
    finally:
        conn.close()


_SURFACED = ("[boomerang-wake] surfaced: No board action needed: worker run 78625 is live. New for the owner: "
             "a branch made in the same command is refused by the new pr-base-drift row "
             "(delegation del-20261118-094724-1def)")


@pytest.mark.parametrize("author", ["boomerang-wake", "kanban", "detached-run", "obligations",
                                    "review-failsafe", "ci-dead-run"])
def test_owner_addressed_machine_comment_is_not_an_operator_note(worker_home, monkeypatch, author):
    """t_718e6208: a boomerang child's read for the card OWNER reached the running worker as
    "New notes on your kanban task from the operator" and the worker acted on it (t_949dac2e)."""
    tid, agent = _live_worker(monkeypatch, "machine note")
    _comment(tid, author, _SURFACED)
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False
    assert agent.steers == []
    # The watermark still moved past it: a later operator note is delivered alone.
    _comment(tid, "apollo", "keep the gate unchanged")
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is True
    assert len(agent.steers) == 1
    assert "keep the gate unchanged" in agent.steers[0] and "pr-base-drift" not in agent.steers[0]


@pytest.mark.parametrize("author", ["apollo", "human:apollo", "unverified:default", "default", "fleetreview-route"])
def test_operator_and_worker_addressed_comments_still_deliver(worker_home, monkeypatch, author):
    tid, agent = _live_worker(monkeypatch, "operator note")
    _comment(tid, author, "change the test, keep the rest unchanged")
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is True
    assert "keep the rest unchanged" in agent.steers[0]


def test_off_switch_flag_file_restores_machine_delivery(worker_home, monkeypatch):
    from hermes_constants import get_default_hermes_root

    flag = get_default_hermes_root() / "state" / kt.MIDRUN_MACHINE_NOTES_FLAG
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.touch()
    tid, agent = _live_worker(monkeypatch, "off switch")
    _comment(tid, "boomerang-wake", _SURFACED)
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is True
    assert "pr-base-drift" in agent.steers[0]


def test_dispatcher_soft_deadline_reaches_the_running_worker_once(worker_home, monkeypatch):
    """t_718e6208 round 2: the dispatcher's ``SOFT DEADLINE: hand back now`` is an instruction to the
    running worker. Through the real writer it is steered in once, and not replayed on the next poll."""
    import time

    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_worker_policy as kwp

    limit = 5400
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="deadline", assignee="worker-bot", max_runtime_seconds=limit)
        assert kb.claim_task(conn, tid) is not None
        start = int(time.time())
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET started_at = ? WHERE id = "
                         "(SELECT current_run_id FROM tasks WHERE id = ?)", (start, tid))
    finally:
        conn.close()
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_PROFILE", "worker-bot")
    agent = FakeAgent()
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False  # seed
    conn = kbc.connect()
    try:
        assert kbd.emit_soft_deadlines(conn, now=start + limit - kwp.soft_margin_seconds(limit)) == [tid]
    finally:
        conn.close()
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is True
    assert len(agent.steers) == 1 and kwp.SOFT_DEADLINE_COMMENT_PREFIX in agent.steers[0]
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is False
    assert len(agent.steers) == 1


@pytest.mark.parametrize("mode", ["shadow", "on"])
def test_a_failed_actor_lookup_loses_no_note(worker_home, monkeypatch, mode):
    """The watermark moves before the authors are looked up: a lookup that raised would lose both notes."""
    from hermes_cli import kanban_actors

    (worker_home / "config.yaml").write_text(f"records:\n  actors: '{mode}'\n")
    monkeypatch.setenv("HERMES_PROFILE", "worker-bot")
    agent = FakeAgent()
    conn = kbc.connect()
    try:
        tid = kb.create_task(conn, title="live task")
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        _unthrottle()
        kt.inject_new_comments_from_env(agent)
        kb.add_comment(conn, tid, author="desktop", body="first note")
        kb.add_comment(conn, tid, author="pr-only-ci-reds", body="second note")
    finally:
        conn.close()

    def broken(label):
        raise OSError("File name too long")

    monkeypatch.setattr(kanban_actors, "resolve", broken)
    _unthrottle()
    assert kt.inject_new_comments_from_env(agent) is True
    assert "first note" in agent.steers[0] and "second note" in agent.steers[0]
