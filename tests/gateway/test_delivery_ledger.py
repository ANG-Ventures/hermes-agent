"""Tests for the gateway delivery-obligation ledger (gateway/delivery_ledger.py).

State machine, dead-owner claiming, attempts cap, stale cutoff, retention,
id stability, and the startup redelivery sweep's contract:
- pending rows redeliver plainly (send never started, no dup risk)
- attempting/failed rows carry the recovered-reply marker (honest
  at-least-once; ambiguity is labeled, never silently resent)
- rows owned by a LIVE process are never claimed
- poison rows abandon at the attempts cap / stale cutoff
"""

import os
import threading
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pathlib import Path

from gateway import delivery_ledger as dl
from gateway.run import GatewayRunner
from persistence.authority.coordination import OBLIGATION_MAX_ROWS, OBLIGATION_RETENTION_SECONDS
from persistence.authority.undelivered import OBLIGATION_MAX_UNDELIVERED_ROWS
from persistence.sqlite.gateway._delivery_ledger import _prune_unlocked
from persistence_assembly import profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.gateway.fixtures.resends import redeliver_failed
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


@pytest.fixture(autouse=True)
def _fresh_db(tmp_path, monkeypatch):
    """Isolated state.db per test (autouse HERMES_HOME isolation already
    redirects get_hermes_home; make the redirect explicit and per-test)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(dl, "_scope", lambda: profile_scope(home=home))
    yield


def _record(oid="ob-1", session_key="agent:main:slack:channel:C1", **kw):
    dl.record_obligation(
        obligation_id=oid,
        session_key=session_key,
        platform=kw.get("platform", "slack"),
        chat_id=kw.get("chat_id", "C1"),
        thread_id=kw.get("thread_id", "171.001"),
        content=kw.get("content", "the final answer"),
        adapter_profile=kw.get("adapter_profile"),
        **({"routing_metadata": kw["routing_metadata"]} if "routing_metadata" in kw else {}),
    )


def _holder():
    """The holder of the ledger's store, for rows the tests read or force by hand."""
    return raw_holder(storage_handle(dl._scope().profile_dir))


def _execute(sql, params=()):
    _holder()._execute_write(lambda conn: conn.execute(sql, params))


def _row(oid):
    with _holder()._read_ctx() as conn:
        r = conn.execute(
            """SELECT state, attempts, owner_pid, content, last_error, created_at
               FROM delivery_obligations WHERE obligation_id=?""",
            (oid,),
        ).fetchone()
    return None if r is None else {
        "state": r[0],
        "attempts": r[1],
        "owner_pid": r[2],
        "content": r[3],
        "last_error": r[4],
        "created_at": r[5],
    }


def _blocking_probe():
    """Return a blocking ledger call and an event-loop progress witness."""
    ledger_started = threading.Event()
    event_loop_progressed = threading.Event()
    blocked_event_loop = []

    def _slow_ledger_call(*args, **kwargs):
        ledger_started.set()
        # Generous timeout: a genuinely blocked loop can never set the event
        # (the witness coroutine cannot run), so a longer wait only guards
        # against loaded-CI scheduling flake, not against missing the bug.
        if not event_loop_progressed.wait(timeout=5.0):
            blocked_event_loop.append(True)

    async def _event_loop_witness():
        import asyncio

        deadline = asyncio.get_running_loop().time() + 10
        while not ledger_started.is_set():
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("ledger call never started")
            await asyncio.sleep(0)
        event_loop_progressed.set()

    return _slow_ledger_call, _event_loop_witness, blocked_event_loop


def _orphan(oid):
    """Make the row look like it belongs to a dead process."""
    _execute(
        "UPDATE delivery_obligations SET owner_pid=999999999, "
        "owner_started_at=1 WHERE obligation_id=?",
        (oid,),
    )


class TestSchemaMigration:
    def test_adds_adapter_profile_to_existing_ledger(self):
        _execute(
            """CREATE TABLE delivery_obligations (
                obligation_id TEXT PRIMARY KEY,
                session_key TEXT NOT NULL,
                platform TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                thread_id TEXT,
                content TEXT NOT NULL,
                state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                owner_pid INTEGER,
                owner_started_at INTEGER,
                last_error TEXT
            )"""
        )
        dl.mark_attempting("ob-1")  # the ledger's first use of the store's writer migrates the table
        with _holder()._read_ctx() as conn:
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(delivery_obligations)")
            }

        assert "adapter_profile" in columns


class TestObligationId:
    def test_stable_and_distinct(self):
        a = dl.compute_obligation_id("sk1", "msg1", "hello")
        assert a == dl.compute_obligation_id("sk1", "msg1", "hello")
        # Different thread (baked into session_key) → different id. This is
        # the cron-topic collision class from the earlier outbox attempt.
        assert a != dl.compute_obligation_id("sk1:threadB", "msg1", "hello")
        assert a != dl.compute_obligation_id("sk1", "msg2", "hello")
        assert a != dl.compute_obligation_id("sk1", "msg1", "other")


class TestSweep:
    def test_live_owner_rows_never_claimed(self):
        _record()  # owner = this (live) process
        assert dl.sweep_recoverable() == []

    def test_dead_owner_pending_claimed_without_marker(self):
        _record()
        _orphan("ob-1")
        claimed = dl.sweep_recoverable()
        assert len(claimed) == 1
        assert claimed[0]["needs_marker"] is False
        assert claimed[0]["attempts"] == 1
        # Claim re-stamps ownership: a second sweep in the same (live)
        # process must not double-claim.
        assert dl.sweep_recoverable() == []


