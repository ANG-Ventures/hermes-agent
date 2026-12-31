"""Tests for the Kanban DB layer (hermes_cli.kanban_db)."""

from __future__ import annotations

import os
import concurrent.futures
import json
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import sqlite_support
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_workspace as kbw
import unittest.mock


@pytest.fixture(autouse=True)
def _clear_pr_state_caches():
    """Keep process-wide PR resolver state isolated between tests."""
    caches = [
        getattr(kb, name, None)
        for name in (
            "_PR_TERMINAL_STATE_CACHE",
            "_PR_NONTERMINAL_STATE_CACHES",
            "_PR_QUERY_CYCLE_SKIPS",
            "_PR_BOARD_CACHE_LAST_SEEN",
        )
    ]
    for cache in caches:
        if cache is not None:
            cache.clear()
    yield
    for cache in caches:
        if cache is not None:
            cache.clear()


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    """Isolated HERMES_HOME with an empty kanban DB."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "kanban@example.com"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Kanban Test"], check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, capture_output=True, text=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True, text=True)


# ---------------------------------------------------------------------------
# Schema / init
# ---------------------------------------------------------------------------







@pytest.mark.platforms("windows")
def test_cross_process_init_lock_uses_windows_byte_range_lock(tmp_path, monkeypatch):
    """Windows must use a real (non-blocking) process lock, not a no-op open.

    The init lock acquires with LK_NBLCK in a bounded retry loop (#36644) so a
    wedged holder can never block connect() forever; a clean acquire takes the
    lock once and releases it once.

    ``platforms("windows")``: ``msvcrt`` does not exist off Windows, so faking
    ``_IS_WINDOWS`` on Linux meant injecting a fake ``msvcrt`` module too —
    the test then asserted against its own stub rather than the byte-range
    locking API. Here the platform is real; only ``msvcrt.locking`` is
    instrumented so the call sequence is observable.
    """
    calls: list[tuple[int, int, int]] = []
    import msvcrt as _msvcrt

    fake_msvcrt = types.SimpleNamespace(
        LK_NBLCK=_msvcrt.LK_NBLCK,
        LK_UNLCK=_msvcrt.LK_UNLCK,
        locking=lambda fd, mode, nbytes: calls.append((fd, mode, nbytes)),
    )
    monkeypatch.setitem(sys.modules, "msvcrt", fake_msvcrt)

    db_path = tmp_path / "kanban.db"
    with kbc._cross_process_init_lock(db_path):
        # Acquired exactly once via the non-blocking byte-range lock.
        assert [call[1:] for call in calls] == [(fake_msvcrt.LK_NBLCK, 1)]

    # Released once on exit.
    assert [call[1:] for call in calls] == [
        (fake_msvcrt.LK_NBLCK, 1),
        (fake_msvcrt.LK_UNLCK, 1),
    ]


def test_connect_migrates_legacy_db_before_optional_column_indexes(tmp_path):
    """Legacy DBs missing additive indexed columns must migrate cleanly.

    SCHEMA_SQL runs in ``connect()`` before ``_migrate_add_optional_columns``.
    Indexes over additive columns therefore must be created after the
    migration adds those columns, or boards predating the column fail to
    open before migration can run.

    Covers all four indexes that sit on additive columns:
    - ``tasks.session_id``       -> ``idx_tasks_session_id``    (#28447)
    - ``tasks.tenant``           -> ``idx_tasks_tenant``        (#16081)
    - ``tasks.idempotency_key``  -> ``idx_tasks_idempotency``   (#17805)
    - ``task_events.run_id``     -> ``idx_events_run``          (#17805)
    """
    db_path = tmp_path / "legacy-kanban.db"
    conn = sqlite3.connect(str(db_path))
    # Pre-#16081 ``tasks`` shape: missing tenant, idempotency_key, session_id.
    conn.execute("""
        CREATE TABLE tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            body TEXT,
            assignee TEXT,
            status TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 0,
            created_by TEXT,
            created_at INTEGER NOT NULL,
            started_at INTEGER,
            completed_at INTEGER,
            workspace_kind TEXT NOT NULL DEFAULT 'scratch',
            workspace_path TEXT,
            claim_lock TEXT,
            claim_expires INTEGER
        )
    """)
    # Pre-#17805 ``task_events`` shape: missing run_id. Required because
    # ``_migrate_add_optional_columns`` unconditionally runs PRAGMA on
    # ``task_events`` for run_id back-fill.
    conn.execute("""
        CREATE TABLE task_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            payload TEXT,
            created_at INTEGER NOT NULL
        )
    """)
    conn.execute(
        "INSERT INTO tasks (id, title, status, created_at) "
        "VALUES ('legacy', 'old board task', 'ready', 1)"
    )
    conn.commit()
    conn.close()

    with kbc.connect(db_path) as migrated:
        task_columns = {
            row["name"] for row in migrated.execute("PRAGMA table_info(tasks)")
        }
        event_columns = {
            row["name"]
            for row in migrated.execute("PRAGMA table_info(task_events)")
        }
        indexes = {
            row["name"]
            for row in migrated.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            )
        }

    # Additive columns added by migration:
    assert "session_id" in task_columns
    assert "tenant" in task_columns
    assert "idempotency_key" in task_columns
    assert "run_id" in event_columns
    # And their indexes — the regression scope of this test:
    assert "idx_tasks_session_id" in indexes
    assert "idx_tasks_tenant" in indexes
    assert "idx_tasks_idempotency" in indexes
    assert "idx_events_run" in indexes


# ---------------------------------------------------------------------------
# Task creation + status inference
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Links + dependency resolution
# ---------------------------------------------------------------------------


def test_initial_status_blocked_is_sticky_across_recompute(kanban_home):
    """A task created with initial_status='blocked' must survive
    recompute_ready — the flag's documented purpose is parking a card for
    human ops (R3 gate), so the dispatcher must not auto-promote it.

    Regression: create_task set status='blocked' but emitted no 'blocked'
    event, so _has_sticky_block returned False and recompute_ready promoted
    the (parentless) card to ready on the next dispatcher tick, spawning a
    worker for a card that explicitly asked not to be dispatched.
    """
    with kb.connect() as conn:
        t = kb.create_task(conn, title="parked", initial_status="blocked")
        assert kb.get_task(conn, t).status == "blocked"
        promoted = kb.recompute_ready(conn)
        assert promoted == 0
        assert kb.get_task(conn, t).status == "blocked"
        # The sticky-block event must look like an operator block.
        row = conn.execute(
            "SELECT kind FROM task_events WHERE task_id = ? "
            "AND kind IN ('blocked', 'unblocked') ORDER BY id DESC LIMIT 1",
            (t,),
        ).fetchone()
        assert row is not None and row["kind"] == "blocked"


def test_initial_status_blocked_unblock_releases(kanban_home):
    """unblock_task is the legitimate exit from a created-blocked card —
    after an explicit unblock, recompute/normal flow may promote it."""
    with kb.connect() as conn:
        t = kb.create_task(conn, title="parked", initial_status="blocked")
        assert kb.unblock_task(conn, t)
        status = kb.get_task(conn, t).status
        assert status in ("ready", "todo")
        # And it stays promotable: recompute must not re-block it.
        kb.recompute_ready(conn)
        assert kb.get_task(conn, t).status in ("ready", "todo")


def test_initial_status_blocked_with_satisfied_parent_promotes_on_tick(kanban_home):
    """A creation hold becomes dependency-backed once a blocks edge is added."""
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        child = kb.create_task(
            conn, title="dependency hold", assignee="worker",
            initial_status="blocked",
        )
        kb.link_tasks(conn, parent, child, kind="blocks")
        assert kb.get_task(conn, child).status == "blocked"

        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status = 'done', completed_at = ? WHERE id = ?",
                (int(time.time()), parent),
            )
        result = kbd.dispatch_once(conn, dry_run=True)

        assert kb.get_task(conn, child).status == "ready"
        assert result.promoted == 1
        assert result.parent_satisfied_sticky == []


def test_explicit_block_with_satisfied_parent_stays_blocked_and_is_named(kanban_home):
    """Parent completion never overrides an explicit worker/operator block."""
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        child = kb.create_task(conn, title="needs input", assignee="worker")
        assert kb.block_task(
            conn, child, reason="choose an API", kind="needs_input",
        )
        kb.link_tasks(conn, parent, child, kind="blocks")

        assert kb.complete_task(conn, parent, result="done")
        result = kbd.dispatch_once(conn, dry_run=True)

        assert kb.get_task(conn, child).status == "blocked"
        assert result.spawned == []
        assert result.parent_satisfied_sticky == [child]


def test_legacy_untagged_creation_hold_with_satisfied_parent_promotes(kanban_home):
    """Pre-source-tag creation events retain dependency-release behavior."""
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        child = kb.create_task(conn, title="legacy hold", initial_status="blocked")
        conn.execute(
            "UPDATE task_events SET payload = ? WHERE task_id = ? AND kind = 'blocked'",
            (json.dumps({"reason": "created with initial_status=blocked"}), child),
        )
        conn.commit()
        kb.link_tasks(conn, parent, child, kind="blocks")

        with kb.write_txn(conn):
            conn.execute(
                "UPDATE tasks SET status = 'done', completed_at = ? WHERE id = ?",
                (int(time.time()), parent),
            )
        assert kb.recompute_ready(conn) == 1
        assert kb.get_task(conn, child).status == "ready"


def test_explicit_block_cannot_spoof_legacy_creation_reason(kanban_home):
    """A user-controlled reason never turns an explicit block into a creation hold."""
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        child = kb.create_task(conn, title="explicit hold", assignee="worker")
        assert kb.block_task(
            conn,
            child,
            reason="created with initial_status=blocked",
            kind="needs_input",
        )
        kb.link_tasks(conn, parent, child, kind="blocks")

        assert kb.complete_task(conn, parent, result="done")
        result = kbd.dispatch_once(conn, dry_run=True)

        assert kb.get_task(conn, child).status == "blocked"
        assert result.parent_satisfied_sticky == [child]


# ---------------------------------------------------------------------------
# Atomic claim (CAS)
# ---------------------------------------------------------------------------


def test_schedule_task_parks_time_delay_without_dispatching(kanban_home):
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="delayed recheck", assignee="ops")
        assert kb.schedule_task(conn, t, reason="run next week", wake_at=2_000_000_000) is True
        task = kb.get_task(conn, t)
        assert task.status == "scheduled"
        assert kb.claim_task(conn, t) is None

        events = kb.list_events(conn, t)
        # source_status is the phase unblock_task resumes into (t_7e2b7beb):
        # a plain park of a ready card resumes as an implementation run.
        assert any(
            e.kind == "scheduled"
            and e.payload == {"reason": "run next week", "source_status": "ready", "until": 2_000_000_000,
                              "status_after": "scheduled"}
            for e in events
        )


def test_stale_claim_reclaim_event_records_diagnostic_payload(
    kanban_home, monkeypatch,
):
    """``reclaimed`` events should carry claim_expires, last_heartbeat_at,
    and worker_pid so operators can diagnose why a claim went stale
    (#23025: previous payload only had ``stale_lock`` which gives no
    timing context)."""
    import json
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_notify as kbn

    with kbc.connect() as conn:
        t = kb.create_task(conn, title="x", assignee="a")
        host = _kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, t, claimer=f"{host}:worker")
        kbd._set_worker_pid(conn, t, 12345)
        old_expires = int(time.time()) - 3600
        hb_at = int(time.time()) - 1800
        conn.execute(
            "UPDATE tasks SET claim_expires = ?, last_heartbeat_at = ? "
            "WHERE id = ?",
            (old_expires, hb_at, t),
        )

        monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
        kb.release_stale_claims(conn, signal_fn=lambda _p, _s: None)
        row = conn.execute(
            "SELECT payload FROM task_events "
            "WHERE task_id = ? AND kind = 'reclaimed'",
            (t,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row["payload"])
        assert payload["claim_expires"] == old_expires
        assert payload["last_heartbeat_at"] == hb_at
        assert payload["worker_pid"] == 12345
        assert payload["host_local"] is True


def test_crashed_and_gave_up_events_include_redacted_worker_log_tail(
    kanban_home, monkeypatch,
):
    """Fast spawn failures must surface the actual worker error on the card."""
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_notify as kbn

    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kb.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(
            conn,
            title="wrong provider",
            assignee="worker",
            max_retries=1,
        )
        kb.claim_task(conn, tid, claimer=f"{host}:worker")
        kbd._set_worker_pid(conn, tid, 81234)

        log_dir = kb.worker_logs_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        secret = "sk-" + "abcdefghijklmnopqrstuvwxyz123456"
        (log_dir / f"{tid}.log").write_text(
            "startup noise\n"
            "Provider: openai-codex Model: claude-fable-5\n"
            f"HTTP 400: claude-fable-5 not supported with token {secret}\n",
            encoding="utf-8",
        )

        assert kbd.detect_crashed_workers(conn) == [tid]
        events = kb.list_events(conn, tid)

    crashed = next(event for event in events if event.kind == "crashed")
    gave_up = next(event for event in events if event.kind == "gave_up")
    for event in (crashed, gave_up):
        assert event.payload is not None
        tail = event.payload["stderr_tail"]
        assert "Provider: openai-codex Model: claude-fable-5" in tail
        assert "HTTP 400" in tail
        assert secret not in tail
def test_stale_claim_reclaim_without_spawn_counts_toward_breaker(kanban_home):
    """A claim that expires without a worker ever spawning is a non-success
    attempt (#111306): each automatic reclaim advances ``consecutive_failures``
    and the breaker trips at ``failure_limit`` instead of the card spinning
    claim -> reclaim -> claim forever."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="never spawned", assignee="a")
        host = kb._claimer_id().split(":", 1)[0]
        # Fork contract (#921 / t_09180e10): a pid-less host-local claim is
        # released only once its claimer is provably dead AND the launch bound
        # has passed (an unstamped orphan could still be spawning). Model that:
        # a real exited claimer pid, and the claim aged past the bound.
        dead = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
        dead.wait(timeout=10)
        for expected in (1, 2):
            kb.claim_task(conn, t, claimer=f"{host}:{dead.pid}")
            # No _set_worker_pid: the claimer never spawned a worker.
            old = int(time.time()) - kb.DEAD_CLAIMER_LAUNCH_BOUND_SECONDS - 3600
            conn.execute(
                "UPDATE tasks SET claim_expires = ?, started_at = ? WHERE id = ?",
                (int(time.time()) - 3600, old, t),
            )
            conn.execute(
                "UPDATE task_runs SET started_at = ? "
                "WHERE id = (SELECT current_run_id FROM tasks WHERE id = ?)",
                (old, t),
            )
            conn.commit()
            assert kb.release_stale_claims(
                conn, signal_fn=lambda _p, _s: None, failure_limit=2,
            ) == 1
            row = conn.execute(
                "SELECT status, consecutive_failures FROM tasks WHERE id = ?", (t,),
            ).fetchone()
            assert row["consecutive_failures"] == expected
        assert row["status"] == "blocked"
        kinds = [e.kind for e in kb.list_events(conn, t)]
        assert kinds[-2:] == ["reclaimed", "gave_up"]


def test_stale_claim_extend_live_worker_does_not_count_failure(
    kanban_home, monkeypatch,
):
    """The live-worker extend path must NOT increment ``consecutive_failures``
    (#111306): extending a still-alive worker's claim is not a failure."""
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_notify as kbn

    with kbc.connect() as conn:
        t = kb.create_task(conn, title="live worker", assignee="a")
        host = _kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, t, claimer=f"{host}:worker")
        kbd._set_worker_pid(conn, t, 12345)
        old_expires = int(time.time()) - 3600
        conn.execute(
            "UPDATE tasks SET claim_expires = ? WHERE id = ?",
            (old_expires, t),
        )
        monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: True)
        # Nothing reclaimed — the live claim is extended instead.
        assert kb.release_stale_claims(conn, signal_fn=lambda _p, _s: None) == 0
        row = conn.execute(
            "SELECT status, consecutive_failures FROM tasks WHERE id = ?",
            (t,),
        ).fetchone()
        assert row["status"] == "running"
        assert row["consecutive_failures"] == 0




def test_log_tail_redaction_failure_does_not_block_crash_recovery(
    kanban_home, monkeypatch,
):
    """Observability failure must not roll back the crash-state transition."""
    from agent import redact
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_notify as kbn

    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(
        redact,
        "redact_sensitive_text",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("redactor failed")),
    )

    with kb.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(
            conn,
            title="redactor failure",
            assignee="worker",
            max_retries=1,
        )
        kb.claim_task(conn, tid, claimer=f"{host}:worker")
        kbd._set_worker_pid(conn, tid, 81235)
        log_dir = kb.worker_logs_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / f"{tid}.log").write_text("HTTP 400\n", encoding="utf-8")

        assert kbd.detect_crashed_workers(conn) == [tid]
        task = kb.get_task(conn, tid)
        events = kb.list_events(conn, tid)

    assert task is not None and task.status == "blocked"
    for event in (event for event in events if event.kind in {"crashed", "gave_up"}):
        assert event.payload is not None
        assert "stderr_tail" not in event.payload


# ---------------------------------------------------------------------------
# Rate-limit requeue: a worker that bails on a provider quota wall must be
# released back to ``ready`` WITHOUT counting a failure, so a long (e.g.
# 5-hour) quota window can't trip the circuit breaker and permanently block
# the card. The respawn guard then defers it on a cooldown until quota
# returns. Regression coverage for the kanban-rate-limit-failure report.
# ---------------------------------------------------------------------------


def _exited_status(code: int) -> int:
    """Raw wait-status for a WIFEXITED child with the given exit code."""
    return code << 8


def test_rate_limit_exit_requeues_without_counting_failure(
    kanban_home, monkeypatch,
):
    """A rate-limit sentinel exit releases the task to ``ready`` and leaves
    ``consecutive_failures`` untouched — the breaker must never trip on a
    transient throttle, even across many quota-wall hits."""
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_notify as kbn
    from hermes_cli import kanban_db_dispatch as _kbd

    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kbc.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="rl", assignee="a")

        # Simulate FAR more quota-wall hits than DEFAULT_FAILURE_LIMIT (2).
        # If any of these counted as a failure the task would be blocked.
        for i in range(6):
            pid = 70000 + i
            # Claim to open a real run (so detect_crashed_workers can close
            # it with a rate_limited outcome), then point the claim at this
            # host + a dead pid so the crash path acts on it.
            kb.claim_task(conn, tid, claimer=f"{host}:w{i}")
            conn.execute(
                "UPDATE tasks SET worker_pid=?, consecutive_failures=? "
                "WHERE id=?",
                (pid, 0, tid),
            )
            conn.commit()
            _kbd._record_worker_exit(
                pid, _exited_status(_kb.KANBAN_RATE_LIMIT_EXIT_CODE)
            )

            crashed = kbd.detect_crashed_workers(conn)
            # Rate-limited requeues are NOT crashes.
            assert tid not in crashed
            rl = getattr(_kbd.detect_crashed_workers, "_last_rate_limited", [])
            assert tid in rl

            task = kb.get_task(conn, tid)
            assert task.status == "ready", (
                f"hit {i}: should requeue ready, got {task.status}"
            )
            assert task.consecutive_failures == 0, (
                f"hit {i}: rate-limit must not count a failure, "
                f"got {task.consecutive_failures}"
            )

        # Last failure error stamped so the respawn guard recognizes the
        # quota wall.
        assert task.last_failure_error and "rate-limited" in task.last_failure_error

        # A ``rate_limited`` run outcome was recorded (not ``crashed``).
        outcomes = [
            r["outcome"] for r in conn.execute(
                "SELECT outcome FROM task_runs WHERE task_id=?", (tid,),
            ).fetchall()
        ]
        assert "rate_limited" in outcomes
        assert "crashed" not in outcomes


@pytest.mark.parametrize("lane", ["ready", "review"])
def test_terminal_provider_exit_blocks_after_one_attempt_in_either_lane(kanban_home, monkeypatch, lane):
    """A worker that exits ``KANBAN_TERMINAL_PROVIDER_EXIT_CODE`` (credential revoked, model
    gone) parks the card ``blocked`` on the FIRST death — well below ``failure_limit`` and the
    per-task ``max_retries`` — with the provider error as the reason, sticky against
    ``recompute_ready``. Same booking for the implementation and the review lane (#114587)."""
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_notify as kbn
    from hermes_cli import kanban_db_dispatch as _kbd

    monkeypatch.setattr(_kb, "_pid_alive", lambda _pid: False)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")

    with kbc.connect() as conn:
        host = _kb._claimer_id().split(":", 1)[0]
        tid = kb.create_task(conn, title="terminal", assignee="a", max_retries=5)
        claimed = kb.claim_task(conn, tid, claimer=f"{host}:w0")
        if lane == "review":
            assert kb.request_review(conn, tid, summary="done", reviewer="r",
                                     expected_run_id=claimed.current_run_id)
            assert kb.claim_review_task(conn, tid, claimer=f"{host}:r0") is not None
        pid = 71000
        conn.execute("UPDATE tasks SET worker_pid=? WHERE id=?", (pid, tid))
        conn.commit()
        _kbd._record_worker_exit(pid, _exited_status(_kb.KANBAN_TERMINAL_PROVIDER_EXIT_CODE))

        crashed = kbd.detect_crashed_workers(conn)
        assert tid in crashed
        assert tid in getattr(_kbd.detect_crashed_workers, "_last_auto_blocked", [])

        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.consecutive_failures == 1  # one spawn, not failure_limit / max_retries of them
        assert "terminal provider error" in (task.last_failure_error or "")
        gave_up = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='gave_up'", (tid,),
        ).fetchone()
        assert json.loads(gave_up["payload"])["terminal_provider"] is True

        # Sticky: the breaker did not reach its counter limit, yet the card must stay parked
        # until an operator fixes the provider and unblocks it.
        kb.recompute_ready(conn)
        assert kb.get_task(conn, tid).status == "blocked"




def test_respawn_guard_defers_rate_limited_within_cooldown(
    kanban_home, monkeypatch,
):
    """Within the cooldown after a rate-limit requeue, the guard defers the
    respawn; after the cooldown it allows a probe — and crucially does NOT
    fall into ``blocker_auth`` (which would defer forever)."""
    import hermes_cli.kanban_db as _kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli import kanban_db_notify as kbn

    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rl-guard", assignee="a")
        # Seed a rate_limited run that just ended + the stamped error.
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='rate_limited', status='rate_limited', "
            "ended_at=? WHERE id=?",
            (now, run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            ("pid 1 exited rate-limited (quota wall) — requeued", tid),
        )
        conn.commit()

        # Inside cooldown → defer with the rate-limit-specific reason.
        monkeypatch.setattr(_kb.time, "time", lambda: now + 100)
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"

        # Past cooldown → allowed (None), NOT trapped by blocker_auth even
        # though last_failure_error contains "rate-limited".
        monkeypatch.setattr(_kb.time, "time", lambda: now + 400)
        assert kbd.check_respawn_guard(conn, tid) is None


