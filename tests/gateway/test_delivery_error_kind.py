"""Structured delivery failures take precedence over adapter wording."""
import sqlite3
from unittest.mock import Mock

import pytest

from gateway import delivery_ledger as dl
from gateway.platforms.base import SendResult
from gateway.platforms.base_delivery_ledger import finalize_final_obligation
from persistence.authority.undelivered import is_unresendable
from persistence.sqlite.gateway._delivery_ledger import _ensure_obligations_table
from tests.gateway.test_delivery_flood_invariants import read, record, _execute


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["opaque refusal", "send_path_degraded", "flood_control:1"])
async def test_typed_wait_survives_boot_and_runtime_claim(text):
    record("wait")
    adapter = Mock()
    result = SendResult(success=False, error=text, error_kind="rate_limited", retry_after=185.5)
    await finalize_final_obligation(adapter, "wait", result, Mock(), adapter)
    adapter.gateway_runner._schedule_flood_redelivery.assert_called_once()
    row = read("wait")
    due = row["updated_at"] + 185.5
    assert dl.pending_retries()[0]["not_before"] == due
    _execute("UPDATE delivery_obligations SET owner_pid=NULL, owner_started_at=NULL")
    assert dl.sweep_recoverable(now=due - 1)[0]["not_before"] == due
    assert dl.sweep_failed_for_runtime("telegram", now=due - 1) == []
    claim, = dl.sweep_failed_for_runtime("telegram", now=due)
    assert claim["marker"] == dl.FLOOD_MARKER
    assert dl.release_runtime_claim("wait", claim["last_error"])
    assert dl.pending_retries()[0]["not_before"] == read("wait")["updated_at"] + 185.5
    dl.mark_failed("wait", "flood_control:15")
    assert dl.pending_retries()[0]["not_before"] == read("wait")["updated_at"] + 15


@pytest.mark.parametrize("kind,text,delay,wait", [
    (None, "ratelimited", 185, 185),
    (None, "send_path_degraded", 185, 185),
    (None, "relay transport not connected", 185, 185),
    ("rate_limited", "Flood control exceeded. Retry in 185 seconds", None, 185),
    ("rate_limited", "flood_control:185", 5, 185),
    ("rate_limited", "opaque", None, 60),
])
def test_cooldown_at_runtime_and_boot(kind, text, delay, wait):
    dl.record_obligation(obligation_id="wait", session_key="s", platform="slack" if not kind else "telegram",
                         chat_id="123", thread_id=None, content="reply")
    dl.mark_failed("wait", text, error_kind=kind, retry_after=delay)
    row = read("wait")
    due = row["updated_at"] + wait
    _execute("UPDATE delivery_obligations SET owner_pid=NULL, owner_started_at=NULL")
    assert dl.sweep_recoverable(now=due - 1)[0]["not_before"] == due
    assert dl.pending_retries()[0]["not_before"] == due
    assert not dl.sweep_failed_for_runtime(row["platform"], now=due - 1, relay_reconnected=True)
    claim, = dl.sweep_failed_for_runtime(row["platform"], now=due)
    assert claim["marker"] == dl.FLOOD_MARKER
    assert dl.release_runtime_claim("wait", claim["last_error"])
    assert dl.pending_retries()[0]["not_before"] == read("wait")["updated_at"] + wait


@pytest.mark.parametrize("text", ["flood_control:185", "Flood control exceeded. Retry in 185 seconds",
                                  "flood_control:junk", "ratelimited", "Bad Request: chat not found"])
def test_metadata_never_shortens_text_backoff(text):
    for attempts in range(dl.MAX_ATTEMPTS):
        legacy = dl.retry_not_before(100, text, attempts)
        for kind in (None, "rate_limited", "transient", "not_found"):
            due = dl.retry_not_before(100, text, attempts, error_kind=kind, retry_after=5)
            assert due is None or (legacy is not None and due >= legacy)


