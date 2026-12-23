"""Tests for stuck-session loop detection (#7536).

When a session is active across 3+ consecutive gateway restarts (the agent
gets stuck, gateway restarts, same session gets stuck again), the session
is auto-suspended on startup so the user gets a clean slate.
"""

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from tests.gateway.restart_test_helpers import make_restart_runner
from tests.lock_contention import ContentionObservedLock
from tests.waiting import wait_until


@pytest.fixture
def runner_with_home(tmp_path, monkeypatch):
    """Create a runner with a writable HERMES_HOME."""
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    runner, _adapter = make_restart_runner()
    return runner, tmp_path


class TestStuckLoopDetection:

    def test_increment_creates_file(self, runner_with_home):
        runner, home = runner_with_home
        runner._increment_restart_failure_counts({"session:a", "session:b"})
        path = home / runner._STUCK_LOOP_FILE
        assert path.exists()
        counts = json.loads(path.read_text())
        assert counts["session:a"] == 1
        assert counts["session:b"] == 1


    def test_suspend_at_threshold(self, runner_with_home):
        runner, _home = runner_with_home
        # Simulate 3 restarts with session:a active each time
        for _ in range(3):
            runner._increment_restart_failure_counts({"session:a"})

        # Create a mock session entry
        mock_entry = MagicMock()
        mock_entry.suspended = False
        runner.session_store._entries = {"session:a": mock_entry}
        runner.session_store._save = MagicMock()

        suspended = runner._suspend_stuck_loop_sessions()
        assert suspended == 1
        assert mock_entry.suspended is True

    def test_no_suspend_below_threshold(self, runner_with_home):
        runner, _home = runner_with_home
        runner._increment_restart_failure_counts({"session:a"})
        runner._increment_restart_failure_counts({"session:a"})
        # Only 2 restarts — below threshold of 3

        mock_entry = MagicMock()
        mock_entry.suspended = False
        runner.session_store._entries = {"session:a": mock_entry}

        suspended = runner._suspend_stuck_loop_sessions()
        assert suspended == 0
        assert mock_entry.suspended is False

    def test_concurrent_clears_do_not_resurrect_each_others_counter(self, runner_with_home, monkeypatch):
        """Two sessions completing at once each clear their counter; neither may rewrite the other's
        stale snapshot (race audit lostupdate-6: a resurrected counter can later auto-suspend a healthy session)."""
        import gateway.stuck_loop_counts as counts_module
        import utils
        runner, home = runner_with_home
        path = home / runner._STUCK_LOOP_FILE
        counts_lock = ContentionObservedLock()
        monkeypatch.setattr(counts_module, "_COUNTS_LOCK", counts_lock)
        path.write_text(json.dumps({"session:a": 2, "session:b": 2}))
        reads = []
        second_read = threading.Event()
        real_read_text = Path.read_text

        def counting_read_text(self, *args, **kwargs):
            if self == path:
                reads.append(self)
                if len(reads) == 2:
                    second_read.set()
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", counting_read_text)
        real_write = utils.atomic_json_write
        first_write = threading.Event()

        def parked_write(target, data, **kwargs):
            if not first_write.is_set():
                first_write.set()
                # Unserialized clears let the other session read the not-yet-rewritten file here;
                # serialized ones are seen blocking on the counters lock instead.
                wait_until(lambda: second_read.is_set() or counts_lock.contended.is_set(),
                           what="the other clear read the file or blocked on the counters lock")
            return real_write(target, data, **kwargs)

        monkeypatch.setattr(utils, "atomic_json_write", parked_write)

        async def complete_both():
            await asyncio.gather(
                runner._clear_restart_failure_count("session:a"),
                runner._clear_restart_failure_count("session:b"),
            )

        asyncio.run(complete_both())
        remaining = json.loads(real_read_text(path)) if path.exists() else {}
        assert remaining == {}