@pytest.mark.parametrize(
    "error_text, expected",
    [
        # Worker progress prose talking about *writing*, not an auth failure
        # (#117009): must NOT trip the guard.
        ("Workstream C items C-3 and C-4: author t  (90.59s)", None),
        ("docs authored by the previous cycle", None),
        ("relying on an authoritative source", None),
        # Genuine auth failures must still trip the guard, one row per
        # curated stem family (bare, -ate, -ize, -ise).
        ("401 auth failed", "blocker_auth"),
        ("authentication error from provider", "blocker_auth"),
        ("still authorizing the request", "blocker_auth"),
        ("still authorising the request", "blocker_auth"),
    ],
)
def test_respawn_guard_blocker_auth_curated_not_open_stem(
    kanban_home, monkeypatch, error_text, expected,
):
    """``_RESPAWN_BLOCKER_RE`` used to use an open ``auth\\w*`` stem that matched
    ordinary English words like "author"/"authored"/"authoring"/"authoritative"
    in worker progress prose, parking a healthy ``ready`` card forever (#117009).
    The auth family must be a curated set of real auth-failure tokens."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "0")

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="prose", assignee="a")
        conn.execute(
            "UPDATE tasks SET last_failure_error=? WHERE id=?",
            (error_text, tid),
        )
        conn.commit()
        assert kbd.check_respawn_guard(conn, tid) == expected


def test_respawn_guard_ignores_auth_words_in_crashed_worker_output(kanban_home, monkeypatch):
    """A plain crash's captured stdout is context, not a diagnosis.

    ``_classify_dead_worker`` appends the worker's last output to the persisted
    failure text.  A benign command such as ``claude auth status`` must not turn
    an unrelated crash into a permanent auth guard on the next dispatch.
    """
    with kbc.connect() as conn:
        crashed_id = kb.create_task(conn, title="crashed", assignee="a")
        kb.claim_task(conn, crashed_id)
        crashed_run_id = kb.get_task(conn, crashed_id).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='crashed', status='failed', ended_at=? "
            "WHERE id=?",
            (5_000_000, crashed_run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            (
                "pid 1 killed by signal 9. Worker's last output: "
                "'env -u ANTHROPIC_API_KEY claude auth status --text'",
                crashed_id,
            ),
        )

        spawn_failed_id = kb.create_task(conn, title="spawn failed", assignee="a")
        kb.claim_task(conn, spawn_failed_id)
        spawn_run_id = kb.get_task(conn, spawn_failed_id).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='spawn_failed', status='failed', ended_at=? "
            "WHERE id=?",
            (5_000_000, spawn_run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, "
            "claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, "
            "last_failure_error=? WHERE id=?",
            ("provider authentication failed", spawn_failed_id),
        )
        conn.commit()

        # Fork: a blocker_auth failure is age-bound by the rate-limit cooldown
        # (test_respawn_guard_blocker_auth_is_age_bound); read inside it.
        monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
        monkeypatch.setattr(kb.time, "time", lambda: 5_000_030)
        assert kbd.check_respawn_guard(conn, crashed_id) is None
        assert kbd.check_respawn_guard(conn, spawn_failed_id) == "blocker_auth"


@pytest.mark.platforms("linux")
def test_infrastructure_spawn_refusal_never_charges_the_card(
    kanban_home, monkeypatch, all_assignees_spawnable,
):
    """The host refusing to place a worker (managed gateway, user bus gone —
    #114720) is not a card failure: through the REAL spawn boundary and the
    real dispatcher accounting, ``consecutive_failures`` stays put, the breaker
    never parks the card as a bare ``blocked``, the run is tagged
    ``infrastructure`` and the guard spaces the retries. A control spawn
    failure on the same card still counts.

    Linux-only by construction: ``restart_safe_gateway_child_argv`` returns
    ``in_process`` before the systemd probes on any other OS, so the real
    boundary cannot refuse there (the spawn stub's ``unreachable`` would then
    be booked as an ordinary failure)."""
    from gateway import systemd_scope

    monkeypatch.setattr(systemd_scope, "_is_supervised_gateway_process", lambda: True)
    monkeypatch.setenv("INVOCATION_ID", "managed-gateway")
    monkeypatch.setattr(systemd_scope, "_systemd_run_user_scope_available", lambda: False)
    # Fork: ``kanban.rate_limit_cooldown_seconds`` (config, default 300) is authoritative over the
    # HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS env bridge (#655), so drive the cooldown through the resolver seam.
    cooldown = {"seconds": 0}
    monkeypatch.setattr(kb, "_resolve_rate_limit_cooldown_seconds", lambda: cooldown["seconds"])

    def spawn_via_real_boundary(task, workspace, board=None):
        kbd._restart_safe_worker_argv(task, ["hermes", "chat"])  # raises: real probe verdict, real _degrade()
        raise AssertionError("unreachable")

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="bus is down", assignee="a")
        for _ in range(3):
            res = kbd.dispatch_once(conn, spawn_fn=spawn_via_real_boundary, failure_limit=2)
            assert res.auto_blocked == []
        row = conn.execute(
            "SELECT status, block_kind, consecutive_failures, last_failure_error FROM tasks WHERE id = ?", (tid,),
        ).fetchone()
        assert (row["status"], row["block_kind"], row["consecutive_failures"]) == ("ready", None, 0)
        assert "enable-linger" in row["last_failure_error"]
        runs = conn.execute(
            "SELECT outcome, metadata FROM task_runs WHERE task_id = ? ORDER BY id", (tid,),
        ).fetchall()
        assert [r["outcome"] for r in runs] == ["spawn_failed"] * 3
        assert all(json.loads(r["metadata"])["infrastructure"] is True for r in runs)

        cooldown["seconds"] = 300
        assert kbd.check_respawn_guard(conn, tid) == "infrastructure_cooldown"

        # Control: an ordinary spawn failure on the same card still spends budget.
        cooldown["seconds"] = 0

        def spawn_broken(task, workspace, board=None):
            raise RuntimeError("profile launcher exploded")

        kbd.dispatch_once(conn, spawn_fn=spawn_broken, failure_limit=2)
        assert conn.execute(
            "SELECT consecutive_failures FROM tasks WHERE id = ?", (tid,),
        ).fetchone()[0] == 1


# ---------------------------------------------------------------------------
# Complete / block / unblock / archive / assign
# ---------------------------------------------------------------------------


def test_recompute_ready_honours_dispatcher_failure_limit(kanban_home):
    """The guard's effective limit must follow the same resolution order
    as the circuit breaker (#35072): per-task max_retries → dispatcher
    failure_limit → DEFAULT_FAILURE_LIMIT.

    Without threading the dispatcher's ``kanban.failure_limit`` through,
    the guard falls back to DEFAULT_FAILURE_LIMIT and disagrees with the
    breaker — sticking a task prematurely (config limit > default) or
    letting a tripped task escape (config limit < default).
    """
    with kbc.connect() as conn:
        # Config allows MORE retries than the default. A task blocked
        # with failures below the configured limit must still recover.
        t = kb.create_task(conn, title="lenient", assignee="a")
        conn.execute(
            "UPDATE tasks SET status='blocked', consecutive_failures=? "
            "WHERE id=?",
            (kb.DEFAULT_FAILURE_LIMIT, t),
        )
        kb._append_event(conn, t, "gave_up", {"effective_limit": kb.DEFAULT_FAILURE_LIMIT})
        conn.commit()
        # Default-limit call would stick it (failures >= default).
        assert kb.recompute_ready(conn) == 0
        assert kb.get_task(conn, t).status == "blocked"
        # Dispatcher configured a higher limit → recover, preserve counter.
        promoted = kb.recompute_ready(
            conn, failure_limit=kb.DEFAULT_FAILURE_LIMIT + 2
        )
        assert promoted == 1
        task = kb.get_task(conn, t)
        assert task.status == "ready"
        assert task.consecutive_failures == kb.DEFAULT_FAILURE_LIMIT

        # Config allows FEWER retries than the default. A task at the
        # stricter limit must stay blocked even though it's below default.
        t2 = kb.create_task(conn, title="strict", assignee="a")
        conn.execute(
            "UPDATE tasks SET status='blocked', consecutive_failures=1 "
            "WHERE id=?",
            (t2,),
        )
        kb._append_event(conn, t2, "gave_up", {"effective_limit": 1})
        conn.commit()
        # Default-limit (2) would recover it (1 < 2).
        # Stricter config limit (1) must keep it blocked (1 >= 1).
        assert kb.recompute_ready(conn, failure_limit=1) == 0
        assert kb.get_task(conn, t2).status == "blocked"


# ---------------------------------------------------------------------------
# Parent-completion invariant at the claim gate (RCA t_a6acd07d)
# ---------------------------------------------------------------------------


def test_delete_archived_task_removes_related_rows(kanban_home):
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent")
        tid = kb.create_task(conn, title="child", parents=[parent], assignee="worker")
        kb.add_comment(conn, tid, "user", "cleanup me")
        kb.claim_task(conn, tid)
        kb.complete_task(conn, tid, result="done")
        assert kb.archive_task(conn, tid)
        conn.execute(
            "INSERT INTO kanban_notify_subs(task_id, platform, chat_id, thread_id, user_id, created_at, last_event_id) "
            "VALUES (?, 'telegram', '123', '', 'u', 0, 0)",
            (tid,),
        )
        conn.commit()

        assert kb.delete_archived_task(conn, tid) is True
        assert kb.get_task(conn, tid) is None
        assert conn.execute("SELECT COUNT(*) FROM task_links WHERE child_id = ? OR parent_id = ?", (tid, tid)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM task_comments WHERE task_id = ?", (tid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ?", (tid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (tid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM kanban_notify_subs WHERE task_id = ?", (tid,)).fetchone()[0] == 0


def test_delete_task_removes_task_and_cascades(kanban_home):
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="to-delete", assignee="alice")
        kb.add_comment(conn, t, "user", "comment")
        kb.add_comment(conn, t, "user", "another")
        assert kb.delete_task(conn, t)
        assert kb.get_task(conn, t) is None
        assert len(kb.list_comments(conn, t)) == 0
        assert len(kb.list_events(conn, t)) == 0
        assert len(kb.list_runs(conn, t)) == 0


def _running_task_with_pid(conn, pid: int) -> str:
    """Create a task in ``running`` state whose ``worker_pid`` is ``pid``."""
    t = kb.create_task(conn, title="live worker", assignee="alice")
    assert kb.claim_task(conn, t) is not None
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (pid, t))
    return t


def test_delete_task_refuses_running_task_with_live_pid(kanban_home):
    with kb.connect() as conn:
        # os.getpid() is by definition alive, so this is a real liveness
        # check rather than a mocked one.
        t = _running_task_with_pid(conn, os.getpid())
        with pytest.raises(kb.TaskRunningError) as exc:
            kb.delete_task(conn, t)
        assert exc.value.task_id == t
        assert exc.value.worker_pid == os.getpid()
        # Distinguishable from the "not found -> False" path, and the row
        # plus its forensic trail must survive the refusal.
        survived = kb.get_task(conn, t)
        assert survived is not None and survived.status == "running"
        assert len(kb.list_runs(conn, t)) == 1
        assert len(kb.list_events(conn, t)) > 0


def test_delete_task_force_deletes_running_task(kanban_home):
    with kb.connect() as conn:
        t = _running_task_with_pid(conn, os.getpid())
        assert kb.delete_task(conn, t, force=True) is True
        assert kb.get_task(conn, t) is None


def test_delete_task_allows_running_task_with_dead_pid(kanban_home):
    """The guard keys on a LIVE pid — a crashed worker stays cleanable."""
    with kb.connect() as conn:
        t = _running_task_with_pid(conn, os.getpid())
        with unittest.mock.patch.object(kb, "_pid_alive", return_value=False):
            assert kb.delete_task(conn, t) is True
        assert kb.get_task(conn, t) is None


def test_delete_task_missing_returns_false_not_running_error(kanban_home):
    """A missing id must not be reported as a live-claim refusal."""
    with kb.connect() as conn:
        assert kb.delete_task(conn, "t_nonexistent") is False
        assert kb.delete_task(conn, "t_nonexistent", force=True) is False


# --- HERMES_KANBAN_SANDBOX -------------------------------------------------
#
# Same incident, upstream cause: ``HERMES_KANBAN_DB`` outranks anything
# ``HERMES_HOME``-derived, and the dispatcher pins it into every worker env.
# A worker that redirected only HERMES_HOME believed it was sandboxed and
# wrote six real cards to the production board.

def _simulate_inherited_pin(monkeypatch, pin: Path, *, started_at: Path) -> None:
    """Make the guard see an INHERITED pin under a later HERMES_HOME redirect.

    The real shape is a dispatched worker: the dispatcher put
    ``HERMES_KANBAN_DB`` in its env before the process started, and the worker
    then moved ``HERMES_HOME`` to sandbox itself. Reproduce that by setting the
    module's import-time snapshot to the pin plus the HERMES_HOME the process
    "started" with, rather than relying on this test process's real startup env.
    """
    monkeypatch.setattr(kb, "_PIN_AT_IMPORT", str(pin))
    monkeypatch.setattr(kb, "_HERMES_HOME_AT_IMPORT", str(started_at))


def test_kanban_db_override_outranks_hermes_home_without_sandbox(tmp_path, monkeypatch):
    """The trap is now closed: HERMES_HOME alone does not sandbox, so we refuse.

    The pin still OUTRANKS ``HERMES_HOME`` — that precedence is unchanged and is
    what the dispatcher→worker handoff depends on. What changed is that a caller
    which stated an isolation intent and would have silently got the live board
    gets an error instead of a path.
    """
    live = tmp_path / "live" / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "scratch"))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())
    _simulate_inherited_pin(monkeypatch, live, started_at=tmp_path / "live")
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path()


def test_sandbox_flag_makes_hermes_home_win_over_every_path_pin(tmp_path, monkeypatch):
    live_root = tmp_path / "live"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(scratch))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live_root / "kanban.db"))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(live_root))
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(live_root / "workspaces"))
    monkeypatch.setenv("HERMES_KANBAN_ATTACHMENTS_ROOT", str(live_root / "attachments"))
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")

    assert kb.kanban_sandbox_enabled() is True
    resolved = [
        kb.kanban_db_path(),
        kb.kanban_home(),
        kb.workspaces_root(),
        kb.attachments_root(),
    ]
    # Nothing may reach the pinned "live" root.
    for path in resolved:
        assert live_root not in path.parents and path != live_root, path
    # And the db must land under the redirected HERMES_HOME.
    assert kb.kanban_db_path() == scratch / "kanban.db"


def test_sandbox_flag_covers_every_declared_path_pin(tmp_path, monkeypatch):
    """Every var in the declared pin list must actually be neutralised.

    Guards against a new pin being added to the module without being
    routed through ``_kanban_path_override``.
    """
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    for name in kb._KANBAN_PATH_PIN_ENV_VARS:
        monkeypatch.setenv(name, str(tmp_path / "live"))
        assert kb._kanban_path_override(name) == "", name


def test_sandboxed_worker_env_cannot_reach_live_board(tmp_path, monkeypatch):
    """The exact incident shape: full worker env + redirected HERMES_HOME."""
    live_board = tmp_path / "live" / "boards" / "ban-forensics" / "kanban.db"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    # Stock dispatched-worker env.
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live_board))
    monkeypatch.setenv("HERMES_KANBAN_WORKSPACES_ROOT", str(tmp_path / "live" / "workspaces"))
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_live")
    # The "documented" hermeticity move, plus the new flag.
    monkeypatch.setenv("HERMES_HOME", str(scratch))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")

    resolved = kb.kanban_db_path()
    assert resolved != live_board
    assert str(resolved).startswith(str(scratch))

    # Write for real and prove the live path was never created.
    kb.init_db()
    with kb.connect() as conn:
        kb.create_task(conn, title="fixture card")
    assert not live_board.exists()


def test_override_escaping_hermes_home_REFUSES(tmp_path, monkeypatch):
    """The escape is REFUSED, not merely logged — every time, not once.

    This is the t_d2b884e7 shape: the warning fired, verbatim and accurate,
    and the probe wrote a junk card plus 17 events onto 16 production cards
    anyway. A warning on a destructive path is fail-open.
    """
    live = tmp_path / "live" / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "scratch"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())
    _simulate_inherited_pin(monkeypatch, live, started_at=tmp_path / "live")

    with pytest.raises(kb.KanbanPinDivergenceError) as first:
        kb.kanban_db_path()
    assert "did NOT" in str(first.value)
    assert "HERMES_KANBAN_SANDBOX=1" in str(first.value)
    # A second call must refuse too: a warn-once ledger here would let a
    # caller simply retry its way onto the live board.
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path()
    # And the live DB was never created, because no path was ever handed back.
    assert not live.exists()


def test_diverged_pin_cannot_create_a_task_or_append_an_event(tmp_path, monkeypatch):
    """The acceptance shape: no WRITE can reach the pinned live board.

    The incident was not a bad path string, it was rows on production cards.
    Drive the actual mutation entry points, not just the resolver.
    """
    live_root = tmp_path / "live"
    live_root.mkdir()
    live = live_root / "kanban.db"
    # Build a REAL board at the pinned path first, with HERMES_HOME agreeing,
    # so the refusal below cannot be confused with "the DB did not exist".
    monkeypatch.setenv("HERMES_HOME", str(live_root))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())
    with kb.connect() as conn:
        real_task = kb.create_task(conn, title="production card", assignee="alice")
    before = _row_and_event_counts(live)
    assert before["tasks"] == 1

    # Now the incident: redirect HERMES_HOME to sandbox, pin still points live.
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "scratch"))
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())
    _simulate_inherited_pin(monkeypatch, live, started_at=live_root)

    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path()
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.connect()
    with pytest.raises(kb.KanbanPinDivergenceError):
        with kb.connect_closing() as conn:
            kb.create_task(conn, title="junk card")
    with pytest.raises(kb.KanbanPinDivergenceError):
        with kb.connect_closing() as conn:
            kb._append_event(conn, real_task, "review_stale_alerted", {})
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.init_db()

    assert _row_and_event_counts(live) == before


def _row_and_event_counts(db_path: Path) -> dict:
    """Read tasks/events straight off disk, bypassing kanban_db entirely.

    Deliberately NOT via ``kb.connect()``: the guard under test refuses that,
    and a counting helper that the guard can block would make the assertion
    vacuous.
    """
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            "tasks": conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
            "events": conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0],
        }
    finally:
        conn.close()


def test_no_refusal_when_override_lives_inside_hermes_home(tmp_path, monkeypatch):
    """The dispatcher's normal pin (inside the root) must resolve untouched."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    inside = kb.kanban_home() / "kanban" / "boards" / "b" / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(inside))
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())

    assert kb.kanban_db_path() == inside


def test_pin_without_hermes_home_still_resolves(tmp_path, monkeypatch):
    """The ordinary operator case: a pin and no HERMES_HOME at all.

    Nobody claimed an isolation intent here, so there is no divergence to
    refuse and the pin must keep working exactly as before.
    """
    live = tmp_path / "live" / "kanban.db"
    monkeypatch.delenv("HERMES_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())

    assert kb.kanban_db_path() == live


# --- pin vs EXPLICIT board argument ----------------------------------------
#
# The other shape of the same class: the caller passes a board argument, the
# pin resolves to a DIFFERENT board's DB, and the pin wins — so the caller
# reads (and writes) a board it did not ask for. Produced two wrong readings
# inside one task (t_a1e6e877): a repro that wrote junk cards to the live
# default board, and a review probe that nearly became a false BEHAVIOUR
# finding against correct code. Making it loud did not stop it (t_d2b884e7),
# so the contradiction now REFUSES.

_CONTRADICTION_MARKER = "outranks the board argument"


@pytest.fixture
def _pin_contradiction_env(tmp_path, monkeypatch):
    """Worker-shaped env: an INHERITED pin on one board, callers asking another.

    The pin is made to look inherited under a later ``HERMES_HOME`` redirect —
    the dispatched-worker shape the guard exists for. A pin the process chose
    itself is deliberately NOT a refusal (see
    ``test_a_self_chosen_pin_outside_hermes_home_is_left_alone``).
    """
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())
    monkeypatch.setattr(kb, "_CHECKED_PIN_BOARD_CONTRADICTIONS", set())
    pinned = kb.board_dir("pinned-board") / "kanban.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pinned))
    _simulate_inherited_pin(monkeypatch, pinned, started_at=tmp_path / "dispatcher-home")
    return pinned


def test_a_self_chosen_pin_outside_hermes_home_is_left_alone(tmp_path, monkeypatch):
    """The narrowing, stated as a test: choosing your own pin is not the bug.

    Every kanban test fixture, and any tool that deliberately opens a specific
    DB, pins ``HERMES_KANBAN_DB`` itself while ``HERMES_HOME`` points somewhere
    else entirely. Nobody is being silently un-sandboxed there — the caller
    named the file. A blanket refusal broke 33 such tests across 9 files, so
    this shape must keep resolving, for both guards.
    """
    chosen = tmp_path / "my-own" / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes_test"))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())
    monkeypatch.setattr(kb, "_CHECKED_PIN_BOARD_CONTRADICTIONS", set())
    # Nothing inherited: this process set the pin itself.
    monkeypatch.setattr(kb, "_PIN_AT_IMPORT", "")
    monkeypatch.setattr(kb, "_HERMES_HOME_AT_IMPORT", str(tmp_path / "hermes_test"))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(chosen))

    assert kb.kanban_db_path() == chosen          # escape guard: no refusal
    assert kb.kanban_db_path("default") == chosen  # board guard: no refusal