@pytest.mark.asyncio
async def test_replay_replaces_previous_failure():
    from tests.gateway.test_delivery_ledger import TestGatewayRedeliverySweep, _record

    _record()
    dl.mark_failed("ob-1", "send_path_degraded")
    claimed = dl.sweep_failed_for_runtime("slack")
    adapter = TestGatewayRedeliverySweep._adapter()
    adapter.send.return_value = SendResult(success=False, error="new refusal",
                                           error_kind="rate_limited", retry_after=95)
    runner = TestGatewayRedeliverySweep._runner(adapter)
    runner._schedule_flood_redelivery = Mock()
    await runner._redeliver_claimed_obligations(claimed)
    row = read("ob-1")
    assert (row["error_kind"], row["retry_after"]) == ("rate_limited", 95)
    # The second attempt's existing 120s backoff is longer than the new cooldown.
    assert dl.pending_retries()[0]["not_before"] == row["updated_at"] + 120


@pytest.mark.parametrize("kind", ["rate_limited", None])
def test_boot_adoption_preserves_the_final_attempt_after_cooldown(kind):
    record("wait")
    dl.mark_failed("wait", "opaque refusal", error_kind=kind, retry_after=185.5)
    stamp = read("wait")["updated_at"]
    due = stamp + 185.5
    _execute("UPDATE delivery_obligations SET attempts=?", (dl.MAX_ATTEMPTS - 1,))
    # Without a restart, the final attempt remains reserved.
    assert not dl.pending_retries()
    assert not dl.sweep_failed_for_runtime("telegram", now=due)
    _execute("UPDATE delivery_obligations SET owner_pid=NULL, owner_started_at=NULL")
    adopted, = dl.sweep_recoverable(now=stamp + 1)
    assert adopted["adopted"] and adopted["not_before"] == due
    assert dl.pending_retries() == [{"platform": "telegram", "profile": "default", "not_before": due}]
    assert not dl.sweep_failed_for_runtime("telegram", now=due - 1)
    claim, = dl.sweep_failed_for_runtime("telegram", now=due)
    assert claim["attempts"] == dl.MAX_ATTEMPTS and claim["marker"] == dl.FLOOD_MARKER
    assert not dl.sweep_failed_for_runtime("telegram", now=due + 1)


def test_discord_channel_missing_is_terminal():
    dl.record_obligation(obligation_id="gone", session_key="s", platform="discord",
                         chat_id="123", thread_id=None, content="reply")
    dl.mark_failed("gone", "opaque", error_kind="not_found")
    assert not dl.pending_retries()
    assert not dl.sweep_failed_for_runtime("discord", now=read("gone")["updated_at"] + 200)
    _execute("UPDATE delivery_obligations SET owner_pid=NULL, owner_started_at=NULL")
    assert not dl.sweep_recoverable()
    assert read("gone")["state"] == "abandoned"


def test_retention_uses_kind_only_when_present():
    cached = "Unknown Channel 123 (deleted; cached 404 10003)"
    assert is_unresendable("discord", "opaque", 0, max_attempts=3, error_kind="not_found")
    assert not is_unresendable("telegram", "opaque", 0, max_attempts=3, error_kind="not_found")
    assert not is_unresendable("discord", cached, 0, max_attempts=3, error_kind="transient")
    assert is_unresendable("discord", cached, 0, max_attempts=3)


def test_legacy_table_keeps_text_deadline():
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE delivery_obligations (updated_at REAL, last_error TEXT)")
        conn.execute("INSERT INTO delivery_obligations VALUES (100, 'Flood control exceeded. Retry in 185 seconds')")
        _ensure_obligations_table(conn)
        stamp, error, kind, wait = conn.execute(
            "SELECT updated_at, last_error, error_kind, retry_after FROM delivery_obligations").fetchone()
        assert kind is wait is None
        assert dl.retry_not_before(stamp, error, 0, error_kind=kind, retry_after=wait) == 285