class TestResetStuckLoopCounts:
    """The set-based reset used by the clean-drain path (#7536 false-suspend fix).

    Distinct from the singular ``_clear_restart_failure_count`` (drops the whole
    entry on a successful turn): this resets the COUNT axis for a set of
    drained-clean sessions while preserving the separate replay-loop breaker's
    state (``replay_marks``/``armed``).
    """

    def test_reset_clears_plain_count(self, runner_with_home):
        runner, home = runner_with_home
        runner._increment_restart_failure_counts({"session:a", "session:b"})
        runner._increment_restart_failure_counts({"session:a", "session:b"})
        # session:a drained cleanly this restart → its count resets to 0.
        runner._reset_stuck_loop_counts({"session:a"})
        counts = json.loads((home / runner._STUCK_LOOP_FILE).read_text())
        assert "session:a" not in counts  # pruned (no replay state, count 0)
        assert counts["session:b"] == 2  # untouched

    def test_reset_preserves_replay_state(self, runner_with_home):
        runner, home = runner_with_home
        # Seed an entry that also carries replay-loop breaker state.
        path = home / runner._STUCK_LOOP_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "session:a": {"count": 2, "replay_marks": [123.0], "armed": True},
        }))
        runner._reset_stuck_loop_counts({"session:a"})
        counts = json.loads(path.read_text())
        # Count reset, but replay-breaker state (the SEPARATE mechanism) kept.
        assert counts["session:a"]["count"] == 0
        assert counts["session:a"]["replay_marks"] == [123.0]
        assert counts["session:a"]["armed"] is True

    def test_reset_empty_set_is_noop(self, runner_with_home):
        runner, home = runner_with_home
        runner._increment_restart_failure_counts({"session:a"})
        runner._reset_stuck_loop_counts(set())
        counts = json.loads((home / runner._STUCK_LOOP_FILE).read_text())
        assert counts["session:a"] == 1

    def test_reset_missing_key_no_crash(self, runner_with_home):
        runner, home = runner_with_home
        # No file / unknown key — must not crash.
        runner._reset_stuck_loop_counts({"nonexistent"})
        runner._increment_restart_failure_counts({"session:a"})
        runner._reset_stuck_loop_counts({"nonexistent"})
        counts = json.loads((home / runner._STUCK_LOOP_FILE).read_text())
        assert counts["session:a"] == 1


class TestSuccessfulTurnResetsStuckLoopCount:
    """2026-07-10 live incident: a healthy long-running session was busy at
    3 consecutive gateway restarts (other sessions deploying), each drain
    timed out, the counter marched 1→2→3 despite the session completing
    real turns between restarts, and _suspend_stuck_loop_sessions falsely
    suspended it — surfacing as "Session automatically reset ... history
    cleared".

    Contract: a successful turn is affirmative proof the session is NOT
    stuck; the post-turn gate (_apply_post_turn_resume_gate, non-initiator
    branch) must drop the session's stuck-loop entry, restoring the
    original _clear_restart_failure_count contract whose call site was
    lost in the F2-breaker refactor.
    """

    def _gate_runner(self, runner):
        """Wire the minimal collaborators the post-turn gate touches."""
        runner.session_store = MagicMock()
        runner._consume_restart_initiated_breadcrumb = lambda _sk: False
        return runner

    def test_incident_sequence_no_false_suspend(self, runner_with_home):
        """Interrupt, interrupt, SUCCESSFUL TURN, interrupt — must NOT
        suspend (pre-fix: count reached 3 because success didn't reset)."""
        runner, home = runner_with_home
        self._gate_runner(runner)
        sk = "agent:main:discord:thread:kanban:kanban"

        runner._increment_restart_failure_counts({sk})   # restart 1
        runner._increment_restart_failure_counts({sk})   # restart 2

        # A real turn completes between restarts (the kanban session did
        # this repeatedly — 653s turns finishing fine).
        runner._apply_post_turn_resume_gate(sk)

        runner._increment_restart_failure_counts({sk})   # restart 3

        mock_entry = MagicMock()
        mock_entry.suspended = False
        runner.session_store._entries = {sk: mock_entry}
        runner.session_store._save = MagicMock()

        suspended = runner._suspend_stuck_loop_sessions()
        assert suspended == 0, (
            "healthy session falsely suspended: successful turn did not "
            "reset the stuck-loop count"
        )
        assert mock_entry.suspended is False

    def test_gate_clears_count_for_non_initiator(self, runner_with_home):
        runner, home = runner_with_home
        self._gate_runner(runner)
        sk = "session:worked"
        runner._increment_restart_failure_counts({sk})
        runner._increment_restart_failure_counts({sk})

        runner._apply_post_turn_resume_gate(sk)

        path = home / runner._STUCK_LOOP_FILE
        if path.exists():
            counts = json.loads(path.read_text())
            assert sk not in counts
        # else: file pruned entirely — also correct

    def test_gate_keeps_count_for_restart_initiator(self, runner_with_home):
        """A turn whose only outcome was ANOTHER restart is loop progress,
        not work progress — the count must survive (F2 contract)."""
        runner, home = runner_with_home
        self._gate_runner(runner)
        sk = "session:restarter"
        runner._increment_restart_failure_counts({sk})
        runner._session_initiated_restart[sk] = True

        runner._apply_post_turn_resume_gate(sk)

        counts = json.loads((home / runner._STUCK_LOOP_FILE).read_text())
        assert sk in counts
        assert counts[sk]["count"] == 1

    def test_genuinely_stuck_session_still_suspended(self, runner_with_home):
        """The detector's purpose survives: 3 interruptions with NO
        successful turn between them still suspends."""
        runner, home = runner_with_home
        self._gate_runner(runner)
        sk = "session:stuck"
        for _ in range(3):
            runner._increment_restart_failure_counts({sk})

        mock_entry = MagicMock()
        mock_entry.suspended = False
        runner.session_store._entries = {sk: mock_entry}
        runner.session_store._save = MagicMock()

        assert runner._suspend_stuck_loop_sessions() == 1
        assert mock_entry.suspended is True