def test_a_pin_reaching_the_machines_real_hermes_home_always_refuses(
    tmp_path, monkeypatch,
):
    """Shape 2 of the hazard: no in-process change, but the pin IS production.

    ``HERMES_HOME=$(mktemp -d) HERMES_KANBAN_DB=~/.hermes/kanban.db cmd`` sets
    both at once, so there is no redirect to detect — and it is still the
    incident. Refusal must not depend on provenance when the target is the
    machine's live board.
    """
    from hermes_constants import _get_platform_default_hermes_home

    live = _get_platform_default_hermes_home() / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "scratch"))
    monkeypatch.delenv("HERMES_KANBAN_SANDBOX", raising=False)  # kanban-sandbox: off — tests pin/root precedence itself
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(kb, "_CHECKED_OVERRIDE_ESCAPES", set())
    monkeypatch.setattr(kb, "_CHECKED_PIN_BOARD_CONTRADICTIONS", set())
    # Deliberately NOT inherited — provenance must not excuse this.
    monkeypatch.setattr(kb, "_PIN_AT_IMPORT", "")
    monkeypatch.setattr(kb, "_HERMES_HOME_AT_IMPORT", str(tmp_path / "scratch"))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(live))

    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path()


def test_pin_contradicting_explicit_board_arg_REFUSES(_pin_contradiction_env):
    """The contradiction raises, names both paths, and raises EVERY time."""
    pinned = _pin_contradiction_env
    with pytest.raises(kb.KanbanPinDivergenceError) as first:
        kb.kanban_db_path("other-board")
    message = str(first.value)
    assert _CONTRADICTION_MARKER in message
    # Must name the board asked for AND both paths, or it can't be acted on.
    assert "other-board" in message
    assert str(pinned) in message
    assert str(kb.board_dir("other-board") / "kanban.db") in message
    assert "HERMES_KANBAN_SANDBOX=1" in message
    # Not warn-once: a retry must not succeed where the first call refused.
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path("other-board")
    # And the same refusal reaches a caller going through connect().
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.connect(board="other-board")


def test_pin_contradiction_refuses_without_hermes_home(
    _pin_contradiction_env, monkeypatch,
):
    """The gap shape: no HERMES_HOME, so the escape guard cannot fire.

    ``_refuse_if_override_escapes_hermes_home`` returns early with no
    ``HERMES_HOME`` set. This case must still refuse, or the exact situation
    that produced the two wrong readings stays fail-open.
    """
    monkeypatch.delenv("HERMES_HOME", raising=False)
    with pytest.raises(kb.KanbanPinDivergenceError) as err:
        kb.kanban_db_path("other-board")
    assert _CONTRADICTION_MARKER in str(err.value)
    assert "did NOT" not in str(err.value)


def test_no_refusal_when_pin_matches_requested_board(_pin_contradiction_env):
    """The normal worker case: pin and board argument agree. Must resolve."""
    assert kb.kanban_db_path("pinned-board") == _pin_contradiction_env


def test_uncreated_pin_agreement_requires_exact_missing_tail(tmp_path):
    """A missing grandparent still permits identical pins, not lookalikes."""
    board = tmp_path / "missing" / "boards" / "kanban.db"
    assert kb._pin_file_agrees(board, board)
    assert not kb._pin_file_agrees(board, board.with_name("other.db"))
    assert not kb._pin_file_agrees(board, tmp_path / "MISSING" / "boards" / "kanban.db")


def test_identical_pin_under_uncreated_home_does_not_refuse(tmp_path, monkeypatch):
    home = tmp_path / "missing" / ".hermes"
    pin = home / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pin))
    monkeypatch.setattr(kb, "_pin_divergence_is_a_hazard", lambda target: True)
    kb._CHECKED_OVERRIDE_ESCAPES.clear()
    try:
        assert kb.kanban_db_path() == pin
    finally:
        kb._CHECKED_OVERRIDE_ESCAPES.clear()


@pytest.mark.usefixtures("kanban_pins")  # pins a kanban path on purpose (t_65791cd2)
def test_missing_pin_agreement_is_shared_by_both_guards(tmp_path, monkeypatch):
    """An uncreated home and an uncreated DB use the same exact-tail rule."""
    home = tmp_path / "missing" / ".hermes"
    pin = home / "boards" / "kanban.db"
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(pin))
    monkeypatch.setattr(kb, "_pin_divergence_is_a_hazard", lambda target: True)
    kb._CHECKED_OVERRIDE_ESCAPES.clear()
    try:
        assert kb.kanban_db_path() == pin
        assert kb._pin_tree_agrees(pin, home)
        assert not kb._pin_tree_agrees(tmp_path / "MISSING" / ".hermes" / "kanban.db", home)
        assert not kb._pin_tree_agrees(tmp_path / "missing" / ".HERMES" / "kanban.db", home)
        assert not kb._pin_tree_agrees(tmp_path / "missing" / "other" / "kanban.db", home)
    finally:
        kb._CHECKED_OVERRIDE_ESCAPES.clear()


def test_no_refusal_when_board_arg_is_none(_pin_contradiction_env):
    """board=None means the pin IS the intended source of truth — no conflict."""
    assert kb.kanban_db_path() == _pin_contradiction_env


def test_sandbox_flag_neutralises_the_pin_so_nothing_refuses(
    _pin_contradiction_env, monkeypatch,
):
    """The documented escape hatch: HERMES_KANBAN_SANDBOX=1 still isolates.

    Under the sandbox the pin is neutralised, so the divergence cannot arise
    and the requested board resolves for real.
    """
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    resolved = kb.kanban_db_path("other-board")
    assert resolved == kb.board_dir("other-board") / "kanban.db"


def test_board_enumeration_does_not_trip_the_refusal(_pin_contradiction_env):
    """Bulk enumeration must not refuse, or every sweep dies under a pin.

    ``read_board_metadata`` fills a display ``db_path`` for every board on
    disk; under a pin every non-active slug trivially disagrees. With the
    guard raising, an unscoped sweep would not merely be noisy — it would
    break the dispatcher.
    """
    for slug in ("alpha-board", "beta-board", "gamma-board"):
        (kb.board_dir(slug)).mkdir(parents=True, exist_ok=True)
        (kb.board_dir(slug) / "board.json").write_text("{}", encoding="utf-8")
    boards = kb.list_boards(include_archived=False)
    kbd.count_running_tasks_other_boards(board="pinned-board")
    assert len(boards) >= 4  # default + the three created above


def test_no_board_enumerator_trips_the_refusal(_pin_contradiction_env):
    """Class gate: every REACHABLE board-enumerating entry point must survive.

    Discovery is derived from ``list_boards()`` rather than from a hand-written
    list of slugs, and each entry point is driven end-to-end so the nested
    ``connect()`` / ``connect_closing()`` resolutions are covered too. That
    nesting is why a per-call flag cannot work: ``_board_task_counts`` and
    ``_board_counts`` also open the board, and ``connect()`` re-resolves the
    path internally with no flag to thread through.

    Now that the guard RAISES, an unscoped enumerator is not a noise bug — it
    is an outage. This gate is what proves the ``enumerating_boards`` extent
    covers them all.

    DOES NOT COVER: enumerators that are nested closures inside a running
    coroutine (``gateway/kanban_watchers.py``'s ``_board_db_fingerprint``) are
    not importable and cannot be driven from here.
    """
    from hermes_cli import kanban as kc
    from plugins.kanban.dashboard import plugin_api

    for slug in ("alpha-board", "beta-board", "gamma-board"):
        kb.board_dir(slug).mkdir(parents=True, exist_ok=True)
        (kb.board_dir(slug) / "board.json").write_text("{}", encoding="utf-8")

    # The pinned DB must actually EXIST, or every enumerator short-circuits on
    # its `path.exists()` guard and never reaches the `connect()` leg — the gate
    # would then pass against a half-applied extent (resolve scoped, open not),
    # which is exactly the defect that shipped. Under the pin every slug
    # resolves to this one file, so creating it makes the open leg reachable
    # for all of them, matching the live worker shape.
    with kb.enumerating_boards():
        kb.connect(board="pinned-board").close()
        assert kb.kanban_db_path("alpha-board").exists()

    from hermes_cli import kanban_boards as kbo  # upstream moved _board_task_counts here

    def _slugs():
        return [b["slug"] for b in kb.list_boards(include_archived=False)]

    entry_points = {
        "kanban_db.list_boards": lambda: kb.list_boards(include_archived=False),
        "kanban_db.count_running_tasks_other_boards": (
            lambda: kbd.count_running_tasks_other_boards(board="pinned-board")
        ),
        "kanban_db.count_running_tasks_host": kb.count_running_tasks_host,
        "kanban.boards_list/_board_task_counts": (
            lambda: [kbo._board_task_counts(s) for s in _slugs()]
        ),
        "dashboard GET /boards/_board_counts": (
            lambda: [plugin_api._board_counts(s) for s in _slugs()]
        ),
        # The enrich loops themselves, driven end-to-end. These are the
        # body-spanning extents; a half-applied one (resolve scoped, open not)
        # shows up here as a refusal.
        "dashboard GET /boards (enrich loop)": (
            lambda: plugin_api.list_boards(include_archived=False)
        ),
    }
    offenders = {}
    for name, call in entry_points.items():
        kb._CHECKED_PIN_BOARD_CONTRADICTIONS.clear()
        try:
            call()
        except kb.KanbanPinDivergenceError as exc:
            offenders[name] = str(exc)
    assert offenders == {}, f"board enumerators tripping the pin guard: {offenders}"


def test_unscoped_sweep_refuses_on_the_FIRST_board_not_the_eightieth(
    _pin_contradiction_env,
):
    """A forgetful enumerator fails fast and identically at any scale.

    The previous design bounded WARNINGS with a per-call-site budget, and that
    budget was itself a fail-open surface: past the ceiling a genuine
    single-board misreading went silent. A refusal has no budget to exhaust —
    it stops at the first divergence, at 8 boards and at 80 alike.
    """
    def _boards_reached_before_refusal(n: int) -> int:
        kb._CHECKED_PIN_BOARD_CONTRADICTIONS.clear()
        reached = 0
        for i in range(n):
            try:
                kb.kanban_db_path(f"sweep{n}-board-{i}")  # no enumerating_boards()
            except kb.KanbanPinDivergenceError:
                break
            reached += 1
        return reached

    assert _boards_reached_before_refusal(8) == 0
    assert _boards_reached_before_refusal(80) == 0


def test_enumeration_cannot_exhaust_a_later_addressing_refusal(
    _pin_contradiction_env,
):
    """The refusal must not be spendable by prior enumeration.

    With a per-call-site WARNING budget, any per-board loop that forgot the
    extent burned the budget and the genuine single-board misreading the guard
    exists to surface went SILENT afterwards. A refusal has to survive an
    arbitrary amount of prior enumeration, scoped or not.
    """
    def _addressing_refuses(slug: str) -> bool:
        try:
            kb.kanban_db_path(slug)
        except kb.KanbanPinDivergenceError:
            return True
        return False

    # (a) a correctly SCOPED sweep of many boards must not spend anything.
    for i in range(40):
        with kb.enumerating_boards():
            kb.kanban_db_path(f"scoped-sweep-board-{i}")
    assert _addressing_refuses("addressed-after-scoped")

    # (b) repeated refusals from unscoped calls must not become permissive.
    for i in range(40):
        assert _addressing_refuses(f"noisy-sweep-board-{i}")
    assert _addressing_refuses("addressed-after-unscoped")


def test_enumerated_slug_survives_the_extent_exiting_and_a_thread_hop(
    _pin_contradiction_env,
):
    """The extent is scoped to a THREAD and a MOMENT; enumerated slugs are not.

    Round-1 review of this card found the notifier's board-scoped
    ``asyncio.to_thread`` offloads landing outside the extent. Reproducing it
    showed a second, wider axis the thread framing missed: the notifier's
    ``_collect()`` sweeps boards, stores ``{"board": slug}`` in a delivery dict
    and RETURNS — so the extent has already exited before the delivery leg
    addresses that slug, even single-threaded.

    Measured on the pre-fix commit, both refused; under a raising guard that is
    an outage on the notifier, not noise. Provenance therefore rides on the
    slug VALUE, which is the thing that actually travels.
    """
    collected = [
        meta["slug"] for meta in kb.enumerating_each(kb.list_boards(include_archived=False))
    ]
    assert collected, "fixture must expose at least the default board"
    # The extent is gone here. This is the notifier's delivery leg.
    assert kb._enumeration_depth() == 0

    for slug in collected:
        # (a) same thread, later in time.
        kb.kanban_db_path(board=slug)
        # (b) another thread entirely — no extent could have propagated.
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(kb.kanban_db_path, slug).result()
            # The nested internal re-resolve inside connect() too.
            pool.submit(lambda s=slug: kb.connect(board=s).close()).result()


def test_enumerated_provenance_does_not_weaken_the_addressing_refusal(
    _pin_contradiction_env,
):
    """The mark must exempt ENUMERATORS without disarming the guard.

    A slug that merely looks the same is still a caller naming a board, so it
    must refuse. In particular the mark must not survive serialization: a slug
    that round-trips through JSON comes back a plain ``str`` and re-arms the
    guard, which is the fail-CLOSED direction.
    """
    enumerated = [
        meta["slug"]
        for meta in kb.enumerating_each(kb.list_boards(include_archived=False))
    ]
    # An unmarked slug naming a different board than the pin: still refused.
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path(board="other-board")

    # Same VALUE as an enumerated slug, but stripped of provenance.
    for slug in enumerated:
        plain = json.loads(json.dumps(slug))
        assert not isinstance(plain, kb.EnumeratedBoardSlug)
        if kb.kanban_db_path(board=kb.enumerated_slug(slug)) == _pin_contradiction_env:
            # This slug genuinely agrees with the pin; it cannot demonstrate
            # the refusal either way. Skip rather than assert a false positive.
            continue
        with pytest.raises(kb.KanbanPinDivergenceError):
            kb.kanban_db_path(board=plain)


def test_the_discovery_FALLBACK_also_survives_the_refusal(_pin_contradiction_env):
    """``read_board_metadata`` is the fallback EVERY board sweep degrades to.

    Round-1 review asked for a sweep over every path that carries a board slug
    into resolution from outside the extent. The sweep turned up a shape the
    thread framing missed, and it is not an offload at all::

        try:
            boards = _kb.list_boards(include_archived=False)
        except Exception:
            boards = [_kb.read_board_metadata(_kb.DEFAULT_BOARD)]

    (``gateway/kanban_watchers.py`` x4, ``tui_gateway/server.py``,
    ``plugins/kanban/dashboard/plugin_api.py``.) That branch is evaluated
    BEFORE ``enumerating_each()`` gets a chance to stamp anything, so neither
    the extent nor the value-provenance mark covered it — and
    ``read_board_metadata`` documents "Never raises", which the refusal broke.
    It is also precisely the already-degraded path, where a second failure is
    least survivable.

    Measured under the pre-fix guard: REFUSED on both arms below.
    """
    # The bare fallback call itself.
    meta = kb.read_board_metadata(kb.DEFAULT_BOARD)
    assert meta["slug"] == kb.DEFAULT_BOARD
    assert meta["db_path"]

    # The fallback LIST driven through the sweep, exactly as the callers do.
    for board_meta in kb.enumerating_each([kb.read_board_metadata(kb.DEFAULT_BOARD)]):
        slug = board_meta.get("slug") or kb.DEFAULT_BOARD
        kb.kanban_db_path(slug)
        kb.connect(board=slug).close()

    # The guard is still armed for a caller that NAMES a board: reporting a
    # board's db_path is not permission to address it.
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path(board="other-board")


def test_collected_slugs_survive_an_asyncio_to_thread_offload(_pin_contradiction_env):
    """The notifier's real shape: collect in the loop, write from a worker thread.

    ``gateway/kanban_watchers.py`` offloads every board-scoped write through
    ``_to_thread_process_service`` -> ``asyncio.to_thread(Context().run, ...)``,
    which crosses BOTH a thread boundary and a fresh-``Context`` boundary
    (``_run_in_fresh_context`` deliberately drops the caller's ContextVars).
    Ten call sites do this. A ``threading.local()`` extent reaches none of
    them, and a ``ContextVar`` would not have survived the Context scrub
    either — which is why provenance rides on the slug VALUE.

    This is the cross-thread arm the round-1 review asked for; without it the
    enumerator gate is single-threaded and structurally cannot see this axis.
    """
    import asyncio
    import contextvars

    def _run_in_fresh_context(func, /, *args):
        # Verbatim shape of gateway/kanban_watchers.py::_run_in_fresh_context.
        return contextvars.Context().run(func, *args)

    def _collect():
        # The notifier's _collect(): sweep, stash slugs, RETURN (extent exits).
        return [
            {"board": m.get("slug") or kb.DEFAULT_BOARD}
            for m in kb.enumerating_each(kb.list_boards(include_archived=False))
        ]

    async def _tick():
        deliveries = await asyncio.to_thread(_collect)
        assert deliveries, "fixture must expose at least the default board"
        # The extent is gone by here — this is the delivery leg.
        assert kb._enumeration_depth() == 0
        for d in deliveries:
            slug = d["board"]
            # The write leg, offloaded exactly as the notifier offloads it.
            await asyncio.to_thread(_run_in_fresh_context, kb.kanban_db_path, slug)
            await asyncio.to_thread(
                _run_in_fresh_context, lambda s=slug: kb.connect(board=s).close()
            )

    asyncio.run(_tick())

    # Same offload, but a caller-NAMED slug: must still refuse. A thread hop
    # is not a way to launder provenance.
    async def _named():
        return await asyncio.to_thread(
            _run_in_fresh_context, kb.kanban_db_path, "other-board"
        )

    with pytest.raises(kb.KanbanPinDivergenceError):
        asyncio.run(_named())


def test_list_boards_stamps_at_the_SOURCE_for_consumers_that_skip_the_helper(
    _pin_contradiction_env,
):
    """``list_boards()`` must stamp its own entries, not rely on the iterator.

    Not every consumer goes through :func:`enumerating_each`. Two real ones
    take the list and index it directly::

        hermes_cli/kanban.py:2032                  all_boards = kb.list_boards(...)
        plugins/kanban/dashboard/plugin_api.py:2521 boards = kanban_db.list_boards(...)

    Those never enter the extent and never get stamped by the iterator, so the
    stamp has to happen at the SOURCE. Without this arm, removing the
    ``list_boards`` stamp is a surviving mutant: the ``enumerating_each`` tests
    all still pass because the helper re-stamps on the way past.
    """
    boards = kb.list_boards(include_archived=False)
    assert boards, "fixture must expose at least the default board"
    for meta in boards:
        assert isinstance(meta["slug"], kb.EnumeratedBoardSlug), (
            f"list_boards() returned an unstamped slug {meta['slug']!r}; a "
            f"consumer that skips enumerating_each() would refuse on it"
        )

    # Consumed raw, with no extent anywhere: must resolve and open.
    for meta in boards:
        kb.kanban_db_path(meta["slug"])
        kb.connect(board=meta["slug"]).close()

    # Still armed for a caller-named board.
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path(board="other-board")


def test_enumerating_each_scopes_the_whole_loop_body(_pin_contradiction_env):
    """The extent must cover the OPEN, not just the path resolve.

    Wrapping only ``kanban_db_path`` inside a per-board loop half-applies: the
    body then calls ``connect(board=slug)`` / ``count_notify_subs(board=slug)``,
    which re-resolve internally and land outside the extent. That is what the
    dispatcher tick shipped as. ``enumerating_each`` wraps the body, which
    cannot half-apply.
    """
    slugs = [f"body-board-{i}" for i in range(6)]

    def _sweep(iterator) -> int:
        """Return how many boards completed a resolve AND an open."""
        kb._CHECKED_PIN_BOARD_CONTRADICTIONS.clear()
        completed = 0
        for slug in iterator:
            # A resolve AND an open, the real per-board loop shape.
            kb.kanban_db_path(slug)
            kbn.count_notify_subs(board=slug)
            completed += 1
        return completed

    # control: unscoped really does refuse.
    with pytest.raises(kb.KanbanPinDivergenceError):
        _sweep(iter(slugs))
    assert _sweep(kb.enumerating_each(slugs)) == len(slugs)

    # `break` must not leak the extent past the loop.
    for slug in kb.enumerating_each(slugs):
        break
    assert kb._enumeration_depth() == 0

    # Nor must an exception raised from the body.
    with pytest.raises(RuntimeError):
        for slug in kb.enumerating_each(slugs):
            raise RuntimeError("body blew up")
    assert kb._enumeration_depth() == 0


def test_enumerating_boards_extent_is_thread_local(_pin_contradiction_env):
    """One thread's sweep must not silence another thread's real contradiction.

    The dispatcher ticks boards in parallel through ``asyncio.to_thread``
    (``_tick_once_for_board``), so a module-global suppression counter would let
    a sweep on one thread hide a genuine single-board misreading on another —
    the exact silence this card exists to remove, reintroduced by the fix.
    """
    import threading

    seen = {}
    started = threading.Event()
    release = threading.Event()

    def _holder():
        with kb.enumerating_boards():
            seen["inside_holder"] = kb._enumeration_depth()
            started.set()
            release.wait(timeout=5)

    t = threading.Thread(target=_holder)
    t.start()
    assert started.wait(timeout=5)
    try:
        # The other thread is mid-enumeration; this thread must be unaffected.
        seen["other_thread"] = kb._enumeration_depth()
    finally:
        release.set()
        t.join(timeout=5)

    assert seen["inside_holder"] == 1
    assert seen["other_thread"] == 0


def test_enumerating_boards_is_reentrant_and_restores_depth(_pin_contradiction_env):
    """Nested extents must not leak depth, or the guard silently dies.

    ``list_boards()`` opens an extent and enumerators wrap it in their own, so
    nesting is the normal case. A depth that failed to unwind would leave the
    whole process permanently silent.
    """
    assert kb._enumeration_depth() == 0
    with kb.enumerating_boards():
        assert kb._enumeration_depth() == 1
        with kb.enumerating_boards():
            assert kb._enumeration_depth() == 2
        assert kb._enumeration_depth() == 1
    assert kb._enumeration_depth() == 0

    # And it unwinds through an exception.
    import contextlib

    with contextlib.suppress(RuntimeError):
        with kb.enumerating_boards():
            raise RuntimeError("boom")
    assert kb._enumeration_depth() == 0