class TestRuntimeFailedSweep:
    """A live gateway may reclaim only its own transient reconnect failures."""

    def test_claims_current_process_send_path_degraded_row(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")

        claimed = dl.sweep_failed_for_runtime("telegram")

        assert len(claimed) == 1
        assert claimed[0]["needs_marker"] is True
        assert claimed[0]["attempts"] == 1
        assert _row("ob-1")["state"] == "attempting"

    def test_permanent_failure_is_not_claimed(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "Forbidden: bot was blocked by the user")

        assert dl.sweep_failed_for_runtime("telegram", now=time.time() + 10_000) == []
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == 0

    def test_other_rejection_is_claimed_only_after_its_backoff(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "503 Service Unavailable")
        _execute("UPDATE delivery_obligations SET attempts=1, updated_at=1000.0 WHERE obligation_id='ob-1'")

        assert dl.sweep_failed_for_runtime("telegram", now=1000.0 + 60) == []
        assert dl.pending_retries(now=1000.0 + 60) == [
            {"platform": "telegram", "profile": "default", "not_before": 1000.0 + 120}]
        claimed = dl.sweep_failed_for_runtime("telegram", now=1000.0 + 121)
        assert [row["obligation_id"] for row in claimed] == ["ob-1"]
        assert claimed[0]["needs_marker"] is True
        assert _row("ob-1")["state"] == "attempting"

    def test_other_rejection_keeps_the_last_attempt_for_a_restart(self):
        """The in-process timer never spends the final budgeted attempt: an outage can outlast any
        backoff, and a row the timer abandoned would be lost for good (review on #91655)."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", "503 Service Unavailable")
        _execute("UPDATE delivery_obligations SET attempts=?, updated_at=1000.0 WHERE obligation_id='ob-1'",
                 (dl.MAX_ATTEMPTS - 1,))

        assert dl.sweep_failed_for_runtime("telegram", now=1000.0 + 10_000) == []
        assert dl.pending_retries(now=1000.0 + 10_000) == []
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == dl.MAX_ATTEMPTS - 1

    def test_reconnect_only_row_gets_a_timer_at_fixed_ages_of_the_reply(self):
        """The reader of PR 2381, A1: a reply that found the platform's API out of reach while its websocket
        stayed up was left `send_path_degraded` until the next reconnect, and none came. The timer sends it
        again at a few fixed ages of the reply. A claim released because the adapter was gone comes back with
        a fresh stamp and must not bring the timer back at once, or it would loop every tick."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        created = _row("ob-1")["created_at"]

        def timer():
            return [round(r["not_before"] - created) for r in dl.pending_retries()]

        assert timer() == [30]
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("telegram", spend=False)] == ["ob-1"]
        # The timer's claim found no adapter and gave the row back unsent, 31 s after the reply was saved.
        dl.release_runtime_claim("ob-1", "send_path_degraded")
        _execute("UPDATE delivery_obligations SET updated_at=? WHERE obligation_id='ob-1'", (created + 31,))
        assert timer() == [60] and _row("ob-1")["attempts"] == 0
        _execute("UPDATE delivery_obligations SET updated_at=? WHERE obligation_id='ob-1'", (created + 481,))
        assert timer() == []  # past the last age: a reconnect or a boot sends it, as before
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("telegram", now=created + 500)] == ["ob-1"]

    def test_the_timer_leaves_a_reconnect_only_rows_last_attempt_to_a_reconnect(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute("UPDATE delivery_obligations SET attempts=? WHERE obligation_id='ob-1'", (dl.MAX_ATTEMPTS - 1,))

        assert dl.pending_retries() == []
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("telegram")] == ["ob-1"]

    def test_claim_is_platform_scoped_and_not_reclaimed_while_attempting(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _record(
            oid="ob-2",
            session_key="agent:main:slack:channel:C2",
            platform="slack",
            chat_id="C2",
        )
        dl.mark_failed("ob-2", "send_path_degraded")

        claimed = dl.sweep_failed_for_runtime("telegram")

        assert [row["obligation_id"] for row in claimed] == ["ob-1"]
        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-2")["state"] == "failed"
        assert _row("ob-2")["attempts"] == 0

    def test_other_live_owner_is_not_claimed_or_abandoned(self, monkeypatch):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_pid=?, "
            "owner_started_at=?, attempts=? WHERE obligation_id=?",
            (12345, 101, dl.MAX_ATTEMPTS, "ob-1"),
        )
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (54321, 202))

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == dl.MAX_ATTEMPTS

    def test_unowned_row_is_not_claimed(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_pid=NULL, "
            "owner_started_at=NULL WHERE obligation_id=?",
            ("ob-1",),
        )

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"

    def test_missing_current_process_start_stamp_fails_closed(self, monkeypatch):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_started_at=NULL "
            "WHERE obligation_id=?",
            ("ob-1",),
        )
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (os.getpid(), None))

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"

    def test_same_pid_with_different_start_stamp_is_not_claimed(self, monkeypatch):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET owner_pid=?, owner_started_at=? "
            "WHERE obligation_id=?",
            (os.getpid(), 101, "ob-1"),
        )
        monkeypatch.setattr(dl, "_owner_stamp", lambda: (os.getpid(), 202))

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "failed"

    def test_profile_scope_never_claims_another_bot_identity(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _record(
            oid="ob-2",
            session_key="agent:reviewer:telegram:dm:C2",
            platform="telegram",
            chat_id="C2",
            adapter_profile="reviewer",
        )
        dl.mark_failed("ob-2", "send_path_degraded")

        claimed = dl.sweep_failed_for_runtime("telegram", profile="reviewer")

        assert [row["obligation_id"] for row in claimed] == ["ob-2"]
        assert claimed[0]["profile"] == "reviewer"
        assert _row("ob-1")["state"] == "failed"

    def test_current_owner_row_at_attempt_cap_is_abandoned(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _execute(
            "UPDATE delivery_obligations SET attempts=? WHERE obligation_id=?",
            (dl.MAX_ATTEMPTS, "ob-1"),
        )

        assert dl.sweep_failed_for_runtime("telegram") == []
        assert _row("ob-1")["state"] == "abandoned"

    def test_delivered_row_is_never_reclaimed_by_reconnect_sweep(self):
        """Idempotency: once delivered, a reconnect sweep must not re-send.

        Strongest form: the row previously failed with the allowlisted
        transient error and is force-restamped with that ``last_error`` even
        after delivery, so the ONLY guard standing between the sweep and a
        duplicate send is the ``state='delivered'`` filter itself.
        """
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")

        # First reconnect legitimately claims and (successfully) redelivers.
        assert len(dl.sweep_failed_for_runtime("telegram")) == 1
        dl.mark_delivered("ob-1")
        # Simulate a mark_delivered that leaves the retryable error string
        # behind: even then, a delivered row must never be reclaimed.
        _execute(
            "UPDATE delivery_obligations SET last_error=? "
            "WHERE obligation_id=?",
            ("send_path_degraded", "ob-1"),
        )

        assert dl.sweep_failed_for_runtime("telegram") == []
        row = _row("ob-1")
        assert row is not None
        assert row["state"] == "delivered"
        assert row["attempts"] == 1

    def test_current_owner_stale_row_is_abandoned(self):
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        now = time.time()
        _execute(
            "UPDATE delivery_obligations SET created_at=? WHERE obligation_id=?",
            (now - dl.STALE_AFTER_SECONDS - 1, "ob-1"),
        )

        assert dl.sweep_failed_for_runtime("telegram", now=now) == []
        assert _row("ob-1")["state"] == "abandoned"


class TestPrune:
    def test_old_delivered_rows_pruned(self):
        _record()
        dl.mark_delivered("ob-1")
        _execute(
            "UPDATE delivery_obligations SET updated_at=? WHERE obligation_id=?",
            (time.time() - OBLIGATION_RETENTION_SECONDS - 60, "ob-1"),
        )
        # Prune has no wrapper of its own: it runs inside the next record's write.
        _record(oid="ob-2", session_key="agent:main:slack:channel:C2")
        assert _row("ob-1") is None


_DEAD = "Unknown Channel 1566981483095261244 (deleted; cached 404 10003)"


def _insert(oid, state, *, created_at, updated_at=None, last_error=None, owner_pid=None, owner_started_at=None,
            attempts=2, platform="discord"):
    _ensure_table()
    _execute(
        """INSERT INTO delivery_obligations
           (obligation_id, session_key, platform, chat_id, thread_id, content, state, attempts,
            created_at, updated_at, owner_pid, owner_started_at, last_error, adapter_profile)
           VALUES (?, 'agent:main:discord:group:C9:U1', ?, 'C9', NULL, 'reply', ?, ?,
                   ?, ?, ?, ?, ?, 'default')""",
        (oid, platform, state, attempts, created_at, updated_at or created_at, owner_pid, owner_started_at, last_error))


def _ensure_table():
    """The ledger's first verb creates its table; a read is enough."""
    with dl._store() as store:
        store.coordination.list_obligation_owners()


def _states():
    with _holder()._read_ctx() as conn:
        return dict(conn.execute(
            "SELECT state, COUNT(*) FROM delivery_obligations GROUP BY state").fetchall())


def _prune(now):
    _holder()._execute_write(lambda conn: _prune_unlocked(conn, now))


def test_recording_a_reply_at_the_row_cap_reads_no_ledger_rows_under_the_write_lock():
    """t_eca3f175: every reply re-read the full table inside its transaction, and each row fetched hands the GIL
    over: 0.1 s of work held the state.db write lock for 3 s on a busy gateway."""
    now = time.time()
    for i in range(OBLIGATION_MAX_ROWS):
        _insert(f"de-{i:03d}", "delivered", created_at=now - 1000 + i)
    conn, fetched = _holder()._conn, []
    plain = conn.row_factory

    def counting(cursor, row):
        fetched.append(row)
        return plain(cursor, row) if plain else row

    conn.row_factory = counting
    try:
        _record("ob-new")
    finally:
        conn.row_factory = plain

    assert len(fetched) < 25  # the table step's column list and one row of counts, never the 500 rows
    assert _row("de-000") is None and _row("de-001") and _row("ob-new")
    assert sum(_states().values()) == OBLIGATION_MAX_ROWS


class TestUndeliveredBound:
    """t_c536210e: 328 abandoned + 80 failed rows (replies to deleted Discord channels) left room for
    only 92 delivered rows under the shared 500-row cap. Non-delivered rows get their own bound."""

    def test_undelivered_rows_cannot_crowd_out_the_delivered_window(self):
        now = time.time()
        for i in range(328):
            _insert(f"ab-{i}", "abandoned", created_at=now - 3600 - i, last_error=_DEAD)
        for i in range(80):
            _insert(f"fa-{i}", "failed", created_at=now - 600 - i, last_error=_DEAD)
        for i in range(150):
            _insert(f"de-{i}", "delivered", created_at=now - 60 - i)

        _prune(now)

        states = _states()
        assert states.get("delivered") == 150  # nothing delivered evicted to make room
        assert states.get("abandoned", 0) + states.get("failed", 0) <= OBLIGATION_MAX_UNDELIVERED_ROWS
        assert states.get("failed") == 80  # abandoned go first; failed rows may still be retried

    def test_undelivered_bound_evicts_oldest_abandoned_then_oldest_failed_never_in_flight(self):
        now = time.time()
        for i in range(OBLIGATION_MAX_UNDELIVERED_ROWS + 5):
            _insert(f"fa-{i:03d}", "failed", created_at=now - 600 + i, last_error=_DEAD)
        _insert("ab-new", "abandoned", created_at=now - 1)
        _insert("pe-1", "pending", created_at=now - 900)
        _insert("at-1", "attempting", created_at=now - 900)

        _prune(now)

        assert _row("ab-new") is None
        for oid in ("fa-000", "fa-001", "fa-002", "fa-003", "fa-004"):
            assert _row(oid) is None
        assert _row("fa-005")["state"] == "failed"
        assert _row("pe-1")["state"] == "pending"
        assert _row("at-1")["state"] == "attempting"
        assert _states().get("failed") == OBLIGATION_MAX_UNDELIVERED_ROWS

    def test_undelivered_bound_never_evicts_a_retryable_failed_row(self):
        # Prism P1 on #717: the bound applies only to rows that will never be resent (abandoned and
        # whole-chat-death failures). A reply waiting for its adapter to reconnect is still owed.
        now = time.time()
        pid, started = dl._owner_stamp()
        _insert("tg-owed", "failed", created_at=now - 900, last_error="send_path_degraded",
                owner_pid=pid, owner_started_at=started)
        # Last budgeted attempt left for the boot sweep: still owed. Past the cap: exhausted, may go.
        _insert("boot-owed", "failed", created_at=now - 899, last_error="HTTP 500", attempts=dl.MAX_ATTEMPTS - 1)
        _insert("spent", "failed", created_at=now - 898, last_error="HTTP 500", attempts=dl.MAX_ATTEMPTS)
        _insert("pe-1", "pending", created_at=now - 950)
        for i in range(OBLIGATION_MAX_UNDELIVERED_ROWS):
            _insert(f"dc-{i:03d}", "failed", created_at=now - 600 + i, last_error=_DEAD)

        _prune(now)

        assert _row("tg-owed")["state"] == "failed"
        assert _row("boot-owed")["state"] == "failed"
        assert _row("pe-1")["state"] == "pending"
        assert _row("spent") is None  # oldest evictable row goes first
        assert _row("dc-000")["state"] == "failed"
        assert _states().get("failed") == OBLIGATION_MAX_UNDELIVERED_ROWS + 2  # the owed rows are not counted

    def test_undelivered_bound_keeps_a_reversible_permission_denial(self):
        # Prism P1 272908ef3fde on #717: a blocked bot or a permission denial can be undone, and the boot
        # sweep resends a fresh row with attempts left. Only spent retries or a deleted target may go.
        now = time.time()
        _insert("tg-blocked", "failed", created_at=now - 900, attempts=0,
                last_error="Forbidden: bot was blocked by the user")
        for i in range(OBLIGATION_MAX_UNDELIVERED_ROWS):
            _insert(f"dc-{i:03d}", "failed", created_at=now - 600 + i, last_error=_DEAD)
        _insert("dc-new", "failed", created_at=now - 1, last_error=_DEAD)

        _prune(now)

        assert _row("tg-blocked")["state"] == "failed"
        assert _row("dc-000") is None

    def test_undelivered_bound_keeps_a_non_discord_row_quoting_the_cache_text(self):
        # Prism P1 272908ef3fde (re-written at bc1fcc39) on #717: only the Discord adapter's own dead-cache
        # refusal marks a deleted target; another adapter's error text that merely contains it is still owed.
        now = time.time()
        _insert("ntfy-owed", "failed", created_at=now - 900, attempts=0, platform="ntfy",
                last_error="HTTP 503: upstream unavailable (deleted; cached 404 10003)")
        _insert("dc-quoted", "failed", created_at=now - 899, attempts=0,
                last_error="HTTP 503: upstream said (deleted; cached 404 10003)")
        for i in range(OBLIGATION_MAX_UNDELIVERED_ROWS):
            _insert(f"dc-{i:03d}", "failed", created_at=now - 600 + i, last_error=_DEAD)
        _insert("dc-new", "failed", created_at=now - 1, last_error=_DEAD)

        _prune(now)

        assert _row("ntfy-owed")["state"] == "failed"
        assert _row("dc-quoted")["state"] == "failed"
        assert _row("dc-000") is None

    def test_shared_cap_evicts_a_dead_failure_before_an_unsent_reply(self):
        # Prism P1 18c50955f000 on #717: at the 500-row cap with no delivered/abandoned rows left, the
        # known-dead failure goes before the oldest pending reply.
        now = time.time()
        _insert("pe-oldest", "pending", created_at=now - 5000)
        for i in range(OBLIGATION_MAX_ROWS - 102):
            _insert(f"pe-{i:03d}", "pending", created_at=now - 100 + i / 1000)
        for i in range(100):
            _insert(f"h5-{i:03d}", "failed", created_at=now - 900 + i, last_error="HTTP 500", attempts=1)
        _insert("dc-1", "failed", created_at=now - 800, last_error=_DEAD)
        _insert("pe-new", "pending", created_at=now)

        _prune(now)

        assert _row("pe-oldest")["state"] == "pending"
        assert _row("dc-1") is None
        with _holder()._read_ctx() as conn:
            assert conn.execute("SELECT COUNT(*) FROM delivery_obligations").fetchone()[0] == OBLIGATION_MAX_ROWS

    def test_live_owner_failed_row_past_stale_cutoff_ages_out(self):
        # A whole-chat-death row owned by the running gateway is skipped by every runtime sweep
        # (retry_not_before is None), so before this it sat in 'failed' until the next restart.
        now = time.time()
        pid, started = dl._owner_stamp()
        _insert("old", "failed", created_at=now - dl.STALE_AFTER_SECONDS - 60, last_error=_DEAD,
                owner_pid=pid, owner_started_at=started)
        _insert("young", "failed", created_at=now - 60, last_error=_DEAD, owner_pid=pid,
                owner_started_at=started)

        _prune(now)

        assert _row("old")["state"] == "abandoned"
        assert _row("old")["last_error"] == _DEAD
        assert _row("young")["state"] == "failed"


class _FakeInbox:
    items = []

    def __init__(self, directory):
        self.directory = directory

    def record(self, producer, sev, text):
        _FakeInbox.items.append((producer, sev, text))
        return {"id": f"item-{len(_FakeInbox.items)}"}


class _FakeLib:
    Inbox = _FakeInbox

    @staticmethod
    def inbox_dir(root):
        return root / "inbox"

    @staticmethod
    def stamp_key(key):
        return key


class TestFailedDayReport:
    """A rising failed count is visible: one agent-inbox item per day once it passes the threshold."""

    @pytest.fixture(autouse=True)
    def _fake_inbox(self, monkeypatch, tmp_path):
        from cron.fork_ext import alerts_audience_gate as gate

        _FakeInbox.items = []
        monkeypatch.setattr(dl, "_inbox_root", lambda home: tmp_path)
        monkeypatch.setattr(gate, "_load_lib", lambda root: _FakeLib)
        monkeypatch.setattr(dl, "_REPORTED_DAYS", set())

    def _fail(self, n, start=0):
        for i in range(start, start + n):
            _record(oid=f"ob-{i}", platform="discord", chat_id="C9")
            dl.mark_failed(f"ob-{i}", _DEAD)

    def test_below_threshold_files_nothing(self):
        self._fail(dl.FAILED_DAY_ALERT_THRESHOLD - 1)
        assert _FakeInbox.items == []

    def test_crossing_threshold_files_exactly_one_item_naming_the_chat(self):
        self._fail(dl.FAILED_DAY_ALERT_THRESHOLD + 10)

        assert len(_FakeInbox.items) == 1
        producer, sev, text = _FakeInbox.items[0]
        assert producer == dl.FAILED_DAY_PRODUCER
        assert sev == "warn"
        assert f"{dl.FAILED_DAY_ALERT_THRESHOLD} " in text.splitlines()[0]
        assert "discord C9" in text
        assert "Unknown Channel" in text
        assert "-# fault=" in text and "-# family=gateway:delivery-ledger-failed" in text

    def test_report_failure_never_breaks_mark_failed(self, monkeypatch):
        from cron.fork_ext import alerts_audience_gate as gate

        def _boom(root):
            raise RuntimeError("inbox down")

        monkeypatch.setattr(gate, "_load_lib", _boom)
        self._fail(dl.FAILED_DAY_ALERT_THRESHOLD + 1)
        assert _row(f"ob-{dl.FAILED_DAY_ALERT_THRESHOLD}")["state"] == "failed"




def test_inbox_root_never_walks_past_the_hermes_home(tmp_path):
    # Prism P1 7d62ff0625b9 on #717: an ancestor directory that happens to hold scripts/lib/agent_inbox.py
    # must not be loaded. Only the home itself, or the root above a profiles/<name> home, may serve it.
    lib = Path("scripts/lib/agent_inbox.py")
    outside = tmp_path / "outside"
    (outside / lib).parent.mkdir(parents=True)
    (outside / lib).write_text("raise SystemExit('loaded from an untrusted ancestor')\n")
    home = outside / "users" / "ace" / ".hermes"
    home.mkdir(parents=True)
    assert dl._inbox_root(home) is None
    (home / lib).parent.mkdir(parents=True)
    (home / lib).write_text("")
    assert dl._inbox_root(home) == home
    profile = home / "profiles" / "daedalus"
    profile.mkdir(parents=True)
    assert dl._inbox_root(profile) == home
    assert dl._inbox_root(home / "other" / "nested") is None


class TestGatewayRedeliverySweep:
    """Drive the real GatewayRunner._redeliver_pending_obligations."""

    @staticmethod
    def _runner(adapter=None):
        from gateway.config import Platform
        runner = object.__new__(GatewayRunner)
        runner.adapters = {Platform.SLACK: adapter} if adapter else {}
        runner._profile_adapters = {}
        runner._active_profile_name = lambda: "default"
        _store = MagicMock()
        _store.clear_resume_pending = AsyncMock()
        _store._store = None
        runner.session_store = None
        runner._async_session_store = _store
        return runner

    @staticmethod
    def _adapter(success=True):
        adapter = MagicMock()
        adapter.send = AsyncMock(
            return_value=MagicMock(success=success, error="" if success else "nope")
        )
        return adapter

    @pytest.mark.asyncio
    @pytest.mark.parametrize("routed", [None, "satellite", "default"])
    async def test_reconnected_cron_chunks_are_past_reports(self, monkeypatch, tmp_path, routed):
        from types import SimpleNamespace
        from gateway.inbound_reply_context import reply_pointer

        # A standalone gateway may have a named launch home even for its primary adapter.
        monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda _: tmp_path / "other")
        report = "Cronjob Response: nightly\n(job_id: j1)\nReport text"
        _record(session_key="cron:slack:C1", content=report,
                routing_metadata={"profile": routed} if routed else {})
        dl.mark_failed("ob-1", "send_path_degraded")
        adapter = self._adapter()
        adapter.send.return_value = SimpleNamespace(
            success=True, message_id="first", continuation_message_ids=["second"])
        claimed = dl.sweep_failed_for_runtime("slack")
        assert await self._runner(adapter)._redeliver_claimed_obligations(claimed) == 1
        sent = adapter.send.call_args.kwargs["content"]
        assert sent == dl.RECONNECTED_MARKER + report
        for mid, text in [("first", sent), ("second", "Report text")]:
            pointer = reply_pointer(text, replied_to=("slack", "C1", mid))
            if routed:
                assert "a past report" not in pointer
                from gateway.run import _profile_runtime_scope
                with _profile_runtime_scope(tmp_path / "other", hydrate_secrets=False):
                    pointer = reply_pointer(text, replied_to=("slack", "C1", mid))
            assert "a past report" in pointer

    @pytest.mark.asyncio
    async def test_pending_redelivers_plain_and_clears_resume(self):
        _record()  # pending
        _orphan("ob-1")
        adapter = self._adapter()
        runner = self._runner(adapter)

        n = await runner._redeliver_pending_obligations()

        assert n == 1
        sent = adapter.send.call_args.kwargs
        assert sent["content"] == "the final answer"  # no marker
        assert sent["metadata"] == {"thread_id": "171.001"}
        assert _row("ob-1")["state"] == "delivered"
        runner._async_session_store.clear_resume_pending.assert_awaited_once_with(
            "agent:main:slack:channel:C1", reply_created_at=_row("ob-1")["created_at"]
        )

    @pytest.mark.asyncio
    async def test_startup_redelivery_uses_persisted_transport_owner(self):
        from gateway.config import Platform

        _record(
            session_key="agent:routed-profile:slack:channel:C1",
            adapter_profile="credential-owner",
        )
        _orphan("ob-1")
        default_adapter = self._adapter()
        owner_adapter = self._adapter()
        runner = self._runner(default_adapter)
        runner._profile_adapters = {
            "credential-owner": {Platform.SLACK: owner_adapter}
        }

        n = await runner._redeliver_pending_obligations()

        assert n == 1
        default_adapter.send.assert_not_awaited()
        owner_adapter.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_startup_does_not_claim_disconnected_transport_owner(self):
        _record(
            session_key="agent:routed-profile:slack:channel:C1",
            adapter_profile="credential-owner",
        )
        _orphan("ob-1")
        default_adapter = self._adapter()
        runner = self._runner(default_adapter)

        n = await runner._redeliver_pending_obligations()

        assert n == 0
        default_adapter.send.assert_not_awaited()
        assert _row("ob-1")["state"] == "pending"
        assert _row("ob-1")["attempts"] == 0

    @pytest.mark.asyncio
    async def test_attempting_redelivers_with_marker(self):
        _record()
        dl.mark_attempting("ob-1")
        _orphan("ob-1")
        adapter = self._adapter()
        runner = self._runner(adapter)

        await runner._redeliver_pending_obligations()

        sent = adapter.send.call_args.kwargs
        assert sent["content"].startswith(dl.RECOVERED_MARKER)
        assert sent["content"].endswith("the final answer")

    @pytest.mark.parametrize("earlier_boot", ["killed_inside_send", "older_build_left_pending"])
    @pytest.mark.asyncio
    async def test_redelivery_after_an_earlier_boot_claim_is_marked(self, earlier_boot):
        """Once a boot has claimed a row it may have sent it: every later copy carries the marker."""
        import asyncio

        _record()
        _orphan("ob-1")
        if earlier_boot == "killed_inside_send":
            # The platform accepts the plain resend, then the boot dies before mark_delivered.
            first, accepted = MagicMock(), asyncio.Event()

            async def never_answers(**_kwargs):
                accepted.set()
                await asyncio.Event().wait()
            first.send = AsyncMock(side_effect=never_answers)
            killed = asyncio.create_task(self._runner(first)._redeliver_pending_obligations())
            await accepted.wait()
            killed.cancel()
            assert first.send.call_args.kwargs["content"] == "the final answer"
        else:
            _execute("UPDATE delivery_obligations SET attempts=1 WHERE obligation_id='ob-1'")
        _orphan("ob-1")
        second = self._adapter()

        await self._runner(second)._redeliver_pending_obligations()

        sent = second.send.call_args.kwargs["content"]
        assert sent == dl.RECOVERED_MARKER + "the final answer"
        assert _row("ob-1")["state"] == "delivered"

    def test_boot_claimed_row_is_not_reclaimed_by_runtime_sweep_mid_send(self):
        """A boot claim is exclusive while its send is in flight: the reconnect sweep must not resend it."""
        _record(platform="telegram")
        dl.mark_failed("ob-1", "send_path_degraded")
        _orphan("ob-1")

        assert [r["obligation_id"] for r in dl.sweep_recoverable()] == ["ob-1"]

        assert dl.sweep_failed_for_runtime("telegram") == []

    @pytest.mark.parametrize("claimed_state", ["pending", "failed"])
    @pytest.mark.asyncio
    async def test_boot_claim_whose_adapter_vanishes_is_left_for_the_reconnect_sweep(self, claimed_state):
        """A boot claim never sent (platform went away before dispatch) must not strand in 'attempting'."""
        _record()
        if claimed_state == "failed":
            dl.mark_failed("ob-1", "send_path_degraded")
        _orphan("ob-1")
        runner = self._runner(self._adapter())
        claimed = await runner._claim_pending_obligations()
        assert [r["obligation_id"] for r in claimed] == ["ob-1"]
        runner.adapters = {}  # platform went fatal during the restart notification / flood sleep

        await runner._redeliver_claimed_obligations(claimed)

        assert _row("ob-1")["state"] == "failed" and _row("ob-1")["attempts"] == 0
        assert [r["obligation_id"] for r in dl.sweep_failed_for_runtime("slack")] == ["ob-1"]

    @pytest.mark.asyncio
    async def test_boot_replays_relay_reply_with_saved_destination(self, monkeypatch):
        from types import SimpleNamespace

        from gateway.config import GatewayConfig, Platform, PlatformConfig
        from gateway.relay.adapter import RelayAdapter
        from gateway.session import SessionSource
        from tests.gateway.relay.stub_connector import StubConnector
        from tests.gateway.relay.test_relay_adapter import make_desc

        _record(routing_metadata={"scope_id": "workspace", "user_id": "sender"})
        dl.mark_failed("ob-1", "send_path_degraded")
        _orphan("ob-1")
        _record("secondary", adapter_profile="reviewer")
        _orphan("secondary")
        descriptor = make_desc(platform="discord")
        transport = StubConnector(descriptor)
        transport._identities.append(("slack", "slack-bot"))
        relay = RelayAdapter(PlatformConfig(), descriptor)
        monkeypatch.setattr(relay, "_transport", transport)
        runner = self._runner()
        runner.adapters = {Platform.RELAY: relay}
        origin = SessionSource(
            platform=Platform.SLACK, chat_id="C1", thread_id="171.001",
            scope_id="workspace", user_id="sender",
        )
        runner._async_session_store.lookup_by_session_key = AsyncMock(
            return_value=SimpleNamespace(origin=origin),
        )

        assert await runner._redeliver_pending_obligations() == 1
        assert _row("ob-1")["state"] == "delivered"
        assert _row("secondary")["attempts"] == 0
        assert transport.sent_platforms == ["slack"]
        metadata = transport.sent[0]["metadata"]
        assert metadata["thread_id"] == "171.001"
        assert metadata["scope_id"] == "workspace"
        assert metadata["user_id"] == "sender"

        runner.config = GatewayConfig(platforms={Platform.SLACK: PlatformConfig(enabled=True)})
        _record("offline-native")
        _orphan("offline-native")
        assert await runner._redeliver_pending_obligations() == 0
        assert _row("offline-native")["attempts"] == 0

    @pytest.mark.asyncio
    async def test_reconnect_replays_definite_relay_failure(self, monkeypatch):
        import asyncio
        import json

        from gateway.config import Platform, PlatformConfig
        from gateway.relay.adapter import RelayAdapter
        from gateway.relay.obligation_replay import wire_relay_obligation_replay
        from gateway.relay.ws_transport import WebSocketRelayTransport
        from tests.gateway.relay.test_relay_adapter import make_desc
        from tests.gateway.relay.test_relay_going_idle import _IdleAwareServer
        from tests.waiting import async_wait_until

        connector = _IdleAwareServer()
        original_on_frame = connector._on_frame
        outbound = []

        async def on_frame(ws, frame):
            if frame["type"] == "hello":
                await ws.send(json.dumps({
                    "type": "descriptor", "descriptor": json.loads(descriptor.to_json()),
                }) + "\n")
            elif frame["type"] == "outbound":
                outbound.append(frame)
                metadata = frame["action"].get("metadata", {})
                routed = metadata.get("scope_id") == "workspace" and metadata.get("user_id") == "sender"
                await ws.send(json.dumps({
                    "type": "outbound_result", "requestId": frame["requestId"],
                    "result": {"success": routed, **({} if routed else {
                        "error": "target not routed to an onboarded tenant",
                    })},
                }) + "\n")
            else:
                await original_on_frame(ws, frame)

        descriptor = make_desc(platform="slack")
        monkeypatch.setattr(connector, "_on_frame", on_frame)
        await connector.start()
        transport = WebSocketRelayTransport(connector.url, "slack", "bot", reconnect=True)
        transport._dormant_redial_s = 0
        relay = RelayAdapter(PlatformConfig(), descriptor, transport)
        runner = self._runner()
        runner._running = True
        runner._background_tasks = set()
        runner._async_session_store.lookup_by_session_key = AsyncMock(return_value=None)
        wire_relay_obligation_replay(runner, relay)
        try:
            await transport.connect()
            await transport.handshake()
            runner.adapters = {Platform.RELAY: relay}
            transport.hold_redial()
            assert await transport.go_dormant()
            await async_wait_until(lambda: transport._ws is None, timeout=5, what="dormant socket")
            _record(routing_metadata={"scope_id": "workspace", "user_id": "sender"})
            dl.mark_failed("ob-1", "send_path_degraded")
            assert await redeliver_failed(runner, Platform.SLACK) == 0
            assert not outbound and _row("ob-1")["attempts"] == 0
            assert _row("ob-1")["last_error"] == "relay transport not connected"

            transport.release_redial()
            await async_wait_until(
                lambda: _row("ob-1")["state"] == "delivered", timeout=5, what="relay replay",
            )
            assert _row("ob-1")["attempts"] == 1
            assert len(outbound) == 1
            assert outbound[0]["platform"] == "slack"
            assert outbound[0]["action"]["content"] == dl.RECONNECTED_MARKER + "the final answer"
        finally:
            runner._running = False
            await transport.disconnect()
            pending = list(runner._background_tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await connector.stop()

    @pytest.mark.asyncio
    async def test_runtime_failed_redelivery_clears_resume_before_send(self):
        from gateway.config import Platform

        _record(platform="slack")
        dl.mark_failed("ob-1", "send_path_degraded")
        adapter = self._adapter()
        runner = self._runner(adapter)

        n = await redeliver_failed(runner, Platform.SLACK)

        assert n == 1
        runner._async_session_store.clear_resume_pending.assert_awaited_once_with(
            "agent:main:slack:channel:C1", reply_created_at=_row("ob-1")["created_at"]
        )
        assert adapter.send.await_count == 1
        assert adapter.send.call_args.kwargs["content"].startswith(
            dl.RECONNECTED_MARKER
        )
        assert _row("ob-1")["state"] == "delivered"

    @pytest.mark.asyncio
    async def test_runtime_profile_redelivery_uses_matching_bot_adapter(self):
        from gateway.config import Platform

        _record(
            session_key="agent:reviewer:slack:channel:C1",
            platform="slack",
            adapter_profile="reviewer",
        )
        dl.mark_failed("ob-1", "send_path_degraded")
        default_adapter = self._adapter()
        reviewer_adapter = self._adapter()
        runner = self._runner(default_adapter)
        runner._profile_adapters = {
            "reviewer": {Platform.SLACK: reviewer_adapter}
        }

        n = await redeliver_failed(
            runner, Platform.SLACK, profile="reviewer"
        )

        assert n == 1
        default_adapter.send.assert_not_awaited()
        reviewer_adapter.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_runtime_missing_adapter_releases_unsent_claim(self):
        from gateway.config import Platform

        _record(platform="slack")
        dl.mark_failed("ob-1", "send_path_degraded")
        runner = self._runner()

        n = await redeliver_failed(runner, Platform.SLACK)

        assert n == 0
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == 0
        assert _row("ob-1")["last_error"] == "send_path_degraded"

    @pytest.mark.asyncio
    async def test_runtime_clear_failure_does_not_send_or_lose_retry(self):
        from gateway.config import Platform

        _record(platform="slack")
        dl.mark_failed("ob-1", "send_path_degraded")
        adapter = self._adapter()
        runner = self._runner(adapter)
        runner._async_session_store.clear_resume_pending.side_effect = RuntimeError(
            "session store unavailable"
        )

        n = await redeliver_failed(runner, Platform.SLACK)

        assert n == 0
        adapter.send.assert_not_awaited()
        assert _row("ob-1")["state"] == "failed"
        assert _row("ob-1")["attempts"] == 0
        assert _row("ob-1")["last_error"] == "send_path_degraded"

    @pytest.mark.parametrize(
        ("send_success", "ledger_method"),
        [(True, "mark_delivered"), (False, "mark_failed")],
    )
    @pytest.mark.asyncio
    async def test_slow_state_update_does_not_block_event_loop(
        self, send_success, ledger_method
    ):
        import asyncio

        _record()
        _orphan("ob-1")
        runner = self._runner(self._adapter(success=send_success))
        slow_update, event_loop_witness, blocked_event_loop = _blocking_probe()

        with patch.object(dl, ledger_method, side_effect=slow_update):
            await asyncio.gather(
                runner._redeliver_pending_obligations(), event_loop_witness()
            )

        assert blocked_event_loop == []

    @pytest.mark.asyncio
    async def test_clear_resume_pending_before_send_so_a_hang_cannot_also_resume(
        self,
    ):
        """A hung redelivery send must still clear resume_pending.

        Otherwise a timed-out startup-restore gate would schedule resume and
        replay a turn whose answer is already in the ledger (#91969).
        """
        import asyncio

        _record()
        _orphan("ob-1")
        hang = asyncio.Event()

        async def hanging_send(**_kwargs):
            await hang.wait()
            return MagicMock(success=True, error="")

        adapter = MagicMock()
        adapter.send = hanging_send
        runner = self._runner(adapter)
        task = asyncio.create_task(runner._redeliver_pending_obligations())

        deadline = asyncio.get_running_loop().time() + 2
        while runner._async_session_store.clear_resume_pending.await_count == 0:
            if asyncio.get_running_loop().time() >= deadline:
                raise AssertionError("resume_pending was not cleared before send")
            await asyncio.sleep(0)

        runner._async_session_store.clear_resume_pending.assert_awaited_once_with(
            "agent:main:slack:channel:C1", reply_created_at=_row("ob-1")["created_at"]
        )
        assert not task.done()

        hang.set()
        assert await task == 1


class TestAttemptsOnlySpentOnRealSends:
    """``attempts`` is the redelivery budget — it must buy a send.

    ``self.adapters`` only holds a platform after its ``connect()`` succeeded,
    and the sweep claimed every dead-owner row regardless. A platform that
    failed to connect this boot therefore burned one attempt per boot while
    the caller's ``adapter is None`` branch skipped it without sending — so
    after MAX_ATTEMPTS boots the row abandoned having never been sent once,
    losing exactly the response the ledger exists to guarantee. That failure
    correlates with the crash that created the obligation: the network
    trouble that killed the send tends to still be there on the next boot.
    """


    def test_row_still_delivers_once_its_platform_returns(self):
        _record(platform="telegram")
        for _ in range(dl.MAX_ATTEMPTS + 2):
            _orphan("ob-1")
            dl.sweep_recoverable(deliverable_platforms={"discord"})

        _orphan("ob-1")
        claimed = dl.sweep_recoverable(deliverable_platforms={"telegram"})
        assert len(claimed) == 1
        assert claimed[0]["attempts"] == 1


class TestUnconnectedPlatformKeepsItsBudget:
    """End-to-end through the real runner: boots where the platform failed to
    connect must not consume the row's redelivery budget."""

    @staticmethod
    def _runner_without_slack():
        from gateway.run import GatewayRunner

        runner = object.__new__(GatewayRunner)
        runner.adapters = {}  # slack failed to connect this boot
        _store = MagicMock()
        _store.clear_resume_pending = AsyncMock()
        _store._store = None
        runner.session_store = None
        runner._async_session_store = _store
        return runner

    @pytest.mark.asyncio
    async def test_row_survives_boots_where_its_platform_is_down(self):
        _record(platform="slack")
        dl.mark_attempting("ob-1")

        for _ in range(dl.MAX_ATTEMPTS + 1):
            _orphan("ob-1")
            runner = self._runner_without_slack()
            assert await runner._redeliver_pending_obligations() == 0

        assert _row("ob-1")["state"] != "abandoned", (
            "the obligation was abandoned without a single send being attempted"
        )
        assert _row("ob-1")["attempts"] == 0


class TestOwnerAlivePidProbe:
    """_owner_alive's no-start-time fallback must route through
    gateway.status._pid_exists, never a raw ``os.kill(pid, 0)`` probe.

    On Windows ``os.kill(pid, 0)`` is NOT a no-op: CPython maps sig=0 to
    ``GenerateConsoleCtrlEvent(0, pid)`` (bpo-14484), so probing a LIVE pid
    whose start time psutil could not read would Ctrl+C its console group.
    Pattern per the windows-native-support reference: patch
    ``gateway.status._pid_exists``, not ``os.kill``.
    """

    def _no_start_time(self, monkeypatch):
        from gateway import status

        monkeypatch.setattr(status, "get_process_start_time", lambda pid: None)


    def test_dead_when_pid_gone(self, monkeypatch):
        from gateway import status

        self._no_start_time(monkeypatch)
        monkeypatch.setattr(status, "_pid_exists", lambda pid: False)
        assert dl._owner_alive(12345, 999) is False

    def test_raw_os_kill_probe_never_used(self, monkeypatch):
        """Regression guard: the probe must not touch os.kill when
        gateway.status._pid_exists is importable (i.e. always in-tree)."""
        from gateway import status

        self._no_start_time(monkeypatch)
        calls = []
        monkeypatch.setattr(status, "_pid_exists", lambda pid: calls.append(pid) or True)
        monkeypatch.setattr(
            dl.os, "kill", lambda *a, **k: (_ for _ in ()).throw(AssertionError("raw os.kill probe used"))
        )
        assert dl._owner_alive(4242, 999) is True
        assert calls == [4242]