def test_dispatcher_worker_pin_handoff_still_wins_when_the_board_AGREES(
    _pin_contradiction_env,
):
    """The dispatcher→worker handoff must keep working under the refusal.

    ``_default_spawn`` injects ``HERMES_KANBAN_DB`` so a worker that re-resolves
    kanban paths (e.g. under a profile-rewritten HERMES_HOME) still converges on
    the DB the dispatcher claimed its task from. That handoff is the reason the
    pin outranks everything, and it is untouched here: the worker's own board
    argument AGREES with the pin, so nothing diverges and the pin resolves —
    including through ``connect()``, which is what a worker's board-scoped reads
    actually go through.

    Asking for a DIFFERENT board is the divergence, and that now refuses rather
    than silently handing back the pinned board.
    """
    pinned = _pin_contradiction_env
    assert kb.kanban_db_path("pinned-board") == pinned
    kb.init_db()
    with kb.connect(board="pinned-board") as conn:
        task_id = kb.create_task(conn, title="handoff card", assignee="alice")
    assert pinned.exists()
    # And the card is readable back through the pin with no board arg at all.
    with kb.connect() as conn:
        assert kb.get_task(conn, task_id) is not None
    # The divergent ask refuses instead of quietly returning `pinned`.
    with pytest.raises(kb.KanbanPinDivergenceError):
        kb.kanban_db_path("other-board")
    assert not (kb.board_dir("other-board") / "kanban.db").exists()


# ---------------------------------------------------------------------------
# Comments / events / worker context
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Respawn guard (check_respawn_guard + dispatch_once integration)
# ---------------------------------------------------------------------------


def test_dispatch_respawn_guard_allows_merged_pr(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    """A merged PR removes duplicate-PR risk, so the ready task must spawn."""
    monkeypatch.setattr(
        kb, "_query_github_pr_state", lambda repo, number: "MERGED", raising=False,
    )

    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="post-merge work", assignee="alice")
        kb.add_comment(
            conn, task_id, "worker",
            "PR https://github.com/Kyzcreig/hermes-agent/pull/321 merged; continue",
        )
        result = kbd.dispatch_once(conn, dry_run=True)

    assert [item[0] for item in result.spawned] == [task_id]
    assert result.respawn_guarded == []


def test_parse_github_pr_url_accepts_canonical_and_rejects_non_github():
    assert kb._parse_github_pr_url(
        "https://github.com/Kyzcreig/hermes-agent/pull/321),"
    ) == ("Kyzcreig/hermes-agent", 321)
    assert kb._parse_github_pr_url(
        "https://gitlab.com/Kyzcreig/hermes-agent/pull/321"
    ) is None
    assert kb._parse_github_pr_url(
        "https://github.com/Kyzcreig/hermes-agent/pull/not-a-number"
    ) is None


def test_parse_github_pr_url_survives_json_embedded_quotes():
    """A PR URL inside a JSON handback must still parse.

    Workers post structured handbacks like ``"pr": "https://.../pull/3",`` and
    the guard's URL regex captures the trailing ``",``. Before 2026-08-07 the
    parser stripped ``.,;:!?)]}>`` but NOT quotes, so the URL returned None —
    and ``check_respawn_guard`` treats unparseable as "assume open", which
    fail-closed to ``active_pr`` permanently even after the PR had merged. A
    real task sat undispatchable across repeated dispatch ticks because of it.
    """
    expected = ("Kyzcreig/ace-media-homelab", 3)
    # exactly what the URL regex captures out of a JSON line
    assert kb._parse_github_pr_url(
        'https://github.com/Kyzcreig/ace-media-homelab/pull/3",'
    ) == expected
    # and the single-quoted / plain-quoted variants
    assert kb._parse_github_pr_url(
        "https://github.com/Kyzcreig/ace-media-homelab/pull/3'"
    ) == expected
    assert kb._parse_github_pr_url(
        'https://github.com/Kyzcreig/ace-media-homelab/pull/3"'
    ) == expected
    # a genuinely malformed URL must STILL be rejected (the guard's
    # fail-closed behavior is correct when it cannot identify the PR)
    assert kb._parse_github_pr_url(
        'https://github.com/Kyzcreig/ace-media-homelab/pull/"'
    ) is None


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"state": "OPEN", "mergedAt": None}, "OPEN"),
        ({"state": "CLOSED", "mergedAt": None}, "CLOSED"),
        ({"state": "CLOSED", "mergedAt": "2026-07-14T12:00:00Z"}, "MERGED"),
        ({"state": "UNKNOWN", "mergedAt": None}, None),
    ],
)
def test_query_github_pr_state_normalizes_gh_payload(monkeypatch, payload, expected):
    monkeypatch.setattr(
        kb.subprocess,
        "run",
        lambda *args, **kwargs: types.SimpleNamespace(
            returncode=0, stdout=json.dumps(payload),
        ),
    )
    assert kb._query_github_pr_state("Kyzcreig/hermes-agent", 321) == expected


def test_query_github_pr_state_rejects_non_object_json(monkeypatch):
    monkeypatch.setattr(
        kb.subprocess,
        "run",
        lambda *args, **kwargs: types.SimpleNamespace(returncode=0, stdout="[]"),
    )
    assert kb._query_github_pr_state("Kyzcreig/hermes-agent", 321) is None


def test_pr_state_resolver_caches_and_caps_queries(monkeypatch):
    calls = []

    def fake_query(repo, number):
        calls.append((repo, number))
        return "CLOSED"

    monkeypatch.setattr(kb, "_query_github_pr_state", fake_query)
    resolver = kb._PrStateResolver(max_queries=2)

    assert resolver.resolve("Owner/Repo", 1) == "CLOSED"
    assert resolver.resolve("owner/repo", 1) == "CLOSED"
    assert resolver.resolve("Owner/Repo", 2) == "CLOSED"
    assert resolver.resolve("Owner/Repo", 3) is None
    assert calls == [("Owner/Repo", 1), ("Owner/Repo", 2)]


def test_pr_state_resolver_only_persists_terminal_states_across_ticks(monkeypatch):
    calls = []
    states = {1: "MERGED", 2: "CLOSED", 3: "OPEN", 4: None}

    def fake_query(repo, number):
        calls.append((repo, number))
        return states[number]

    monkeypatch.setattr(kb, "_query_github_pr_state", fake_query)
    terminal_cache = {}
    first_tick = kb._PrStateResolver(terminal_cache=terminal_cache)

    for number in states:
        assert first_tick.resolve("Owner/Repo", number) == states[number]

    assert terminal_cache == {
        ("owner/repo", 1): "MERGED",
        ("owner/repo", 2): "CLOSED",
    }

    second_tick = kb._PrStateResolver(terminal_cache=terminal_cache)
    for number in states:
        assert second_tick.resolve("Owner/Repo", number) == states[number]

    assert calls == [
        ("Owner/Repo", 1),
        ("Owner/Repo", 2),
        ("Owner/Repo", 3),
        ("Owner/Repo", 4),
        ("Owner/Repo", 3),
        ("Owner/Repo", 4),
    ]


def test_pr_state_resolver_bounds_shared_terminal_cache(monkeypatch):
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda _repo, _number: "MERGED")
    terminal_cache = {}
    resolver = kb._PrStateResolver(
        terminal_cache=terminal_cache,
        terminal_cache_limit=2,
    )

    assert resolver.resolve("Owner/Repo", 1) == "MERGED"
    assert resolver.resolve("Owner/Repo", 2) == "MERGED"
    assert resolver.resolve("Owner/Repo", 1) == "MERGED"
    assert resolver.resolve("Owner/Repo", 3) == "MERGED"

    assert terminal_cache == {
        ("owner/repo", 1): "MERGED",
        ("owner/repo", 3): "MERGED",
    }


def test_pr_state_resolver_default_terminal_cache_is_isolated(monkeypatch):
    calls = []

    def fake_query(repo, number):
        calls.append((repo, number))
        return "MERGED"

    monkeypatch.setattr(kb, "_query_github_pr_state", fake_query)

    assert kb._PrStateResolver().resolve("Owner/Repo", 1) == "MERGED"
    assert kb._PrStateResolver().resolve("Owner/Repo", 1) == "MERGED"
    assert calls == [("Owner/Repo", 1), ("Owner/Repo", 1)]


def test_pr_state_resolver_logs_query_budget_exhaustion(caplog):
    resolver = kb._PrStateResolver(max_queries=0)

    with caplog.at_level("DEBUG", logger=kb.__name__):
        assert resolver.resolve("Owner/Repo", 99) is None

    assert "PR-state query budget exhausted" in caplog.text
    assert "owner/repo#99" in caplog.text


@pytest.mark.parametrize("failed_state", ["OPEN", None])
def test_respawn_guard_requires_all_recent_prs_closed(
    kanban_home, monkeypatch, failed_state
):
    states = {1: "MERGED", 2: failed_state}
    monkeypatch.setattr(
        kb, "_query_github_pr_state", lambda repo, number: states[number],
    )
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="two PRs", assignee="alice")
        kb.add_comment(
            conn,
            task_id,
            "worker",
            "PRs https://github.com/o/r/pull/1 and https://github.com/o/r/pull/2",
        )
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


@pytest.mark.parametrize("requeue_delay", [0, 1], ids=["same-second", "later"])
def test_respawn_guard_allows_open_pr_after_changes_requested(
    kanban_home, monkeypatch, requeue_delay
):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="PR needs rework", assignee="alice")
        worker = kb.claim_task(conn, task_id)
        assert worker is not None
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")
        assert kb.request_review(
            conn, task_id, reviewer="reviewer", expected_run_id=worker.current_run_id,
        )
        review = kb.claim_review_task(conn, task_id)
        assert review is not None

        now += requeue_delay
        from tests.kanban_review_helpers import covered_request_changes
        assert covered_request_changes(
            conn, task_id, reason="Fix the edge case",
            expected_run_id=review.current_run_id,
        ) == (True, "alice")
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "ready"
        assert kbd.check_respawn_guard(conn, task_id) is None


@pytest.mark.parametrize("requeue_delay", [0, 1], ids=["same-second", "later"])
def test_respawn_guard_allows_open_pr_after_unblock(
    kanban_home, monkeypatch, requeue_delay
):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="PR awaits decision", assignee="alice")
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")
        assert kb.block_task(conn, task_id, kind="needs_input", reason="Choose fix")

        now += requeue_delay
        assert kb.unblock_task(conn, task_id)
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "ready"
        # A newer non-PR comment must not move the requeue cutoff forward.
        now += 1
        kb.add_comment(conn, task_id, "operator", "Proceed with the agreed fix")
        assert kbd.check_respawn_guard(conn, task_id) is None


def test_respawn_guard_still_defers_open_pr_without_requeue(kanban_home, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="PR already open", assignee="alice")
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "ready"
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


def test_respawn_guard_still_defers_open_pr_after_automatic_reclaim(
    kanban_home, monkeypatch
):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="Worker died after PR", assignee="alice")
        worker = kb.claim_task(conn, task_id)
        assert worker is not None and worker.worker_pid is None
        assert worker.claim_expires is not None
        kbd._set_worker_pid(conn, task_id, 999999)  # worker has exited
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")

        def absent_process(_pid, _sig):
            raise ProcessLookupError

        now = worker.claim_expires + 1
        assert kb.release_stale_claims(conn, signal_fn=absent_process) == 1
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "ready"
        reclaimed = next(e for e in kb.list_events(conn, task_id) if e.kind == "reclaimed")
        assert reclaimed.payload is not None
        assert not reclaimed.payload.get("manual")
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


def test_respawn_guard_allows_open_pr_after_manual_reclaim(kanban_home, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="Operator requests retry", assignee="alice")
        worker = kb.claim_task(conn, task_id)
        assert worker is not None and worker.worker_pid is None
        assert worker.claim_expires is not None
        kbd._set_worker_pid(conn, task_id, 999999)  # worker has exited
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")

        def absent_process(_pid, _sig):
            raise ProcessLookupError

        now = worker.claim_expires + 1
        assert kb.reclaim_task(conn, task_id, reason="Amend the existing PR", signal_fn=absent_process)
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "ready"
        reclaimed = next(e for e in kb.list_events(conn, task_id) if e.kind == "reclaimed")
        assert reclaimed.payload is not None
        assert reclaimed.payload["manual"] is True
        assert kbd.check_respawn_guard(conn, task_id) is None


def test_respawn_guard_ignores_status_after_pr_comment(kanban_home, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        parent_id = kb.create_task(conn, title="Dependency", assignee="alice")
        assert kb.complete_task(conn, parent_id, summary="done")
        task_id = kb.create_task(
            conn, title="PR on invalidated premise", assignee="alice", parents=[parent_id],
        )
        assert kb.claim_task(conn, task_id) is not None
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")

        now += 1
        assert kb.reopen_task(
            conn, parent_id, actor="operator", reason="Retract dependency",
        ) == (True, None)
        # Creation emits 'created', not 'status'. Use the production status
        # emitter: automatic descendant invalidation is not a fix-round request.
        kb.invalidate_descendants_for_parent_reopen(conn, parent_id, author="operator")
        status = next(e for e in kb.list_events(conn, task_id) if e.kind == "status")
        assert status.payload is not None
        assert status.payload["reason"] == "ancestor_reopened"
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


@pytest.mark.parametrize("promotion_delay", [0, 1], ids=["same-second", "later"])
def test_respawn_guard_still_defers_open_pr_after_dependency_promotion(
    kanban_home, monkeypatch, promotion_delay
):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        parent_id = kb.create_task(conn, title="Dependency", assignee="alice")
        assert kb.complete_task(conn, parent_id, summary="done")
        task_id = kb.create_task(
            conn, title="PR awaiting dependency", assignee="alice", parents=[parent_id],
        )
        worker = kb.claim_task(conn, task_id)
        assert worker is not None and worker.worker_pid is None
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")
        pr_at = now

        now += promotion_delay
        assert kb.reopen_task(
            conn, parent_id, actor="operator", reason="Retract dependency",
        ) == (True, None)
        kb.invalidate_descendants_for_parent_reopen(conn, parent_id, author="operator")
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "todo"
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"

        # Parent completion calls recompute_ready, just like a dispatch tick.
        # This automatic promotion is not a request to amend the child's PR.
        assert kb.complete_task(conn, parent_id, summary="done")
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "ready"
        promoted = next(e for e in kb.list_events(conn, task_id) if e.kind == "promoted")
        assert promoted.created_at >= pr_at
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


def test_respawn_guard_ignores_requeue_older_than_pr_comment(kanban_home, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="New PR after unblock", assignee="alice")
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/1")
        assert kb.block_task(conn, task_id, kind="needs_input", reason="Choose fix")
        now += 1
        assert kb.unblock_task(conn, task_id)
        now += 1
        # The requeue is newer than the first PR, but older than the newest PR.
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/2")
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "ready"
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


def test_respawn_guard_clears_when_all_recent_prs_closed(kanban_home, monkeypatch):
    monkeypatch.setattr(
        kb,
        "_query_github_pr_state",
        lambda repo, number: "MERGED" if number == 1 else "CLOSED",
    )
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="two done PRs", assignee="alice")
        kb.add_comment(
            conn,
            task_id,
            "worker",
            "PRs https://github.com/o/r/pull/1 and https://github.com/o/r/pull/2",
        )
        assert kbd.check_respawn_guard(conn, task_id) is None


def test_respawn_guard_deduplicates_repeated_pr_urls(kanban_home, monkeypatch):
    calls = []
    resolver = kb._PrStateResolver()
    monkeypatch.setattr(
        resolver,
        "resolve",
        lambda repo, number: calls.append((repo, number)) or "CLOSED",
    )

    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="quoted merged PR", assignee="alice")
        for author in ("worker", "orchestrator"):
            kb.add_comment(
                conn,
                task_id,
                author,
                "Continue after https://github.com/o/r/pull/1",
            )
        assert kbd.check_respawn_guard(
            conn,
            task_id,
            pr_state_resolver=resolver,
        ) is None

    assert calls == [("o/r", 1)]


def test_dispatch_pr_query_budget_is_shared_across_tick(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    calls = []

    def closed(repo, number):
        calls.append((repo, number))
        return "CLOSED"

    monkeypatch.setattr(kb, "_query_github_pr_state", closed)
    with kb.connect() as conn:
        task_ids = []
        for number in range(1, 7):
            task_id = kb.create_task(conn, title=f"task {number}", assignee="alice")
            kb.add_comment(
                conn, task_id, "worker", f"https://github.com/o/r/pull/{number}",
            )
            task_ids.append(task_id)
        first_tick = kbd.dispatch_once(conn, dry_run=True)
        second_tick = kbd.dispatch_once(conn, dry_run=True)

    assert [item[0] for item in first_tick.spawned] == task_ids[:5]
    assert first_tick.respawn_guarded == [(task_ids[5], "active_pr")]
    assert [item[0] for item in second_tick.spawned] == task_ids
    assert second_tick.respawn_guarded == []
    assert calls == [("o/r", number) for number in range(1, 7)]


def test_dispatch_pr_query_budget_rotates_past_persistent_open_prefix(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    calls = []

    def state(repo, number):
        calls.append((repo, number))
        return "MERGED" if number == 11 else "OPEN"

    monkeypatch.setattr(kb, "_query_github_pr_state", state)
    with kb.connect() as conn:
        task_ids = []
        for number in range(1, 12):
            task_id = kb.create_task(conn, title=f"task {number}", assignee="alice")
            kb.add_comment(
                conn, task_id, "worker", f"https://github.com/o/r/pull/{number}",
            )
            task_ids.append(task_id)

        first_tick = kbd.dispatch_once(conn, dry_run=True)
        second_tick = kbd.dispatch_once(conn, dry_run=True)
        third_tick = kbd.dispatch_once(conn, dry_run=True)
        fourth_tick = kbd.dispatch_once(conn, dry_run=True)

    assert first_tick.spawned == []
    assert second_tick.spawned == []
    assert [item[0] for item in third_tick.spawned] == [task_ids[10]]
    assert [item[0] for item in fourth_tick.spawned] == [task_ids[10]]
    assert calls == (
        [("o/r", number) for number in range(1, 12)]
        + [("o/r", number) for number in range(1, 6)]
    )


def test_dispatch_idle_tick_preserves_pr_query_cycle(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    calls = []

    def opened(repo, number):
        calls.append((repo, number))
        return "OPEN"

    monkeypatch.setattr(kb, "_query_github_pr_state", opened)
    with kb.connect() as conn:
        task_ids = []
        for number in range(1, 12):
            task_id = kb.create_task(conn, title=f"task {number}", assignee="alice")
            kb.add_comment(
                conn, task_id, "worker", f"https://github.com/o/r/pull/{number}",
            )
            task_ids.append(task_id)

        kbd.dispatch_once(conn, dry_run=True)
        # An IDLE tick = nothing for the dispatcher to scan. A bare
        # status='running' no longer produces that: upstream's reconciliation
        # pass requeues a 'running' row that has no valid claim (dead/gone
        # worker) straight back to 'ready', so the tick scanned the queue and
        # burned rotation budget. Claim the rows the way a live worker does
        # (unexpired claim + this process's pid) so the reconciler leaves them
        # running and the tick is genuinely idle. (parity merge 2026-08-29)
        conn.execute(
            "UPDATE tasks SET status = 'running', claim_lock = ?, "
            "claim_expires = ?, worker_pid = ?",
            ("idle-tick-probe:1", int(time.time()) + 3600, os.getpid()),
        )
        kbd.dispatch_once(conn, dry_run=True)
        conn.execute(
            "UPDATE tasks SET status = 'ready', claim_lock = NULL, "
            "claim_expires = NULL, worker_pid = NULL"
        )
        kbd.dispatch_once(conn, dry_run=True)

    assert calls == [("o/r", number) for number in range(1, 11)]


def test_pr_state_resolver_idle_tick_does_not_invalidate_persistent_cache():
    key: tuple[str, int] = ("o/r", 1)
    nonterminal_cache: dict[tuple[str, int], str | None] = {key: "OPEN"}
    cycle_skip: set[tuple[str, int]] = {key}

    resolver = kb._PrStateResolver(
        nonterminal_cache=nonterminal_cache,
        cycle_skip=cycle_skip,
    )
    resolver.finish_tick(scan_complete=True)

    assert nonterminal_cache == {key: "OPEN"}
    assert cycle_skip == {key}


def test_pr_state_resolver_real_scan_retains_unseen_persistent_entries(monkeypatch):
    seen_key = ("o/r", 1)
    unseen_key = ("o/r", 2)
    nonterminal_cache = {seen_key: "OPEN", unseen_key: "OPEN"}
    cycle_skip = {seen_key, unseen_key}
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda _repo, _number: "OPEN")

    resolver = kb._PrStateResolver(
        nonterminal_cache=nonterminal_cache,
        cycle_skip=cycle_skip,
    )
    assert resolver.resolve(*seen_key) == "OPEN"
    resolver.finish_tick(scan_complete=True)

    assert nonterminal_cache == {seen_key: "OPEN", unseen_key: "OPEN"}


def test_pr_state_resolver_bounds_nonterminal_cache(monkeypatch):
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda _repo, _number: "OPEN")
    nonterminal_cache = {}
    cycle_skip = set()
    resolver = kb._PrStateResolver(
        nonterminal_cache=nonterminal_cache,
        nonterminal_cache_limit=2,
        cycle_skip=cycle_skip,
    )

    for number in range(1, 4):
        assert resolver.resolve("o/r", number) == "OPEN"

    assert nonterminal_cache == {("o/r", 2): "OPEN", ("o/r", 3): "OPEN"}


def test_dispatch_evicts_board_pr_state_not_seen_within_retention(monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(kb.time, "time", lambda: now)
    stale_key = "/tmp/stale/kanban.db"
    fresh_key = "/tmp/fresh/kanban.db"

    kb._pr_state_caches_for_board(stale_key)
    now += kb._RESPAWN_GUARD_PR_BOARD_CACHE_RETENTION_SECONDS + 1
    kb._pr_state_caches_for_board(fresh_key)

    assert stale_key not in kb._PR_NONTERMINAL_STATE_CACHES
    assert stale_key not in kb._PR_QUERY_CYCLE_SKIPS
    assert stale_key not in kb._PR_BOARD_CACHE_LAST_SEEN
    assert fresh_key in kb._PR_BOARD_CACHE_LAST_SEEN


def test_dispatch_does_not_restore_expired_spilled_board_state(tmp_path, monkeypatch):
    now = 1_000_000.0
    monkeypatch.setattr(kb.time, "time", lambda: now)
    cache_key = str(tmp_path / "kanban.db")
    swap_path = kb._pr_state_swap_path(cache_key)
    swap_path.write_text(
        '{"nonterminal":[["o/r",1,"OPEN"]],"cycle_skip":[["o/r",1]]}',
        encoding="utf-8",
    )
    os.utime(
        swap_path,
        (now - kb._RESPAWN_GUARD_PR_BOARD_CACHE_RETENTION_SECONDS - 1,) * 2,
    )

    nonterminal_cache, cycle_skip = kb._pr_state_caches_for_board(cache_key)

    assert nonterminal_cache == {}
    assert cycle_skip == set()
    assert not swap_path.exists()


def test_dispatch_bounds_pr_state_caches_across_many_boards(kanban_home):
    cache_limit = kb._RESPAWN_GUARD_PR_BOARD_CACHE_LIMIT

    with kb.connect() as conn:
        for index in range(cache_limit):
            kbd.dispatch_once(conn, board=f"ephemeral-{index}", dry_run=True)
        kbd.dispatch_once(conn, board="ephemeral-0", dry_run=True)
        kbd.dispatch_once(conn, board=f"ephemeral-{cache_limit}", dry_run=True)

    first_board_key = str(kb.kanban_db_path("ephemeral-0"))
    second_board_key = str(kb.kanban_db_path("ephemeral-1"))
    last_board_key = str(kb.kanban_db_path(f"ephemeral-{cache_limit}"))
    assert len(kb._PR_NONTERMINAL_STATE_CACHES) == cache_limit
    assert len(kb._PR_QUERY_CYCLE_SKIPS) == cache_limit
    assert first_board_key in kb._PR_NONTERMINAL_STATE_CACHES
    assert first_board_key in kb._PR_QUERY_CYCLE_SKIPS
    assert second_board_key not in kb._PR_NONTERMINAL_STATE_CACHES
    assert second_board_key not in kb._PR_QUERY_CYCLE_SKIPS
    assert last_board_key in kb._PR_NONTERMINAL_STATE_CACHES
    assert last_board_key in kb._PR_QUERY_CYCLE_SKIPS


def test_dispatch_board_cache_eviction_preserves_pr_query_cycle(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    calls = []

    def state(repo, number):
        calls.append((repo, number))
        return "MERGED" if number == 6 else "OPEN"

    monkeypatch.setattr(kb, "_query_github_pr_state", state)
    board = "active-under-cache-pressure"
    kb.create_board(board)
    with kb.connect(board=board) as conn:
        task_ids = []
        for number in range(1, 7):
            task_id = kb.create_task(conn, title=f"task {number}", assignee="alice")
            kb.add_comment(
                conn, task_id, "worker", f"https://github.com/o/r/pull/{number}",
            )
            task_ids.append(task_id)
        first_tick = kbd.dispatch_once(conn, board=board, dry_run=True)

    assert first_tick.spawned == []
    assert calls == [("o/r", number) for number in range(1, 6)]

    with kb.connect() as conn:
        for index in range(kb._RESPAWN_GUARD_PR_BOARD_CACHE_LIMIT):
            kbd.dispatch_once(conn, board=f"pressure-{index}", dry_run=True)

    board_key = str(kb.kanban_db_path(board))
    assert board_key not in kb._PR_NONTERMINAL_STATE_CACHES
    assert board_key not in kb._PR_QUERY_CYCLE_SKIPS

    with kb.connect(board=board) as conn:
        second_tick = kbd.dispatch_once(conn, board=board, dry_run=True)

    assert [item[0] for item in second_tick.spawned] == [task_ids[5]]
    assert calls == [("o/r", number) for number in range(1, 7)]


def test_remove_board_deletes_spilled_pr_query_state(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    board = "retired-after-cache-spill"
    kb.create_board(board)
    with kb.connect(board=board) as conn:
        task_id = kb.create_task(conn, title="task", assignee="alice")
        kb.add_comment(
            conn, task_id, "worker", "https://github.com/o/r/pull/1",
        )
        kbd.dispatch_once(conn, board=board, dry_run=True)

    with kb.connect() as conn:
        for index in range(kb._RESPAWN_GUARD_PR_BOARD_CACHE_LIMIT):
            kbd.dispatch_once(conn, board=f"retire-pressure-{index}", dry_run=True)

    cache_key = str(kb.kanban_db_path(board))
    swap_name = kb._pr_state_swap_path(cache_key).name
    assert kb._pr_state_swap_path(cache_key).exists()

    result = kb.remove_board(board, archive=True)

    assert not (Path(result["new_path"]) / swap_name).exists()


def test_dispatch_pr_query_cache_is_shared_across_tasks(
    kanban_home, all_assignees_spawnable, monkeypatch
):
    calls = []

    def closed(repo, number):
        calls.append((repo, number))
        return "CLOSED"

    monkeypatch.setattr(kb, "_query_github_pr_state", closed)
    with kb.connect() as conn:
        for title in ("first", "second"):
            task_id = kb.create_task(conn, title=title, assignee="alice")
            kb.add_comment(
                conn, task_id, "worker", "https://github.com/o/r/pull/1",
            )
        result = kbd.dispatch_once(conn, dry_run=True)

    assert calls == [("o/r", 1)]
    assert len(result.spawned) == 2


# ---------------------------------------------------------------------------
# Workspace resolution
# ---------------------------------------------------------------------------


def test_worktree_workspace_explicit_target_materializes_linked_worktree(kanban_home, tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    target = repo / ".worktrees" / "custom-task"
    branch = "wt/custom-task"
    with kbc.connect() as conn:
        t = kb.create_task(
            conn,
            title="ship",
            workspace_kind="worktree",
            workspace_path=str(target),
            branch_name=branch,
        )
        task = kb.get_task(conn, t)
        assert task is not None
        ws = kbw.resolve_workspace(task)

    assert ws == target
    assert ws.exists()
    repo_common = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    ws_common = subprocess.run(
        ["git", "-C", str(ws), "rev-parse", "--path-format=absolute", "--git-common-dir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert ws_common == repo_common
    listed = subprocess.run(
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert f"worktree {target}" in listed
    assert f"branch refs/heads/{branch}" in listed


# ---------------------------------------------------------------------------
# Scratch cleanup containment (#28818)
# ---------------------------------------------------------------------------


def test_complete_task_persists_scratch_artifacts_before_cleanup(kanban_home):
    """Completion artifacts from scratch workspaces survive workspace cleanup."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="render chart")
        task = kb.get_task(conn, t)
        ws = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "chart.png"
        artifact.write_bytes(b"png-bytes")

        assert kb.complete_task(
            conn,
            t,
            result="ok",
            metadata={"artifacts": [str(artifact)]},
        )

        completed = [e for e in kb.list_events(conn, t) if e.kind == "completed"][-1]
        persisted = Path(completed.payload["artifacts"][0])
        run = kb.latest_run(conn, t)

    assert not ws.exists(), "scratch workspace should still be cleaned up"
    assert persisted.exists(), "artifact copy should survive scratch cleanup"
    assert persisted.parent == kb.task_attachments_dir(t)
    assert persisted.name == "chart.png"
    assert persisted.read_bytes() == b"png-bytes"
    assert str(persisted) != str(artifact)
    assert run is not None
    assert run.metadata["artifacts"] == [str(persisted)]
    with kbc.connect() as conn:
        attachments = kb.list_attachments(conn, t)
    assert [(a.filename, a.stored_path) for a in attachments] == [
        ("chart.png", str(persisted.resolve()))
    ]


def test_review_bound_handoff_preserves_declared_artifacts(kanban_home):
    """A review-bound card's declared files must outlive the reviewer's
    completion — that completion is what cleans the scratch workspace up."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="review bound")
        task = kb.get_task(conn, t)
        ws = kbw.resolve_workspace(task)
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "evidence.json"
        artifact.write_bytes(b'{"ok": true}')
        kb.claim_task(conn, t)
        run_id = kb.get_task(conn, t).current_run_id
        assert run_id is not None
        assert kb.request_review(
            conn, t, summary="ready for review",
            metadata={"artifacts": [str(artifact)]}, expected_run_id=run_id)
        handoff = [e for e in kb.list_events(conn, t) if e.kind == "review_requested"][-1]
        assert kb.complete_task(conn, t, summary="approved")
        attachments = kb.list_attachments(conn, t)
    persisted = Path(handoff.payload["artifacts"][0])
    assert not ws.exists(), "scratch workspace should still be cleaned up"
    assert persisted.exists(), "staged copy must survive scratch cleanup"
    assert persisted.parent == kb.task_attachments_dir(t)
    assert persisted.read_bytes() == b'{"ok": true}'
    assert [(a.filename, a.stored_path) for a in attachments] == [
        ("evidence.json", str(persisted.resolve()))
    ]


def test_request_review_rollback_discards_staged_copies(kanban_home):
    """A failure after staging rolls the txn back; the copied file must go
    too, or the retry stages ``evidence_1.json`` next to an orphan."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="review rollback")
        ws = kbw.resolve_workspace(kb.get_task(conn, t))
        kbw.set_workspace_path(conn, t, ws)
        artifact = ws / "evidence.json"
        artifact.write_bytes(b"{}")
        kb.claim_task(conn, t)
        run_id = kb.get_task(conn, t).current_run_id
        kwargs = dict(summary="ready", metadata={"artifacts": [str(artifact)]}, expected_run_id=run_id)

        def _boom(*_a, **_k):
            raise RuntimeError("run bookkeeping failed")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(kb, "_end_or_synthesize_run", _boom)
            with pytest.raises(RuntimeError):
                kb.request_review(conn, t, **kwargs)
        attachment_dir = kb.task_attachments_dir(t)
        assert kb.get_task(conn, t).status == "running"
        assert not attachment_dir.exists() or not any(attachment_dir.iterdir())
        assert kb.request_review(conn, t, **kwargs)
        assert [a.filename for a in kb.list_attachments(conn, t)] == ["evidence.json"]
        assert sorted(p.name for p in attachment_dir.iterdir()) == ["evidence.json"]


# ---------------------------------------------------------------------------
# Deferred scratch cleanup for parent/child handoff (#33774)
# ---------------------------------------------------------------------------


def test_dir_child_completion_unblocks_deferred_scratch_parent(kanban_home, tmp_path):
    """A non-scratch ('dir') child completing must still sweep its scratch parent.

    Regression for the gap where ``_cleanup_workspace`` returned early for a
    non-scratch task and never ran the parent sweep — leaking the parent's
    deferred scratch dir forever.
    """
    child_dir = tmp_path / "persistent-child"
    child_dir.mkdir()
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="scratch parent")
        child = kb.create_task(
            conn, title="dir child", workspace_kind="dir",
            workspace_path=str(child_dir),
        )
        kb.link_tasks(conn, parent, child)
        p_task = kb.get_task(conn, parent)
        parent_ws = kbw.resolve_workspace(p_task)
        kbw.set_workspace_path(conn, parent, parent_ws)

        kb.complete_task(conn, parent, result="handoff")
        assert parent_ws.exists(), "deferred while dir child active"

        kb.complete_task(conn, child, result="built")

    assert not parent_ws.exists(), (
        "A 'dir' child completing must trigger the parent scratch sweep"
    )
    assert child_dir.exists(), "Non-scratch 'dir' child workspace is never deleted"


def test_is_managed_scratch_path_rejects_kanban_metadata_subtrees(kanban_home):
    """Hermes' own DB/metadata/log subtrees under ``<kanban_home>/kanban`` are NOT managed.

    Regression guard for the Copilot finding on #28819: a scratch task whose
    ``workspace_path`` was mis-set to the kanban home, the logs dir, or a
    board's metadata dir (i.e. the board root itself, not its ``workspaces/``
    child) must be refused. Without this, the containment check would happily
    ``shutil.rmtree`` Hermes' DB/metadata/logs on task completion.
    """
    kanban_root = kanban_home / "kanban"
    kanban_root.mkdir(parents=True, exist_ok=True)
    assert not kb._is_managed_scratch_path(kanban_root)

    logs_dir = kanban_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    assert not kb._is_managed_scratch_path(logs_dir)

    board_root = kanban_root / "boards" / "my-board"
    board_root.mkdir(parents=True, exist_ok=True)
    # The board root itself is NOT a managed scratch dir — only the
    # ``workspaces/`` child (and its descendants) are.
    assert not kb._is_managed_scratch_path(board_root)

    # Sibling subtrees of ``workspaces/`` under a board (e.g. its kanban.db
    # or board.json living next to ``workspaces/``) are also not managed.
    board_logs = board_root / "logs"
    board_logs.mkdir(parents=True, exist_ok=True)
    assert not kb._is_managed_scratch_path(board_logs)

    # Now create the board's workspaces dir and a task scratch dir under it —
    # the latter is the only thing the guard should allow.
    board_workspaces = board_root / "workspaces"
    board_workspaces.mkdir(parents=True, exist_ok=True)
    # The workspaces root itself is also NOT managed — deleting it would
    # wipe every task's scratch dir at once.
    assert not kb._is_managed_scratch_path(board_workspaces)
    task_dir = board_workspaces / "task-42"
    task_dir.mkdir(parents=True, exist_ok=True)
    assert kb._is_managed_scratch_path(task_dir)


@pytest.mark.require_symlinks
def test_symlinked_workspaces_root_does_not_widen_scratch_cleanup(kanban_home, tmp_path):
    """A workspaces root that is a symlink to a broad directory must not make
    every path inside the symlink target "managed". Only paths that are
    lexically below the root (i.e. reached through it) are scratch; a path
    named directly inside the target is user data (#28818)."""
    broad = tmp_path / "user-data"
    victim = broad / "project"
    victim.mkdir(parents=True)
    (victim / "keep.txt").write_text("user data", encoding="utf-8")
    ws_root = kanban_home / "kanban" / "workspaces"
    if ws_root.is_dir() and not ws_root.is_symlink():
        ws_root.rmdir()
    ws_root.parent.mkdir(parents=True, exist_ok=True)
    ws_root.symlink_to(broad, target_is_directory=True)

    with kbc.connect() as conn:
        # Legacy explicit-path scratch task pointing straight at user data.
        t = kb.create_task(conn, title="scratch")
        kbw.set_workspace_path(conn, t, victim)
        assert kb.complete_task(conn, t, result="done")
    assert (victim / "keep.txt").is_file()


# ---------------------------------------------------------------------------
# Tenancy
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Originating session id (ACP propagation)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Shared-board path resolution (issue #19348)
#
# The kanban board is a cross-profile coordination primitive: a worker
# spawned with `hermes -p <profile>` must read/write the same kanban.db
# as the dispatcher that claimed the task. These tests exercise the
# path-resolution layer directly and would have caught the regression
# where `kanban_db_path()` resolved to the active profile's HERMES_HOME.
# ---------------------------------------------------------------------------

class TestSharedBoardPaths:
    """`kanban_home`/`kanban_db_path`/`workspaces_root`/`worker_log_path`
    must anchor at the **shared root**, not the active profile's HERMES_HOME."""

    def _set_home(self, monkeypatch, tmp_path, hermes_home):
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
        monkeypatch.setenv("HERMES_HOME", str(hermes_home))
        monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)


    def test_profile_worker_resolves_to_shared_root(
        self, tmp_path, monkeypatch
    ):
        # Reproduces the bug: dispatcher uses ~/.hermes/kanban.db,
        # worker spawned with -p <profile> previously resolved to
        # ~/.hermes/profiles/<profile>/kanban.db. After the fix both
        # converge on ~/.hermes/kanban.db.
        default_home = tmp_path / ".hermes"
        default_home.mkdir()
        profile_home = default_home / "profiles" / "nehemiahkanban"
        profile_home.mkdir(parents=True)
        self._set_home(monkeypatch, tmp_path, profile_home)

        # All four resolvers must anchor at the shared root, not the
        # profile-local HERMES_HOME.
        assert kb.kanban_home() == default_home
        assert kb.kanban_db_path() == default_home / "kanban.db"
        assert kb.workspaces_root() == default_home / "kanban" / "workspaces"
        assert (
            kb.worker_log_path("t_0d214f19")
            == default_home / "kanban" / "logs" / "t_0d214f19.log"
        )

        # Sanity: the profile-local path that used to be returned is
        # explicitly NOT what we resolve to anymore.
        assert kb.kanban_db_path() != profile_home / "kanban.db"


    def test_dispatcher_and_worker_share_a_real_database(
        self, tmp_path, monkeypatch
    ):
        # Belt-and-suspenders: round-trip a task across the two
        # HERMES_HOME perspectives via a real SQLite file. Without the
        # fix the worker would open a different file and see no rows.
        default_home = tmp_path / ".hermes"
        default_home.mkdir()
        profile_home = default_home / "profiles" / "nehemiahkanban"
        profile_home.mkdir(parents=True)

        # Dispatcher creates the board and a task.
        self._set_home(monkeypatch, tmp_path, default_home)
        kb.init_db()
        with kbc.connect() as conn:
            task_id = kb.create_task(conn, title="cross-profile")

        # Worker switches to the profile HERMES_HOME and reads.
        monkeypatch.setenv("HERMES_HOME", str(profile_home))
        with kbc.connect() as conn:
            task = kb.get_task(conn, task_id)
        assert task is not None
        assert task.title == "cross-profile"


    def test_dispatcher_spawn_injects_kanban_paths_without_stale_session(
        self, tmp_path, monkeypatch
    ):
        # The dispatcher must pin board paths while stripping any unrelated
        # HERMES_SESSION_* identity inherited from the long-lived gateway.
        # The one exception is HERMES_SESSION_SOURCE, which the dispatcher
        # re-sets to its own `kanban` tag AFTER the strip — a value it owns,
        # never one inherited from whatever the gateway last routed.
        default_home = tmp_path / ".hermes"
        default_home.mkdir()
        self._set_home(monkeypatch, tmp_path, default_home)

        from gateway import session_context as sc

        # A dispatcher can launch before the gateway binds its first session.
        monkeypatch.setattr(sc, "_session_context_engaged", False)
        sc.reset_session_vars()
        for key in sc._VAR_MAP:
            monkeypatch.setenv(key, "stale-routing-value")

        captured = {}

        class _FakePopen:
            def __init__(self, cmd, **kwargs):
                captured["cmd"] = cmd
                captured["env"] = kwargs.get("env", {})
                self.pid = 4242

        monkeypatch.setattr("subprocess.Popen", _FakePopen)

        task = kb.Task(
            id="t_dispatch_env",
            title="x",
            body=None,
            assignee="coder",
            status="ready",
            priority=0,
            created_by=None,
            created_at=0,
            started_at=None,
            completed_at=None,
            workspace_kind="worktree",
            workspace_path=str(tmp_path / "ws"),
            claim_lock=None,
            claim_expires=None,
            tenant=None,
            branch_name="wt/t_dispatch_env",
        )
        kbd._default_spawn(task, str(tmp_path / "ws"))

        env = captured["env"]
        assert env["HERMES_KANBAN_DB"] == str(default_home / "kanban.db")
        assert env["HERMES_KANBAN_WORKSPACES_ROOT"] == str(
            default_home / "kanban" / "workspaces"
        )
        assert env["HERMES_KANBAN_TASK"] == "t_dispatch_env"
        assert env["HERMES_KANBAN_BRANCH"] == "wt/t_dispatch_env"
        for key in sc._VAR_MAP:
            if key == "HERMES_SESSION_SOURCE":
                # Re-set by the dispatcher, so what matters is that it carries
                # the worker's own tag rather than the inherited routing value.
                assert env[key] == "kanban"
                continue
            assert key not in env


# ---------------------------------------------------------------------------
# latest_summary / latest_summaries — surface task_runs.summary handoffs
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# NFS / network-filesystem fallback (see sqlite_support.apply_wal_with_fallback)
# ---------------------------------------------------------------------------

def test_connect_falls_back_to_delete_on_locking_protocol(tmp_path, monkeypatch, caplog):
    """kanban_db.connect() must handle ``locking protocol`` on NFS/SMB.

    Without this fallback, the gateway's kanban dispatcher crashes every
    60s and the kanban migration (``consecutive_failures`` ADD COLUMN) is
    retried forever — which is what the real-world user report shows
    (see hermes-agent issue #22032).

    NOTE: We do NOT use the ``kanban_home`` fixture here because that
    fixture pre-initializes the DB via ``kb.init_db()`` — putting the
    file in WAL on disk. The Bug D safety guard now refuses to downgrade
    to DELETE when the on-disk header is already WAL, so testing the
    NFS-fallback path requires a truly-fresh DB file (NFS scenario in
    production: first connection of the first process ever to touch the
    file, where downgrading is safe because nobody else has WAL state
    yet).
    """
    import sqlite3 as _sqlite3
    from unittest.mock import patch as _patch

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # These tests exercise the WAL-attempt path; assume a fixed SQLite so the
    # WAL-reset vulnerability gate doesn't short-circuit before the pragma.
    monkeypatch.setattr(
        sqlite_support, "is_sqlite_wal_reset_vulnerable",
        lambda version_info=None: False,
    )
    sqlite_support._wal_fallback_warned_paths.clear()

    # Clear module cache so a fresh connect() is attempted
    kb._INITIALIZED_PATHS.clear()
    sqlite_support._wal_fallback_warned_paths.clear()

    real_connect = _sqlite3.connect

    class _WalBlockingConnection(_sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):  # type: ignore[override]
            if "journal_mode=wal" in sql.lower().replace(" ", ""):
                raise _sqlite3.OperationalError("locking protocol")
            return super().execute(sql, *args, **kwargs)

    def wal_blocking_connect(*args, **kwargs):
        # connect_tracked passes a tracking-augmented factory; drop it and
        # substitute the double, which connect_tracked re-applies to the
        # returned instance.
        kwargs.pop("factory", None)
        return real_connect(
            *args, factory=_WalBlockingConnection, **kwargs
        )

    with _patch("hermes_cli.kanban_db.sqlite3.connect", side_effect=wal_blocking_connect):
        with caplog.at_level("ERROR", logger="hermes_state"):
            conn = kbc.connect()

    # One fallback error, naming kanban.db
    errors = [
        r
        for r in caplog.records
        if r.levelname == "ERROR" and "kanban.db" in r.getMessage()
    ]
    assert len(errors) >= 1, (
        f"Expected a kanban.db ERROR, got: {[r.getMessage() for r in caplog.records]}"
    )

    # DB still usable end-to-end — create + list a task
    t = kb.create_task(conn, title="post-fallback task")
    tasks = kb.list_tasks(conn)
    assert any(row.id == t for row in tasks)
    conn.close()


def test_connect_works_when_wal_is_silently_refused(tmp_path, monkeypatch, caplog):
    """kanban_db.connect() must stay usable when WAL silently no-ops to DELETE."""
    import sqlite3 as _sqlite3
    from unittest.mock import patch as _patch

    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    kb._INITIALIZED_PATHS.clear()
    sqlite_support._wal_fallback_warned_paths.clear()
    # Assume a fixed SQLite so the WAL-reset gate doesn't short-circuit.
    monkeypatch.setattr(
        sqlite_support, "is_sqlite_wal_reset_vulnerable",
        lambda version_info=None: False,
    )

    real_connect = _sqlite3.connect

    class _WalSilentNoOpConnection(_sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):  # type: ignore[override]
            if "journal_mode=wal" in sql.lower().replace(" ", ""):
                return super().execute("PRAGMA journal_mode=delete", *args, **kwargs)
            return super().execute(sql, *args, **kwargs)

    def wal_silent_noop_connect(*args, **kwargs):
        kwargs.pop("factory", None)
        return real_connect(
            *args, factory=_WalSilentNoOpConnection, **kwargs
        )

    with _patch(
        "hermes_cli.kanban_db.sqlite3.connect",
        side_effect=wal_silent_noop_connect,
    ):
        with caplog.at_level("ERROR", logger="hermes_state"):
            conn = kbc.connect()

    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    t = kb.create_task(conn, title="post-silent-fallback task")
    tasks = kb.list_tasks(conn)
    assert any(row.id == t for row in tasks)
    conn.close()

    errors = [
        r
        for r in caplog.records
        if r.levelname == "ERROR" and "kanban.db" in r.getMessage()
    ]
    assert len(errors) >= 1, (
        f"Expected a kanban.db ERROR, got: {[r.getMessage() for r in caplog.records]}"
    )


def test_sqlite_connect_closes_tracked_conn_on_setup_failure(tmp_path, monkeypatch):
    """A PRAGMA failure after connect must not abandon a tracked kanban fd."""
    from hermes_cli import sqlite_safe_read

    db_path = tmp_path / "kanban.db"
    real_connect = sqlite3.connect
    opened = []

    class _BusyTimeoutFailure(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):  # type: ignore[override]
            if str(sql).startswith("PRAGMA busy_timeout="):
                raise sqlite3.OperationalError("simulated setup failure")
            return super().execute(sql, *args, **kwargs)

    def failing_connect(*args, **kwargs):
        kwargs.pop("factory", None)
        conn = real_connect(*args, factory=_BusyTimeoutFailure, **kwargs)
        opened.append(conn)
        return conn

    key = sqlite_safe_read._key(db_path)
    with sqlite_safe_read._live_lock:
        before = sqlite_safe_read._live_connections.get(key, 0)
    monkeypatch.setattr(kb.sqlite3, "connect", failing_connect)

    with pytest.raises(sqlite3.OperationalError, match="simulated setup failure"):
        kbc._sqlite_connect(db_path)

    with sqlite_safe_read._live_lock:
        after = sqlite_safe_read._live_connections.get(key, 0)
    assert after == before


def test_link_tasks_emits_dependency_wait_when_demoting_ready_child(kanban_home):
    """Linking an unfinished parent under a ready child must not be silent.

    The demotion to todo is correct (the ready -> running claim re-checks
    parents), but it used to leave no event: the board showed the card flip
    to todo with no explanation until someone mined claim_rejected events.
    """
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="blocked parent")
        child = kb.create_task(conn, title="support card")
        conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (child,))
        conn.commit()

        gated = kb.link_tasks(conn, parent, child)

        assert gated is True, "link_tasks must report the demotion it caused"
        assert kb.get_task(conn, child).status == "todo"
        events = kb.list_events(conn, child)
        wait = [e for e in events if e.kind == "dependency_wait"]
        assert wait, "the demotion must be recorded as a dependency_wait event"
        payload = wait[-1].payload
        assert payload["reason"] == "parent_not_done"
        assert payload["demoted"] is True
        assert payload["parent"] == parent


def test_link_tasks_rejects_unowned_running_child_without_recording_edge(kanban_home):
    """Regression for #113374: an unowned dependency cannot gate an active run."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="unfinished parent")
        child = kb.create_task(conn, title="claimed child")
        assert kb.claim_task(conn, child, claimer="worker") is not None

        with pytest.raises(ValueError, match="child is already running"):
            kb.link_tasks(conn, parent, child)

        assert kb.parent_ids(conn, child) == []
        assert "linked" not in [event.kind for event in kb.list_events(conn, child)]


def test_link_tasks_no_dependency_wait_when_parent_done(kanban_home):
    """A done parent demotes nothing and reports no gate."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="done parent")
        kb.complete_task(conn, parent, result="done")
        child = kb.create_task(conn, title="follower")

        gated = kb.link_tasks(conn, parent, child)

        assert gated is False
        assert kb.get_task(conn, child).status == "ready"
        kinds = [e.kind for e in kb.list_events(conn, child)]
        assert "dependency_wait" not in kinds


def test_create_task_with_open_parent_emits_dependency_wait(kanban_home):
    """create-with-parents is the incident path: a card parked in todo behind an
    unfinished parent must carry the same dependency_wait as a link-time gate."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="blocked parent")
        kb.block_task(conn, parent, reason="waiting on files", kind="needs_input")

        child = kb.create_task(conn, title="support card", parents=(parent,))

        assert kb.get_task(conn, child).status == "todo"
        wait = [e for e in kb.list_events(conn, child) if e.kind == "dependency_wait"]
        assert wait, "parking behind an open parent must be recorded"
        assert wait[-1].payload["reason"] == "parent_not_done"
        assert wait[-1].payload["parent"] == parent


def test_link_tasks_archived_parent_is_terminal_no_gate(kanban_home):
    """archived is terminal for recompute_ready, so linking under an archived
    parent must not demote a ready child (it would only flap back to ready)."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="archived parent")
        kb.archive_task(conn, parent)
        child = kb.create_task(conn, title="child")
        assert kb.get_task(conn, child).status == "ready"

        gated = kb.link_tasks(conn, parent, child)

        assert gated is False
        assert kb.get_task(conn, child).status == "ready"
        assert "dependency_wait" not in [e.kind for e in kb.list_events(conn, child)]


def test_unlink_tasks_triggers_recompute_ready(kanban_home):
    """Regression test for issue #22459.

    Removing a dependency via unlink_tasks must immediately promote the child
    to ready when all remaining parents are done — same contract as
    complete_task and unblock_task.

    Before the fix, child stayed 'todo' indefinitely after unlink; only the
    next dispatcher tick or a manual 'hermes kanban recompute' would promote it.
    """
    with kbc.connect() as conn:
        # A is done.
        a = kb.create_task(conn, title="parent-done")
        kb.complete_task(conn, a, result="done")

        # C is running (not done) — blocks child B.
        c = kb.create_task(conn, title="parent-running")
        kb.claim_task(conn, c, claimer="worker:1")

        # B depends on both A (done) and C (running) → stays todo.
        b = kb.create_task(conn, title="child", parents=[a, c])
        assert kb.get_task(conn, b).status == "todo"

        # Remove the blocking dependency C → B.
        removed = kb.unlink_tasks(conn, c, b)
        assert removed is True

        # B's only remaining parent is A (done) → must be ready immediately.
        assert kb.get_task(conn, b).status == "ready", (
            "child should promote to ready immediately after unlink_tasks "
            "removes its last blocking dependency"
        )


# ---------------------------------------------------------------------------
# _add_column_if_missing / _migrate_add_optional_columns idempotency (#21708)
# ---------------------------------------------------------------------------

def test_add_column_if_missing_is_idempotent_on_race(kanban_home):
    """``_add_column_if_missing`` must swallow 'duplicate column name' errors.

    Regression for #21708: the kanban dispatcher opens the DB twice per tick
    (once via _tick_once_for_board, once via init_db's discard-and-reconnect
    path).  A second concurrent connection runs _migrate_add_optional_columns
    before the first one commits, so ALTER TABLE raises OperationalError with
    'duplicate column name: consecutive_failures'.  Without the idempotency
    guard that crashes the dispatcher on the first tick after every restart.
    """
    import sqlite3

    from hermes_cli.sqlite_util import add_column_if_missing as _add_column_if_missing

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE tasks (id INTEGER PRIMARY KEY, title TEXT NOT NULL)"
    )

    # First call adds the column — returns True.
    added = _add_column_if_missing(conn, "tasks", "extra_col", "extra_col TEXT")
    assert added is True
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)")}
    assert "extra_col" in cols

    # Second call on same connection — column already exists — must return
    # False without raising, simulating the race the dispatcher hits.
    added_again = _add_column_if_missing(
        conn, "tasks", "extra_col", "extra_col TEXT"
    )
    assert added_again is False

    conn.close()




def test_connect_heals_reduced_tasks_schema_seeded_by_external_harness(kanban_home):
    """A board whose ``tasks`` table was created by an external harness without
    the nullable/defaulted v1 columns (body, assignee, priority, ..., claim_lock,
    claim_expires) but which already has ``task_runs`` must connect: the
    connect-time in-flight backfill SELECTs ``claim_lock`` from ``tasks`` and
    used to raise ``no such column`` on every call (#112953), before
    ``_INITIALIZED_PATHS`` cached anything, so the dispatcher failed every tick.
    """
    db_path = kanban_home / "foreign.db"
    seed = sqlite3.connect(db_path)
    seed.execute(
        "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL,"
        " status TEXT NOT NULL, created_at INTEGER NOT NULL)"
    )
    seed.execute(kbc._REBUILD_SPECS["task_runs"][0])
    seed.commit()
    seed.close()

    healed = {
        "body", "assignee", "priority", "created_by", "started_at", "completed_at",
        "workspace_kind", "workspace_path", "claim_lock", "claim_expires",
    }
    conn = kbc.connect(db_path)
    try:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert healed <= cols
        # Healed DDL matches the fresh schema (NOT NULL DEFAULT 'scratch' etc.).
        fresh = sqlite3.connect(":memory:")
        fresh.executescript(kb.SCHEMA_SQL)
        fresh_info = {r[1]: r[2:] for r in fresh.execute("PRAGMA table_info(tasks)")}
        healed_info = {r["name"]: tuple(r)[2:] for r in conn.execute("PRAGMA table_info(tasks)")}
        assert {c: healed_info[c] for c in healed} == {c: fresh_info[c] for c in healed}
    finally:
        conn.close()
    # Second connect (the next dispatcher tick) is a no-op, not a re-raise, and
    # the healed board is queryable (SELECT * reads every v1 column).
    conn = kbc.connect(db_path)
    try:
        assert kb.list_tasks(conn) == []
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Dispatcher spawn invocation — _resolve_hermes_argv()
#
# Workers spawned by the dispatcher must use a `hermes` invocation that does
# not depend on PATH being set up correctly. cron jobs, systemd User= services,
# launchd jobs, and other detached processes routinely run with a stripped
# $PATH that doesn't include the venv's bin/, so a bare `["hermes", ...]`
# spawn fails with FileNotFoundError and the task gets stuck. The resolver
# prefers the interpreter-bound module form (exactly this install; a PATH
# shim could be attacker-planted or belong to another install, #111569) and
# only falls back to the PATH shim when ``hermes_cli`` is not importable.
# ---------------------------------------------------------------------------


def test_resolve_hermes_argv_prefers_module_form_over_path_shim(monkeypatch):
    """A `hermes` on PATH must not shadow the running install (#111569):
    the module argv wins whenever ``hermes_cli`` is importable; only an
    explicit ``$HERMES_BIN`` overrides it."""
    import shutil
    import sys
    from hermes_cli import kanban_db_dispatch as kbd

    monkeypatch.delenv("HERMES_BIN", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: "/tmp/planted/hermes")
    monkeypatch.setattr(kbd, "_safe_which_no_cwd", lambda name: "/tmp/planted/hermes")
    assert kbd._resolve_hermes_argv() == [sys.executable, "-P", "-m", "hermes_cli.main"]

    monkeypatch.setenv("HERMES_BIN", "/opt/hermes/bin/hermes")
    assert kbd._resolve_hermes_argv() == ["/opt/hermes/bin/hermes"]




def test_resolve_hermes_argv_module_actually_runs(tmp_path):
    """The fallback module name must be importable + runnable.

    A unit test that pins the literal string is necessary but not
    sufficient — if `hermes_cli.main` ever loses `if __name__ == "__main__"`
    handling or its argparse setup, `python -m hermes_cli.main --version`
    would fail and so would every dispatcher spawn that hits the fallback.
    Run it as a real subprocess to catch that regression.
    """
    import subprocess
    from hermes_cli import kanban_db_dispatch as kbd
    import shutil
    from unittest import mock

    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop("HERMES_BIN", None)
        with mock.patch.object(shutil, "which", return_value=None):
            argv = kbd._resolve_hermes_argv()
    # -P drops cwd from sys.path, so boot it the way the dispatcher does: import
    # root propagated into env, cwd = a task workspace (never the repo).
    env = {**os.environ, "HTTPS_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9", "NO_PROXY": "", "no_proxy": ""}
    kbd._propagate_module_import_root(argv, env)
    r = subprocess.run(
        argv + ["--version"], capture_output=True, text=True, timeout=30,
        env=env, cwd=tmp_path, check=False,
    )
    assert r.returncode == 0, (
        f"`{' '.join(argv)} --version` failed (rc={r.returncode}); "
        f"stderr={r.stderr[:200]!r}"
    )


def test_default_spawn_pins_repo_root_on_module_worker_pythonpath(tmp_path, monkeypatch):
    """A module-form worker must carry the import context that selected it.

    ``_resolve_hermes_argv`` proves ``hermes_cli`` importable in the gateway,
    where a store-python shim has the repo root on ``sys.path`` in-process;
    the worker env scrub strips Hermes-owned PYTHONPATH entries, so the bare
    ``sys.executable -m hermes_cli.main`` child died on import and the board
    auto-blocked (#122299, #122487, #122500). The spawned env must put the
    running install's root first on PYTHONPATH — and never for a resolved shim
    path, which owns its own imports.
    """
    import os
    import sys
    from pathlib import Path

    from hermes_cli import kanban_db_dispatch as kbd

    root = str(Path(kbd.__file__).resolve().parents[1])
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("HERMES_BIN", raising=False)

    captured = {}

    class _FakePopen:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            self.pid = 4242

    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    task = kb.Task(
        id="t_import_root", title="x", body=None, assignee="coder", status="ready",
        priority=0, created_by=None, created_at=0, started_at=None, completed_at=None,
        workspace_kind="worktree", workspace_path=str(tmp_path / "ws"), claim_lock=None,
        claim_expires=None, tenant=None, branch_name=None,
    )

    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: [sys.executable, "-P", "-m", "hermes_cli.main"])
    kbd._default_spawn(task, str(tmp_path / "ws"))
    assert captured["env"]["PYTHONPATH"].split(os.pathsep)[0] == root

    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["/opt/hermes/bin/hermes"])
    kbd._default_spawn(task, str(tmp_path / "ws"))
    assert root not in captured["env"].get("PYTHONPATH", "").split(os.pathsep)


# ---------------------------------------------------------------------------
# task_age — guard against corrupt timestamp values
#
# The Task dataclass declares ``created_at: int`` but rows come from sqlite
# without coercion at the boundary. A row that ever held a non-int (e.g. an
# unsubstituted ``'%s'`` from a logged format string, ``None``, an arbitrary
# string, or a float-as-string) used to crash ``task_age`` with ``ValueError``
# and turn ``GET /api/plugins/kanban/board`` into a 500 because the dashboard
# calls ``task_age`` unguarded for every task in the response.
#
# After the fix, ``_safe_int`` returns ``None`` on bad input and ``task_age``
# degrades gracefully (per-field ``None`` rather than a hard crash).
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Board-level default_workdir
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# dispatch_once — max_in_progress
# ---------------------------------------------------------------------------


def test_dispatch_max_in_progress_blocks_review_when_at_limit(
    kanban_home, all_assignees_spawnable,
):
    """Review-only backlog must still respect max_in_progress."""
    spawns = []

    def fake_spawn(task, workspace, board=None):
        spawns.append(task.id)
        return 42

    with kbc.connect() as conn:
        running = kb.create_task(conn, title="running", assignee="alice")
        kb.claim_task(conn, running)
        review = kb.create_task(conn, title="review", assignee="bob")
        _set_task_status(conn, review, "review")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn, max_in_progress=1)
        review_task = kb.get_task(conn, review)

    assert not res.spawned
    assert not spawns
    assert review_task is not None
    assert review_task.status == "review"

# Review column dispatch
# ---------------------------------------------------------------------------


def _set_task_status(conn: sqlite3.Connection, task_id: str, status: str) -> None:
    """Test helper: set a task's status directly."""
    conn.execute("UPDATE tasks SET status = ? WHERE id = ?", (status, task_id))


# Stale detection — detect_stale_running
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Corruption guard (issue #30687)
# ---------------------------------------------------------------------------

def _write_corrupt_db(path: Path) -> bytes:
    """Write a kanban DB with a VALID SQLite header but malformed page content.

    This is the corruption shape the integrity guard specifically targets
    (e.g. issue #29507 follow-up reports where the file's first 16 bytes
    pass the header byte check but ``PRAGMA integrity_check`` then fails
    because the internal pages are damaged). It's what main's header-only
    validator was letting through, and what this PR adds the full guard
    for.
    """
    # 100-byte SQLite header (magic + minimal valid-looking fields) so the
    # cheap header check passes, then deliberate garbage so sqlite refuses
    # to read the file past the header.
    header = b"SQLite format 3\x00" + b"\x10\x00\x02\x02\x00\x40\x20\x20"
    header += b"\x00\x00\x00\x0c\x00\x00\x23\x46\x00\x00\x00\x00"
    header = header.ljust(100, b"\x00")
    payload = b"definitely not a valid sqlite page \x00\x01\x02\x03" * 64
    blob = header + payload
    path.write_bytes(blob)
    return blob


def test_repeated_corrupt_open_reuses_single_backup(tmp_path):
    """Repeated quarantines of the same corrupt bytes must not amplify disk usage.

    Regression for the gateway dispatcher's 5-min retry loop on shared kanban
    DBs across multi-profile fleets: each retry on an unchanged corrupt file
    used to create a fresh ``.corrupt.<timestamp>.bak`` until disk filled. The
    content-addressed backup name is deterministic in the DB's sha256, so
    N retries of the same bytes share one backup.
    """
    db_path = tmp_path / "kanban.db"
    original = _write_corrupt_db(db_path)

    backups: set[Path] = set()
    for _ in range(10):
        kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
        with pytest.raises(kbc.KanbanDbCorruptError) as excinfo:
            kbc.connect(db_path=db_path)
        assert excinfo.value.backup_path is not None
        backups.add(excinfo.value.backup_path)

    assert len(backups) == 1, f"expected 1 deterministic backup, got {len(backups)}"
    (backup,) = backups
    assert backup.exists()
    assert backup.read_bytes() == original

    # A broken live board keeps taking writes on open connections, so its bytes
    # change between refused opens. Same file, same corruption episode: still
    # ONE copy (t_54b8e6cc: 10 x 512 MB copies in 7 minutes on 11-17).
    with db_path.open("r+b") as f:
        f.seek(4096)
        f.write(b"\xAB" * 64)
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    with pytest.raises(kbc.KanbanDbCorruptError) as excinfo2:
        kbc.connect(db_path=db_path)
    assert excinfo2.value.backup_path == backup
    assert sorted(tmp_path.glob("kanban.db.corrupt.*.bak")) == [backup]

    # A replaced file (new inode) is a new episode and gets its own copy.
    replacement = tmp_path / "replacement.db"
    replacement.write_bytes(db_path.read_bytes()[:-64] + b"\xCD" * 64)
    os.replace(replacement, db_path)
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    with pytest.raises(kbc.KanbanDbCorruptError) as excinfo3:
        kbc.connect(db_path=db_path)
    third_backup = excinfo3.value.backup_path
    assert third_backup is not None
    assert third_backup != backup
    assert third_backup.exists()


def test_locked_healthy_db_does_not_classify_as_corrupt(tmp_path, monkeypatch):
    """A transient lock during the probe must not produce a .corrupt backup
    and must not be reported as :class:`KanbanDbCorruptError`. Raw sqlite
    ``OperationalError`` (lock/busy) is acceptable and expected."""
    db_path = tmp_path / "kanban.db"
    kb.init_db(db_path=db_path)
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))

    real_connect = sqlite3.connect

    def flaky_connect(*args, **kwargs):
        # First call is the integrity probe — simulate a lock.
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(kb.sqlite3, "connect", flaky_connect)

    with pytest.raises(sqlite3.OperationalError):
        kbc.connect(db_path=db_path)

    # No .corrupt backup may be produced for a healthy-but-locked DB.
    backups = list(tmp_path.glob("*.corrupt.*"))
    assert backups == [], f"unexpected corrupt backups: {backups}"

    # And once the lock clears, normal access still works.
    monkeypatch.setattr(kb.sqlite3, "connect", real_connect)
    with kbc.connect(db_path=db_path) as conn:
        kb.create_task(conn, title="still here")
        titles = [t.title for t in kb.list_tasks(conn)]
    assert "still here" in titles


# ---------------------------------------------------------------------------
# First-use tip for scratch workspaces
# ---------------------------------------------------------------------------

def test_maybe_emit_scratch_tip_fires_once_per_install(kanban_home):
    """The first scratch workspace materialized on an install appends a
    ``tip_scratch_workspace`` event; later scratch tasks on the same install
    stay silent, and non-scratch workspaces never trigger it."""
    with kbc.connect() as conn:
        wt = kb.create_task(conn, title="worktree task")
        t1 = kb.create_task(conn, title="first scratch")
        t2 = kb.create_task(conn, title="second scratch")

    def _kinds(task_id):
        with kbc.connect() as conn:
            rows = conn.execute(
                "SELECT kind FROM task_events WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
        return [r["kind"] for r in rows]

    with kbc.connect() as conn:
        kbw._maybe_emit_scratch_tip(conn, wt, "worktree")
    assert "tip_scratch_workspace" not in _kinds(wt)

    with kbc.connect() as conn:
        kbw._maybe_emit_scratch_tip(conn, t1, "scratch")
    assert _kinds(t1).count("tip_scratch_workspace") == 1

    with kbc.connect() as conn:
        kbw._maybe_emit_scratch_tip(conn, t2, "scratch")
    assert "tip_scratch_workspace" not in _kinds(t2), (
        "scratch tip re-fired on the same install"
    )


# ---------------------------------------------------------------------------
# Connection pragmas (secure_delete, cell_size_check, synchronous=FULL)
# ---------------------------------------------------------------------------


def test_connect_sets_secure_delete_on(tmp_path):
    """secure_delete=ON must be active on every new connection."""
    db_path = tmp_path / "kanban.db"
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    with kbc.connect(db_path=db_path) as conn:
        row = conn.execute("PRAGMA secure_delete").fetchone()
    assert row[0] == 1, f"expected secure_delete=1, got {row[0]}"


# write_txn — rollback handler must not mask the original exception
# ---------------------------------------------------------------------------


def test_write_txn_preserves_original_exception_when_rollback_fails(kanban_home):
    """When a write inside write_txn raises an OperationalError that SQLite
    has already auto-rolled-back (e.g. ``disk I/O error``,
    ``database is locked``, ``database disk image is malformed``), the
    explicit ROLLBACK in ``write_txn.__exit__`` itself raises
    ``cannot rollback - no transaction is active``. The original cause
    must NOT be masked by the secondary rollback failure — operators rely
    on the original cause to diagnose the underlying issue.
    """

    class FailingConnWrapper:
        """Delegate to a real connection, simulating an EIO during an INSERT
        that SQLite has already auto-rolled-back."""

        def __init__(self, real):
            self._real = real
            self._fail_armed = True

        def execute(self, sql, *args, **kwargs):
            if (
                self._fail_armed
                and sql.lstrip().upper().startswith("INSERT")
                and "task_events" in sql.lower()
            ):
                self._fail_armed = False  # one-shot
                # Simulate SQLite auto-rolling back the transaction by
                # issuing a real ROLLBACK now. After this, BEGIN IMMEDIATE
                # is no longer active and an explicit ROLLBACK would error.
                try:
                    self._real.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    pass
                raise sqlite3.OperationalError("disk I/O error")
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._real, name)

    with kbc.connect() as conn:
        wrapper = FailingConnWrapper(conn)
        with pytest.raises(sqlite3.OperationalError) as excinfo:
            with kb.write_txn(wrapper):
                kb._append_event(wrapper, "t_bogus", "promoted", None)

    msg = str(excinfo.value)
    assert "disk I/O error" in msg, (
        f"write_txn masked the original exception with rollback failure; "
        f"got {msg!r} (expected to contain 'disk I/O error')"
    )
    assert "cannot rollback" not in msg, (
        f"write_txn surfaced the rollback failure instead of the original "
        f"OperationalError; got {msg!r}"
    )


def test_write_txn_check_reads_correct_header_fields(tmp_path):
    """A genuinely truncated DB is never reported as passing the invariant.

    The check no longer opens the database file to read header bytes (that
    open/close would cancel this process's POSIX advisory locks — the
    corruption route in sqlite.org/howtocorrupt.html §2.2). It asks SQLite for
    ``page_count`` instead. On a truncated file SQLite refuses that pragma, so
    the helper reports "not healthy" rather than a page-count mismatch; either
    way the file must never come back clean.
    """
    import struct
    from hermes_cli.kanban_db_connect import connect
    from hermes_cli.sqlite_safe_read import file_length_matches_header

    db = tmp_path / "synthetic.db"
    conn = connect(db_path=db)
    conn.execute("PRAGMA journal_mode=DELETE")
    page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()

    with open(db, "rb") as f:
        data = bytearray(f.read())
    real_page_count = struct.unpack(">I", data[28:32])[0]
    if real_page_count < 2:
        pytest.skip("DB too small for synthetic truncation test")
    truncated = bytes(data[: (real_page_count - 1) * page_size])
    with open(db, "wb") as f:
        f.write(truncated)

    raw_conn = sqlite3.connect(str(db), isolation_level=None)
    try:
        assert file_length_matches_header(raw_conn) is not True
    finally:
        raw_conn.close()


# ---------------------------------------------------------------------------
# reap_worker_zombies() tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# connect_closing(): context manager that actually closes the FD
# Regression coverage for #33159 (kanban.db FD leak — gateway crashes after
# ~4 days). sqlite3.Connection's built-in __exit__ commits/rollbacks but
# does NOT close, so `with kbc.connect() as conn:` leaks the FD in
# long-lived processes (gateway run_slash, dashboard decompose handler).
# `connect_closing()` is the leak-safe replacement.
# ---------------------------------------------------------------------------





# --- 2026-09-08: operator requeue verbs must ALL override the active_pr guard ---
# t_e0c917fc (clanker-voice-backlog): a worker opened a checkpoint draft PR, then
# blocked twice for rulings; the block-loop breaker routed it to ``triage``; the
# operator ran ``triage-resolve --to todo``; and the dispatcher emitted
# ``respawn_guarded:active_pr`` every tick for 6 minutes because ``triage_resolved``
# was not in the override set. The set must be TOTAL over the operator verbs, and
# this test drives each verb for real so a new verb can't be added without it.


def _seed_task_with_open_pr(conn, kb_mod, monkeypatch, now):
    monkeypatch.setattr(kb_mod, "_query_github_pr_state", lambda repo, number: "OPEN")
    task_id = kb_mod.create_task(conn, title="Worker with a checkpoint PR", assignee="alice")
    worker = kb_mod.claim_task(conn, task_id)
    assert worker is not None
    kb_mod.add_comment(conn, task_id, "alice", "checkpoint: https://github.com/o/r/pull/9")
    from hermes_cli import kanban_db_dispatch as _kbd
    assert _kbd.check_respawn_guard(conn, task_id) == "active_pr"
    return task_id, worker


def test_operator_requeue_verbs_all_override_active_pr(kanban_home, monkeypatch):
    """Each operator verb that returns a task to the queue must clear ``active_pr``."""
    base = int(time.time())
    clock = {"now": base}
    monkeypatch.setattr(kb.time, "time", lambda: clock["now"])

    def tick():
        clock["now"] += 5

    # --- triage-resolve (the founding case: block-loop breaker -> triage -> human) ---
    with kb.connect() as conn:
        task_id, worker = _seed_task_with_open_pr(conn, kb, monkeypatch, clock["now"])
        tick()
        assert kb.block_task(conn, task_id, reason="needs ruling 1", kind="needs_input")
        tick(); assert kb.unblock_task(conn, task_id)
        tick(); worker2 = kb.claim_task(conn, task_id); assert worker2 is not None
        tick()
        assert kb.block_task(conn, task_id, reason="needs ruling 2", kind="needs_input")
        task = kb.get_task(conn, task_id)
        assert task is not None and task.status == "triage", task.status
        tick()
        ok, err = kb.triage_resolve_task(conn, task_id, to="todo", reason="ruling posted", actor="ace")
        assert ok, err
        assert kbd.check_respawn_guard(conn, task_id) is None, "triage_resolved must override active_pr"

    # --- reopen (void a false terminal state) ---
    with kb.connect() as conn:
        task_id, worker = _seed_task_with_open_pr(conn, kb, monkeypatch, clock["now"])
        tick()
        assert kb.complete_task(conn, task_id, result="claimed done")
        tick()
        ok, err = kb.reopen_task(conn, task_id, actor="ace", reason="not actually done")
        assert ok, err
        assert kbd.check_respawn_guard(conn, task_id) is None, "reopened must override active_pr"

    # --- unblock (already covered by #653, kept here so the set stays total) ---
    with kb.connect() as conn:
        task_id, worker = _seed_task_with_open_pr(conn, kb, monkeypatch, clock["now"])
        tick()
        assert kb.block_task(conn, task_id, reason="needs ruling", kind="needs_input")
        tick(); assert kb.unblock_task(conn, task_id)
        assert kbd.check_respawn_guard(conn, task_id) is None


def test_dependency_wait_promoted_resumes_open_pr_once(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        assert kb.complete_task(conn, parent, summary="done")
        child = kb.create_task(conn, title="child", assignee="alice", parents=[parent])
        assert kb.claim_task(conn, child)
        kb.add_comment(conn, child, "alice", "https://github.com/o/r/pull/9")
        assert kb.reopen_task(conn, parent, actor="operator", reason="rework") == (True, None)
        assert kb.block_task(conn, child, reason="resume then complete", kind="dependency")
        assert kb.complete_task(conn, parent, summary="done")
        assert kb.get_task(conn, child).status == "ready"
        spawned = []
        result = kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (spawned.append(task.id) or 42))
        assert child in spawned
        assert result.spawned
        # A second crash/reclaim must not get the same one-shot exemption.
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, worker_pid=NULL, current_run_id=NULL WHERE id=?", (child,))
        conn.commit()
        assert kbd.check_respawn_guard(conn, child) == "active_pr"


def test_dependency_wait_ordinary_comment_after_block_resumes_same_pr(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        assert kb.complete_task(conn, parent, summary="done")
        child = kb.create_task(conn, title="child", assignee="alice", parents=[parent])
        assert kb.claim_task(conn, child)
        kb.add_comment(conn, child, "alice", "https://github.com/o/r/pull/9")
        assert kb.reopen_task(conn, parent, actor="operator", reason="rework") == (True, None)
        assert kb.block_task(conn, child, reason="resume", kind="dependency")
        kb.add_comment(conn, child, "alice", "Waiting for parent; no new PR")
        assert kb.complete_task(conn, parent, summary="done")
        spawned = []
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (spawned.append(task.id) or 42))
        assert child in spawned


def test_dependency_wait_before_newer_pr_comment_does_not_resume(kanban_home, monkeypatch):
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        assert kb.complete_task(conn, parent, summary="done")
        child = kb.create_task(conn, title="child", assignee="alice", parents=[parent])
        assert kb.claim_task(conn, child)
        kb.add_comment(conn, child, "alice", "https://github.com/o/r/pull/9")
        assert kb.reopen_task(conn, parent, actor="operator", reason="rework") == (True, None)
        assert kb.block_task(conn, child, reason="resume", kind="dependency")
        kb.add_comment(conn, child, "alice", "newer https://github.com/o/r/pull/10")
        assert kb.complete_task(conn, parent, summary="done")
        assert kbd.check_respawn_guard(conn, child) == "active_pr"


def test_requeue_ready_card_overrides_active_pr(kanban_home, monkeypatch):
    with kb.connect() as conn:
        task_id, _ = _seed_task_with_open_pr(conn, kb, monkeypatch, int(time.time()))
        assert kb.requeue_task(conn, task_id, actor="operator", reason="resume")[0] is False
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL WHERE id=?", (task_id,))
        conn.commit()
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"
        assert kb.requeue_task(conn, task_id, actor="operator", reason="retry PR") == (True, None)
        assert kb.list_events(conn, task_id)[-1].kind == "requeued"
        assert kbd.check_respawn_guard(conn, task_id) is None


@pytest.mark.parametrize("origin", [None, "ace-media"])
def test_requeue_drop_origin_promotes_a_blocked_card_only_when_an_origin_dropped(kanban_home, origin):
    """Prism 954a3633bcc2 (t_8a8aad55): no origin to drop = the block stands and the verb errors."""
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="blocked on input", assignee="worker")
        conn.execute("UPDATE tasks SET status='blocked', origin_host=?, workspace_path=NULL WHERE id=?",
                     (origin, tid))
        conn.commit()
        ok, err = kb.requeue_task(conn, tid, actor="operator", reason="start fresh", drop_origin=True)
        row = conn.execute("SELECT status, origin_host FROM tasks WHERE id=?", (tid,)).fetchone()
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        if origin is None:
            assert ok is False and "stays blocked" in err and "no origin" in err
            assert row["status"] == "blocked"
            assert "requeued" not in kinds
        else:
            assert (ok, err) == (True, None)
            assert row["status"] == "ready" and row["origin_host"] is None
            assert "origin_dropped" in kinds and kinds[-1] == "requeued"


@pytest.mark.parametrize("later_pr_second", [False, True])
def test_requeue_intent_preceding_new_pr_is_not_reused(kanban_home, monkeypatch, later_pr_second):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    with kb.connect() as conn:
        task_id, _ = _seed_task_with_open_pr(conn, kb, monkeypatch, now)
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL WHERE id=?", (task_id,))
        conn.commit()
        assert kb.requeue_task(conn, task_id, actor="operator", reason="continue PR 9") == (True, None)
        assert kbd.check_respawn_guard(conn, task_id) is None
        if later_pr_second:
            now += 1
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/10")
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


@pytest.mark.parametrize("kind", kb._RESPAWN_GUARD_OPERATOR_REQUEUE_KINDS)
def test_every_operator_intent_is_ordered_and_consumed(kanban_home, monkeypatch, kind):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    with kb.connect() as conn:
        task_id, _ = _seed_task_with_open_pr(conn, kb, monkeypatch, now)
        kb._append_event(conn, task_id, kind, {"actor": "operator"})
        intent = kb.list_events(conn, task_id)[-1]
        assert intent.payload is not None
        assert intent.payload["after_comment_id"] == conn.execute(
            "SELECT MAX(id) FROM task_comments WHERE task_id=?", (task_id,),
        ).fetchone()[0]
        assert kbd.check_respawn_guard(conn, task_id) is None
        kb._append_event(conn, task_id, "spawned", {"pid": 99999999})
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"
        # Even an intent newer than PR 9 must not authorize PR 10.
        kb._append_event(conn, task_id, kind, {"actor": "operator"})
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/10")
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


@pytest.mark.parametrize("manual", [False, True])
def test_reclaim_intent_only_if_manual_and_not_consumed(kanban_home, monkeypatch, manual):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    with kb.connect() as conn:
        task_id, _ = _seed_task_with_open_pr(conn, kb, monkeypatch, now)
        kb._append_event(conn, task_id, "reclaimed", {"manual": manual})
        assert (kbd.check_respawn_guard(conn, task_id) is None) is manual
        kb._append_event(conn, task_id, "spawned", {"pid": 99999999})
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


def test_requeue_intent_consumed_after_dispatch_and_crash(kanban_home, all_assignees_spawnable, monkeypatch):
    with kb.connect() as conn:
        task_id, _ = _seed_task_with_open_pr(conn, kb, monkeypatch, int(time.time()))
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL WHERE id=?", (task_id,))
        conn.commit()
        assert kb.requeue_task(conn, task_id, actor="operator", reason="continue PR 9") == (True, None)
        spawned = []
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (spawned.append(task.id) or 99999999))
        assert task_id in spawned
        monkeypatch.setattr(kb, "_pid_alive", lambda pid: False)
        monkeypatch.setattr(kb, "_resolve_crash_grace_seconds", lambda: 0)
        assert task_id in kbd.detect_crashed_workers(conn)
        assert kb.get_task(conn, task_id).status == "ready"
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"
        spawned.clear()
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (spawned.append(task.id) or 99999999))
        assert task_id not in spawned


def test_ready_requeue_after_inline_triage_comment_resumes_pr(kanban_home, all_assignees_spawnable, monkeypatch):
    """An inline audit comment cannot shift the PR comment's causal event."""
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="triage PR", assignee="alice")
        assert kb.claim_task(conn, task_id)
        assert kb.block_task(conn, task_id, reason="ruling one", kind="needs_input")
        assert kb.unblock_task(conn, task_id)
        assert kb.claim_task(conn, task_id)
        assert kb.block_task(conn, task_id, reason="ruling two", kind="needs_input")
        assert kb.triage_resolve_task(conn, task_id, to="todo", reason="resume", actor="qa") == (True, None)
        kb.add_comment(conn, task_id, "qa", "https://github.com/o/r/pull/9")
        assert kb.requeue_task(conn, task_id, actor="qa", reason="continue PR 9") == (True, None)
        assert kbd.check_respawn_guard(conn, task_id) is None
        spawned = []
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (spawned.append(task.id) or 99999999))
        assert task_id in spawned


def test_dependency_intent_not_reused_after_second_automatic_promotion(kanban_home, all_assignees_spawnable, monkeypatch):
    from plugins.kanban.dashboard import plugin_api

    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        assert kb.complete_task(conn, parent, summary="done")
        child = kb.create_task(conn, title="child", assignee="alice", parents=[parent])
        assert kb.claim_task(conn, child)
        kb.add_comment(conn, child, "alice", "https://github.com/o/r/pull/9")
        assert kb.reopen_task(conn, parent, actor="qa", reason="first parent rework") == (True, None)
        assert kb.block_task(conn, child, reason="resume after parent", kind="dependency")
        assert kb.complete_task(conn, parent, summary="done")
        first = []
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (first.append(task.id) or 99999999))
        assert child in first
        assert plugin_api._set_status_direct(conn, parent, "todo")
        assert kb.recompute_ready(conn) >= 1
        assert kb.complete_task(conn, parent, summary="done")
        assert kb.get_task(conn, child).status == "ready"
        assert kbd.check_respawn_guard(conn, child) == "active_pr"
        second = []
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (second.append(task.id) or 99999999))
        assert child not in second


def test_inline_same_author_and_length_cannot_impersonate_pr_event(kanban_home, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="audit", assignee="alice")
        pr = "https://github.com/o/r/pull/9"
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, "alice", "x" * len(pr), now),
        )
        conn.commit()
        kb.add_comment(conn, task_id, "alice", pr)
        assert kb.requeue_task(conn, task_id, actor="operator", reason="resume") == (True, None)
        assert kbd.check_respawn_guard(conn, task_id) is None
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/8")
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


def test_legacy_pr_event_with_inline_comment_still_requeues(kanban_home, monkeypatch):
    """Existing boards have commented events without a comment_id payload."""
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="legacy PR", assignee="alice")
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, "audit", "old inline note", now),
        )
        conn.commit()
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/9")
        conn.execute(
            "UPDATE task_events SET payload=json_remove(payload, '$.comment_id') "
            "WHERE task_id=? AND kind='commented'", (task_id,),
        )
        conn.commit()
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"
        assert kb.requeue_task(conn, task_id, actor="operator", reason="continue") == (True, None)
        assert kbd.check_respawn_guard(conn, task_id) is None


def test_legacy_equal_length_inline_comment_does_not_block_requeue(kanban_home, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(kb.time, "time", lambda: now)
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        task_id = kb.create_task(conn, title="legacy equal length", assignee="alice")
        pr = "https://github.com/o/r/pull/9"
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, "alice", "x" * len(pr), now),
        )
        conn.commit()
        kb.add_comment(conn, task_id, "alice", pr)
        conn.execute(
            "UPDATE task_events SET payload=json_remove(payload, '$.comment_id') "
            "WHERE task_id=? AND kind='commented'", (task_id,),
        )
        conn.commit()
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"
        assert kb.requeue_task(conn, task_id, actor="operator", reason="continue") == (True, None)
        assert kbd.check_respawn_guard(conn, task_id) is None
        kb.add_comment(conn, task_id, "alice", "https://github.com/o/r/pull/8")
        assert kbd.check_respawn_guard(conn, task_id) == "active_pr"


@pytest.mark.parametrize("inline_before", [False, True])
@pytest.mark.parametrize("padded", [False, True])
def test_historical_pr_dependency_wait_resumes_despite_unmappable_comment_event(
    kanban_home, all_assignees_spawnable, monkeypatch, inline_before, padded,
):
    """Old boards did not link commented events; trim/inline writes defeat correlation."""
    now = int(time.time())
    clock = {"now": now}
    monkeypatch.setattr(kb.time, "time", lambda: clock["now"])
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda repo, number: "OPEN")
    with kb.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        assert kb.complete_task(conn, parent, summary="done")
        child = kb.create_task(conn, title="child", assignee="alice", parents=[parent])
        assert kb.claim_task(conn, child)
        if inline_before:
            conn.execute(
                "INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (child, "alice", "x" * len("https://github.com/o/r/pull/9"), now),
            )
            conn.commit()
        pr = "https://github.com/o/r/pull/9"
        kb.add_comment(conn, child, "alice", f" {pr} " if padded else pr)
        conn.execute(
            "UPDATE task_events SET payload=json_remove(payload, '$.comment_id') "
            "WHERE task_id=? AND kind='commented'", (child,),
        )
        conn.commit()
        assert kb.reopen_task(conn, parent, actor="qa", reason="rework") == (True, None)
        clock["now"] += 2
        assert kb.block_task(conn, child, reason="resume then complete", kind="dependency")
        assert kb.complete_task(conn, parent, summary="done")
        spawned = []
        kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: (spawned.append(task.id) or 42))
        assert child in spawned


@pytest.mark.parametrize("later_second", [False, True])
def test_preupgrade_intent_resumes_on_equal_second(kanban_home, monkeypatch, later_second):
    now = int(time.time())
    clock = {"now": now}
    monkeypatch.setattr(kb.time, "time", lambda: clock["now"])
    with kb.connect() as conn:
        task_id, _ = _seed_task_with_open_pr(conn, kb, monkeypatch, now)
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, current_run_id=NULL WHERE id=?", (task_id,))
        conn.commit()
        if later_second:
            clock["now"] += 2
        assert kb.requeue_task(conn, task_id, actor="operator", reason="legacy") == (True, None)
        conn.execute(
            "UPDATE task_events SET payload=json_remove(payload, '$.after_comment_id', '$.pr_comment_id') "
            "WHERE task_id=? AND kind='requeued'", (task_id,),
        )
        conn.commit()
        assert kbd.check_respawn_guard(conn, task_id) is None


def test_pr_intent_has_one_event_id_ordering_seam():
    """PR identity comes only from comments; no guessed comment/event join."""
    import ast
    import inspect
    source = inspect.getsource(kbd.check_respawn_guard)
    intent = inspect.getsource(kb._unused_operator_intent_after_pr)
    tree = ast.parse(source + "\n" + intent)
    sql_literals = [node.value.lower() for node in ast.walk(tree)
                    if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    assert source.count("_unused_operator_intent_after_pr(conn, task_id)") == 1
    assert "after_comment_id" in intent and "s.id > i.id" in intent
    assert "json_type(i.payload, '$.after_comment_id') IS NULL AND i.created_at >= ?" in intent
    assert not any("kind = 'commented'" in value for value in sql_literals)
    assert not any("join task_comments" in value or "join task_events" in value
                   for value in sql_literals)


def test_guard_stuck_age_survives_progress_comment_during_real_dispatch(kanban_home, monkeypatch):
    import hermes_cli.profiles as profmod

    now = int(time.time())
    monkeypatch.setattr(profmod, "profile_exists", lambda name: name == "alice")
    monkeypatch.setattr(kb, "_query_github_pr_state", lambda *args: "OPEN")
    with kb.connect() as conn:
        plain = kb.create_task(conn, title="no comment", assignee="alice")
        noted = kb.create_task(conn, title="progress comment", assignee="alice")
        for tid in (plain, noted):
            kb.add_comment(conn, tid, "qa", "https://github.com/o/r/pull/9")
        spawn = lambda *args, **kw: (_ for _ in ()).throw(AssertionError("guarded card spawned"))
        first = kbd.dispatch_once(conn, spawn_fn=spawn)
        assert {plain, noted} <= {tid for tid, reason in first.respawn_guarded if reason == "active_pr"}
        conn.execute("UPDATE task_events SET created_at=? WHERE kind='respawn_guarded'", (now - 1861,))
        conn.commit()
        kb.add_comment(conn, noted, "qa", "Progress only; same PR")
        second = kbd.dispatch_once(conn, spawn_fn=spawn)
        assert {plain, noted} <= {tid for tid, reason in second.respawn_guarded if reason == "active_pr"}
        stuck = kb.respawn_guard_stuck_tasks(conn, now=now)
        assert {plain, noted} == {row["task_id"] for row in stuck}
        assert all(row["guarded_seconds"] >= 1861 for row in stuck)
        assert kb.requeue_task(conn, noted, actor="operator", reason="resume") == (True, None)
        assert {row["task_id"] for row in kb.respawn_guard_stuck_tasks(conn, now=now)} == {plain}


def test_guard_stuck_recovery_command_runs_on_each_board(kanban_home, monkeypatch):
    import shlex
    kb.create_board("secondary")
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    now = int(time.time())
    for board in ("default", "secondary"):
        with kb.connect_closing(board=board) as conn:
            tid = kb.create_task(conn, title="stuck", assignee="alice")
            kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
            conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='respawn_guarded'", (now - 1861, tid))
            kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
            item, = kb.respawn_guard_stuck_tasks(conn, board=board, now=now)
            command = shlex.split(item["clear_verb"].replace("<reason>", "continue PR"))
            assert command[:4] == ["hermes", "kanban", "--board", board]
        result = subprocess.run(
            [sys.executable, "-m", "hermes_cli.main", *command[1:]],
            cwd=Path(__file__).resolve().parents[2], env=os.environ.copy(),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        with kb.connect_closing(board=board) as conn:
            assert kb.list_events(conn, tid)[-1].kind == "requeued"
            assert kb.respawn_guard_stuck_tasks(conn, board=board, now=now) == []


def test_guard_stuck_recovery_command_has_one_renderer():
    import ast
    import inspect
    from gateway import kanban_watchers
    for module in (kb, kanban_watchers):
        tree = ast.parse(inspect.getsource(module))
        builders = [node for node in ast.walk(tree) if isinstance(node, ast.JoinedStr)
                    and node.values and isinstance(node.values[0], ast.Constant)
                    and isinstance(node.values[0].value, str)
                    and node.values[0].value.startswith("hermes kanban ")]
        assert all(any(isinstance(parent, ast.FunctionDef) and parent.name == "render_operator_command"
                       and node in ast.walk(parent) for parent in ast.walk(tree)
                       if isinstance(parent, ast.FunctionDef)) for node in builders)


@pytest.mark.parametrize("status", ["ready", "review"])
def test_prior_worker_claim_rejections_page_after_continuous_15_minutes(kanban_home, status):
    now = int(time.time())
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="recycled PID", assignee="alice")
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
        refusal = {"reason": "prior_worker_still_alive", "prev_pid": 42}
        if status == "review":
            refusal["source_status"] = "review"
        kb._append_event(conn, tid, "claim_rejected", refusal)
        conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='claim_rejected'", (now - 901, tid))
        kb._append_event(conn, tid, "claim_rejected", refusal)
        assert not any(x["reason"] == "prior_worker_still_alive"
                       for x in kb.respawn_guard_stuck_tasks(conn, now=now - 2))
        stuck = kb.respawn_guard_stuck_tasks(conn, now=now)
        assert [(x["task_id"], x["reason"]) for x in stuck] == [(tid, "prior_worker_still_alive")]
        assert stuck[0]["prev_pid"] == 42
        assert stuck[0]["status"] == status  # drives the REVIEW/READY page wording
        assert stuck[0]["clear_verb"] == kb.render_operator_command("default", "show", tid)
        kb._append_event(conn, tid, "claimed", {"lock": "new"})
        assert kb.respawn_guard_stuck_tasks(conn, now=now) == []


def test_prior_worker_page_requires_current_claim_door(kanban_home):
    now = int(time.time())
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="changed lane", assignee="alice")
        kb._append_event(conn, tid, "claim_rejected", {"reason": "prior_worker_still_alive"})
        conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='claim_rejected'", (now - 901, tid))
        conn.execute("UPDATE tasks SET status='review' WHERE id=?", (tid,))
        assert kb.respawn_guard_stuck_tasks(conn, now=now) == []
        kb._append_event(conn, tid, "claim_rejected", {
            "reason": "prior_worker_still_alive", "source_status": "review",
        })
        assert kb.respawn_guard_stuck_tasks(conn, now=now) == []


@pytest.mark.parametrize("status", ["ready", "review"])
def test_active_pr_stuck_page_is_ready_lane_only(kanban_home, status):
    """active_pr is a ready-door respawn guard; a review-lane card must not page it."""
    now = int(time.time())
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="guarded", assignee="alice")
        conn.execute("UPDATE tasks SET status=? WHERE id=?", (status, tid))
        kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
        conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='respawn_guarded'", (now - 1860, tid))
        kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
        stuck = [x for x in kb.respawn_guard_stuck_tasks(conn, now=now) if x["reason"] == "active_pr"]
        assert [x["task_id"] for x in stuck] == ([tid] if status == "ready" else [])


def test_respawn_guard_stuck_threshold_and_reset(kanban_home):
    now = int(time.time())
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="stuck", assignee="alice")
        kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
        conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='respawn_guarded'", (now - 1860, tid))
        kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
        assert kb.respawn_guard_stuck_tasks(conn, now=now - 120) == []
        stuck = kb.respawn_guard_stuck_tasks(conn, now=now)
        assert [x["task_id"] for x in stuck] == [tid]
        assert stuck[0]["clear_verb"] == kb.render_operator_command("default", "requeue", tid, "<reason>")
        kb._append_event(conn, tid, "requeued", {"actor": "operator", "reason": "retry"})
        assert kb.respawn_guard_stuck_tasks(conn, now=now) == []



def test_respawn_guard_stuck_carries_last_run_outcome(kanban_home):
    """r19 (t_f1af5dcd): the active_pr page picks REQUEUE vs LAND from the
    card's last ended run, so the probe must report it."""
    now = int(time.time())
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="timed out mid-PR", assignee="alice")
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        conn.execute("UPDATE task_runs SET outcome='timed_out', status='timed_out', ended_at=? "
                     "WHERE id=?", (now - 4000, run_id))
        conn.execute("UPDATE tasks SET status='ready', claim_lock=NULL, current_run_id=NULL "
                     "WHERE id=?", (tid,))
        conn.commit()
        fresh = kb.create_task(conn, title="never ran", assignee="alice")
        for t in (tid, fresh):
            kb._append_event(conn, t, "respawn_guarded", {"reason": "active_pr",
                                                          "pr": "https://github.com/o/r/pull/9"})
            conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND "
                         "kind='respawn_guarded'", (now - 1861, t))
            kb._append_event(conn, t, "respawn_guarded", {"reason": "active_pr",
                                                          "pr": "https://github.com/o/r/pull/9"})
        conn.commit()
        got = {x["task_id"]: x for x in kb.respawn_guard_stuck_tasks(conn, now=now)}
        assert got[tid]["last_outcome"] == "timed_out"
        assert got[tid]["pr"] == "https://github.com/o/r/pull/9"
        assert got[fresh]["last_outcome"] is None


def test_respawn_guard_stuck_carries_newest_hold(kanban_home):
    """t_5a9deed5: the gateway lands a mergeable hold instead of paging, so the
    probe reports the NEWEST guard event's hold + merge_state."""
    now = int(time.time())
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="green PR", assignee="alice")
        kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr", "hold": "PR merge state unknown"})
        conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='respawn_guarded'", (now - 1860, tid))
        kb._append_event(conn, tid, "respawn_guarded", {
            "reason": "active_pr", "pr": "https://github.com/o/r/pull/9",
            "hold": kb.RESPAWN_GUARD_HOLD_MERGEABLE, "merge_state": "CLEAN"})
        conn.commit()
        (item,) = kb.respawn_guard_stuck_tasks(conn, now=now)
        assert item["hold"] == kb.RESPAWN_GUARD_HOLD_MERGEABLE
        assert item["merge_state"] == "CLEAN"


def test_operator_requeue_kinds_constant_matches_verbs_that_emit_them():
    """Every kind in the override set is actually emitted by kanban_db (no dead entries),
    and every operator requeue verb's event kind is in the set (no missing entries)."""
    import inspect
    src = inspect.getsource(kb)
    for kind in kb._RESPAWN_GUARD_OPERATOR_REQUEUE_KINDS:
        assert f'"{kind}"' in src, f"{kind!r} is in the override set but nothing emits it"
    # Verbs a human runs to send a task back toward the queue, and the event each appends.
    verb_kinds = {
        "unblock_task": "unblocked",
        "request_changes": "changes_requested",
        "triage_resolve_task": "triage_resolved",
        "reopen_task": "reopened",
        "requeue_task": "requeued",
    }
    for fn, kind in verb_kinds.items():
        assert hasattr(kb, fn), fn
        assert kind in kb._RESPAWN_GUARD_OPERATOR_REQUEUE_KINDS, f"{fn} emits {kind!r} which is not an override"


# ---------------------------------------------------------------------------
# Stale ``last_failure_error`` must not poison the respawn guard (2026-09-09,
# hermes-fork t_53316ee6: a 429 stamped by a rate-limited run stayed on the
# column after a LATER run ended ``review_requested`` and the card was
# review-reopened; ``dispatch`` deferred it as ``blocker_auth`` every tick until
# an operator NULLed the column by hand).
# ---------------------------------------------------------------------------


def _seed_quota_failure(conn, *, now, error="HTTP 429: usage limit reached"):
    """A task whose latest run failed with a quota error stamped on the task.

    ``spawn_failed``, not ``crashed``: upstream 3899401aa68 (#117097) treats a
    crashed run's error as the worker's last OUTPUT (context, not a diagnosis),
    so only a non-crash failure carries the blocker diagnosis these tests pin."""
    tid = kb.create_task(conn, title="quota-stale", assignee="a")
    kb.claim_task(conn, tid)
    run_id = kb.get_task(conn, tid).current_run_id
    conn.execute(
        "UPDATE task_runs SET outcome='spawn_failed', status='failed', "
        "ended_at=?, error=? WHERE id=?",
        (now, error, run_id),
    )
    conn.execute(
        "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
        "claim_expires=NULL, worker_pid=NULL, last_failure_error=? WHERE id=?",
        (error, tid),
    )
    conn.commit()
    return tid


def test_respawn_guard_blocker_auth_defers_fresh_error(kanban_home, monkeypatch):
    """Control: a quota error from the latest run, inside the cooldown, with no
    requeue event after it, still defers as ``blocker_auth``."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = _seed_quota_failure(conn, now=now)
        monkeypatch.setattr(kb.time, "time", lambda: now + 30)
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"
        assert kbd.check_respawn_guard(conn, tid, lane="review") == "blocker_auth"


def test_respawn_guard_ignores_error_superseded_by_later_run(kanban_home, monkeypatch):
    """The founding case: a later run ended ``review_requested`` (not a failure),
    so the stamped 429 belongs to history and must not defer the spawn."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = _seed_quota_failure(conn, now=now)
        with kb.write_txn(conn):
            conn.execute(
                "INSERT INTO task_runs (task_id, profile, status, outcome, "
                "started_at, ended_at) VALUES (?, 'a', 'review_requested', "
                "'review_requested', ?, ?)",
                (tid, now + 5, now + 10),
            )
        monkeypatch.setattr(kb.time, "time", lambda: now + 30)
        assert kb.get_task(conn, tid).last_failure_error  # still stamped
        assert kbd.check_respawn_guard(conn, tid) is None
        assert kbd.check_respawn_guard(conn, tid, lane="review") is None


@pytest.mark.parametrize(
    "kind", ["status", "promoted", "review_reopened", "changes_requested",
             "triage_resolved", "reopened", "assigned", "model_override_set"],
)
def test_respawn_guard_ignores_error_after_requeue_event(kanban_home, monkeypatch, kind):
    """An explicit requeue / lane-change event AFTER the failure means the error
    is stale — the task was deliberately put back, spawn it."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = _seed_quota_failure(conn, now=now)
        monkeypatch.setattr(kb.time, "time", lambda: now + 20)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, kind, None)
        monkeypatch.setattr(kb.time, "time", lambda: now + 30)
        assert kbd.check_respawn_guard(conn, tid) is None


def test_respawn_guard_ignores_requeue_event_before_failure(kanban_home, monkeypatch):
    """Mutation control for the event rule: a requeue event OLDER than the
    failure does not unstick it."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = _seed_quota_failure(conn, now=now)
        monkeypatch.setattr(kb.time, "time", lambda: now - 20)
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "review_reopened", None)
        monkeypatch.setattr(kb.time, "time", lambda: now + 30)
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"


def test_respawn_guard_blocker_auth_is_age_bound(kanban_home, monkeypatch):
    """A quota/auth error older than the provider cooldown is not a blocker:
    the guard allows a probe, so the breaker can actually accumulate failures
    instead of the task parking forever."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = _seed_quota_failure(conn, now=now)
        monkeypatch.setattr(kb.time, "time", lambda: now + 299)
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"
        monkeypatch.setattr(kb.time, "time", lambda: now + 300)
        assert kbd.check_respawn_guard(conn, tid) is None

        # An explicit next_eligible_at wins over the derived age bound.
        conn.execute(
            "UPDATE tasks SET next_eligible_at=? WHERE id=?", (now + 900, tid),
        )
        conn.commit()
        monkeypatch.setattr(kb.time, "time", lambda: now + 600)
        assert kbd.check_respawn_guard(conn, tid) == "blocker_auth"
        monkeypatch.setattr(kb.time, "time", lambda: now + 900)
        assert kbd.check_respawn_guard(conn, tid) is None


@pytest.mark.parametrize("kind", ["model_override_set", "assigned"])
def test_rate_limit_cooldown_resets_on_lane_change(kanban_home, monkeypatch, kind):
    """SCOPE ADD: set-model / reassign after a rate-limited run resets the
    cooldown — the quota wall belonged to the OLD provider lane."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="rl-lane", assignee="a")
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='rate_limited', status='rate_limited', "
            "ended_at=? WHERE id=?",
            (now, run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
            "claim_expires=NULL, worker_pid=NULL, last_failure_error=?, "
            "next_eligible_at=? WHERE id=?",
            ("pid 1 exited rate-limited (quota wall) — requeued", now + 300, tid),
        )
        conn.commit()
        monkeypatch.setattr(kb.time, "time", lambda: now + 100)
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"

        # Lane change via the real verbs (they emit the events).
        if kind == "model_override_set":
            assert kb.set_model_override(conn, tid, "other-model", "other-provider")
        else:
            assert kb.reassign_task(conn, tid, "b")
        monkeypatch.setattr(kb.time, "time", lambda: now + 101)
        assert kbd.check_respawn_guard(conn, tid) is None
        # ...and the stale rate-limit text must not fall through to blocker_auth.
        assert kbd.check_respawn_guard(conn, tid, lane="review") is None


def test_rate_limit_cooldown_ignores_lane_change_before_run(kanban_home, monkeypatch):
    """Mutation control: a model change BEFORE the rate-limited run is not a reset."""
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="rl-lane-old", assignee="a")
        monkeypatch.setattr(kb.time, "time", lambda: now - 50)
        assert kb.set_model_override(conn, tid, "other-model", "other-provider")
        kb.claim_task(conn, tid)
        run_id = kb.get_task(conn, tid).current_run_id
        conn.execute(
            "UPDATE task_runs SET outcome='rate_limited', status='rate_limited', "
            "ended_at=? WHERE id=?",
            (now, run_id),
        )
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
            "claim_expires=NULL, worker_pid=NULL, next_eligible_at=? WHERE id=?",
            (now + 300, tid),
        )
        conn.commit()
        monkeypatch.setattr(kb.time, "time", lambda: now + 100)
        assert kbd.check_respawn_guard(conn, tid) == "rate_limit_cooldown"


def test_dispatch_respawn_guard_detail_names_error_and_age(kanban_home, monkeypatch):
    """``dispatch`` surfaces WHICH error text deferred the task and WHEN it was
    recorded / becomes eligible, on the result and on the ``respawn_guarded``
    event, so staleness is visible without opening the DB."""
    import hermes_cli.profiles as profmod

    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    monkeypatch.setenv("HERMES_KANBAN_RATE_LIMIT_COOLDOWN_SECONDS", "300")
    now = 5_000_000
    with kb.connect() as conn:
        tid = _seed_quota_failure(conn, now=now, error="HTTP 429: usage limit reached")
        monkeypatch.setattr(kb.time, "time", lambda: now + 30)
        res = kbd.dispatch_once(conn, spawn_fn=lambda task, ws: None)
        assert res.respawn_guarded == [(tid, "blocker_auth")]
        detail = res.respawn_guard_details[tid]
        assert detail["error"] == "HTTP 429: usage limit reached"
        assert detail["recorded_at"] == now
        assert detail["eligible_at"] == now + 300
        ev = conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='respawn_guarded' "
            "ORDER BY id DESC LIMIT 1", (tid,),
        ).fetchone()
        payload = json.loads(ev["payload"])
        assert payload["reason"] == "blocker_auth"
        assert payload["error"] == "HTTP 429: usage limit reached"
        assert payload["recorded_at"] == now
        assert payload["eligible_at"] == now + 300


def test_prior_worker_page_names_the_latest_rejections_pid(kanban_home):
    """FleetReview P2 backfill #26: the page names the LATEST refusal's PID, not MAX(pid)."""
    now = int(time.time())
    with kb.connect() as conn:
        tid = kb.create_task(conn, title="pid moved", assignee="alice")
        kb._append_event(conn, tid, "claim_rejected",
                         {"reason": "prior_worker_still_alive", "prev_pid": 99})
        conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='claim_rejected'",
                     (now - 901, tid))
        kb._append_event(conn, tid, "claim_rejected",
                         {"reason": "prior_worker_still_alive", "prev_pid": 42})
        stuck = [x for x in kb.respawn_guard_stuck_tasks(conn, now=now)
                 if x["reason"] == "prior_worker_still_alive"]
        assert [x["prev_pid"] for x in stuck] == [42]


@pytest.mark.parametrize("head,owned", [
    ("daedalus/t_0000abcd-fix", True),       # owner position names this card
    ("wt/t_0000abcd", True),
    ("feature/foo", False),                  # no card id: mention, not ownership
    ("alice/fix-t_0000abcd", False),         # id in the topic only
    ("daedalus/t_11111111-fix", False),      # another card's branch
    (None, False),                           # head unknown
])
def test_pr_owned_by_card_requires_positive_owner(head, owned, monkeypatch):
    """Prism #1545 cd0457757028: an automatic land-request needs the PR's head
    branch to name THIS card; a mentioned or unknown PR is not ownership."""
    monkeypatch.setattr(kb, "_PR_HEAD_REF_CACHE", {} if head is None else {("o/r", 7): head})
    assert kb._pr_owned_by_card("O/R", 7, "t_0000abcd") is owned


def test_respawn_guard_stuck_reports_pr_owned_only_when_recorded(kanban_home):
    now = int(time.time())
    with kb.connect() as conn:
        owned = kb.create_task(conn, title="own PR", assignee="alice")
        legacy = kb.create_task(conn, title="pre-fix event", assignee="alice")
        for tid, extra in ((owned, {"pr_owned": True}), (legacy, {})):
            kb._append_event(conn, tid, "respawn_guarded", {"reason": "active_pr"})
            conn.execute("UPDATE task_events SET created_at=? WHERE task_id=? AND kind='respawn_guarded'",
                         (now - 1860, tid))
            kb._append_event(conn, tid, "respawn_guarded", {
                "reason": "active_pr", "pr": "https://github.com/o/r/pull/9",
                "hold": kb.RESPAWN_GUARD_HOLD_MERGEABLE, **extra})
        conn.commit()
        got = {i["task_id"]: i for i in kb.respawn_guard_stuck_tasks(conn, now=now)}
        assert got[owned]["pr_owned"] is True
        assert got[legacy]["pr_owned"] is False



def test_archive_running_task_terminates_worker(kanban_home, monkeypatch):
    """``archive_task`` on a *running* task must actually signal its host-local
    worker process, not just null ``worker_pid`` in the DB (#76196: a worker
    kept running past its own archive and could still push/complete work
    against a task nothing tracks anymore). The termination outcome is
    auditable via the ``archive_worker_terminated`` event (the fork's name for
    upstream's ``archive_worker_termination``; the fork's archive path also
    carries the owner-window verdict and ``workspace_kept``)."""
    import json

    with kbc.connect() as conn:
        t = kb.create_task(conn, title="x", assignee="a")
        host = kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, t, claimer=f"{host}:worker")
        # A verified spawn: an uncaptured fingerprint would (correctly) refuse the signal.
        monkeypatch.setattr(kbd, "_process_fingerprint", lambda _pid: "boot:1|777")
        kbd._set_worker_pid(conn, t, 54321)

        monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
        signalled = []
        assert kb.archive_task(
            conn, t, signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True

        assert signalled and signalled[0][0] == 54321

        row = conn.execute(
            "SELECT payload FROM task_events "
            "WHERE task_id = ? AND kind = 'archive_worker_terminated'",
            (t,),
        ).fetchone()
        payload = json.loads(row["payload"])
        assert payload["prev_pid"] == 54321
        assert payload["host_local"] is True
        assert payload["termination_attempted"] is True
        assert payload["terminated"] is True
        assert kb.get_task(conn, t).status == "archived"


def test_archive_non_running_task_does_not_attempt_termination(kanban_home):
    """A never-claimed (``triage``/``ready``/``done``) task has no live worker:
    ``archive_task`` must not signal anything, and no termination event is
    recorded — only for tasks that were actually ``running`` at archive time."""
    with kbc.connect() as conn:
        t = kb.create_task(conn, title="x", assignee="a")
        signalled = []
        assert kb.archive_task(
            conn, t, signal_fn=lambda pid, sig: signalled.append((pid, sig)),
        ) is True
        assert signalled == []
        row = conn.execute(
            "SELECT 1 FROM task_events "
            "WHERE task_id = ? AND kind = 'archive_worker_terminated'",
            (t,),
        ).fetchone()
        assert row is None
