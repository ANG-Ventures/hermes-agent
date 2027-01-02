"""Contract cases for the delivery-obligation verbs of ``CoordinationRepository``.

The clock is pinned through ``time.time``; the owner probe and the retry deadlines arrive as data (``dead_owners``, ``due``), so no case needs a dead process.
"""

from __future__ import annotations

import pytest

from persistence.authority.coordination import (
    OBLIGATION_FLOOD_MARKER,
    OBLIGATION_RECONNECTED_MARKER,
    ClaimedObligation,
    FailedObligationRow,
    OwnerStamp,
    RecordedOwner,
    RetryCandidate,
    RetryDue,
    SessionObligation,
    flood_not_before,
    is_flood_error,
)
from persistence.authority.undelivered import OBLIGATION_MAX_UNDELIVERED_ROWS, UndeliveredChat, is_unresendable

NOW = 1_800_000_000.0
OLD = OwnerStamp(pid=11, started_at=111)
ME = OwnerStamp(pid=22, started_at=222)
DEAD = frozenset({RecordedOwner(11, 111), RecordedOwner(None, None)})


@pytest.fixture
def clock(monkeypatch):
    now = [NOW]
    monkeypatch.setattr("time.time", lambda: now[0])
    return now


def record(coord, oid: str, *, owner: OwnerStamp = OLD, platform: str = "telegram", profile=None, content: str = "reply") -> None:
    coord.record_delivery_obligation(obligation_id=oid, session_key="sk-" + oid, platform=platform, chat_id="42", thread_id=None,
                                     content=content, adapter_profile=profile, owner=owner)


def test_flood_policy_helpers():
    assert is_flood_error("flood_control:12") and is_flood_error("Flood control exceeded. Retry in 7 seconds")
    assert not is_flood_error("send_path_degraded") and not is_flood_error(None)
    assert flood_not_before(100.0, "flood_control:12") == 112.0
    assert flood_not_before(100.0, "flood control exceeded, retry in 3.5") == 103.5
    assert flood_not_before(None, "flood_control:junk") == 60.0


def test_owners_and_failed_rows_are_read_by_exact_stamp(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-pending")
    record(coord, "o-mine", owner=ME, profile=" bot ")
    coord.mark_obligation_failed(obligation_id="o-mine", error="x" * 600)
    record(coord, "o-done", owner=OwnerStamp(pid=33, started_at=None))
    coord.mark_obligation_delivered(obligation_id="o-done")
    # CONTRACT: owners of pending, attempting and failed rows, NULLs kept; delivered rows do not count.
    assert coord.list_obligation_owners() == frozenset({RecordedOwner(11, 111), RecordedOwner(22, 222)})
    assert coord.list_pending_obligation_sessions() == {"sk-o-pending": NOW, "sk-o-mine": NOW}
    # CONTRACT: this owner's failed rows; an unknown start time reads nothing; the error is cut to 500 characters; the profile is stripped.
    assert coord.list_owned_failed_obligations(owner=ME) == (FailedObligationRow(platform="telegram", adapter_profile="bot", updated_at=NOW, last_error="x" * 500, attempts=0, created_at=NOW),)
    assert coord.list_owned_failed_obligations(owner=OwnerStamp(pid=22, started_at=None)) == ()
    assert coord.list_runtime_retry_candidates("telegram", profile="bot", owner=ME) == (RetryCandidate(obligation_id="o-mine", updated_at=NOW, last_error="x" * 500, attempts=0),)
    assert coord.list_runtime_retry_candidates("telegram", owner=ME) == ()
    assert coord.list_runtime_retry_candidates("telegram", profile="bot", owner=OwnerStamp(pid=22, started_at=None)) == ()


def test_a_sessions_obligations_are_read_in_every_state_oldest_first(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination

    def reply(oid, session_key="sk"):
        coord.record_delivery_obligation(obligation_id=oid, session_key=session_key, platform="telegram", chat_id="42",
                                         thread_id=None, content=oid, owner=OLD)
        clock[0] += 1
    for oid in ("o-gone", "o-done", "o-owed"):
        reply(oid)
    reply("o-other", "sk-other")
    coord.mark_obligation_delivered(obligation_id="o-done")
    coord.mark_obligation_failed(obligation_id="o-gone", error="no", error_kind="not_found", retry_after=3.0)
    # CONTRACT: every state counts, another conversation's rows do not; the owner stamp and typed error are the stored ones.
    rows = coord.list_session_obligations(session_key="sk")
    assert [(row.obligation_id, row.state) for row in rows] == [("o-gone", "failed"), ("o-done", "delivered"), ("o-owed", "pending")]
    assert rows[0] == SessionObligation(
        obligation_id="o-gone", platform="telegram", state="failed", owner=RecordedOwner(11, 111), attempts=0, created_at=NOW,
        updated_at=NOW + 4, last_error="no", error_kind="not_found", retry_after=3.0)
    assert coord.list_session_obligations(session_key="sk-none") == ()


DEAD_CHANNEL = "Unknown Channel 1566981483095261244 (deleted; cached 404 10003)"


def test_unresendable_policy():
    assert is_unresendable("discord", DEAD_CHANNEL, 0, max_attempts=3) and is_unresendable("telegram", "HTTP 500", 3, max_attempts=3)
    assert not is_unresendable("ntfy", DEAD_CHANNEL, 0, max_attempts=3)
    assert not is_unresendable("discord", "HTTP 503: upstream said (deleted; cached 404 10003)", 2, max_attempts=3)


def test_undelivered_chats_count_failed_and_abandoned_rows_since(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-before", platform="slack")
    coord.mark_obligation_failed(obligation_id="o-before", error="old")
    clock[0] = NOW + 10
    for oid, platform, error in (("o-1", "discord", "a"), ("o-2", "discord", "b"), ("o-3", "telegram", "")):
        record(coord, oid, platform=platform)
        coord.mark_obligation_failed(obligation_id=oid, error=error)
    record(coord, "o-owed")
    # CONTRACT: rows created at or after ``since``; most rows first; the greatest error text, None when there is none.
    assert coord.list_undelivered_chats(since=NOW + 10) == (
        UndeliveredChat(platform="discord", chat_id="42", count=2, last_error="b"),
        UndeliveredChat(platform="telegram", chat_id="42", count=1, last_error=None))
    assert coord.list_undelivered_chats(since=NOW + 11) == ()


def test_prune_bounds_unresendable_rows_and_abandons_stale_failures(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-owed", owner=ME)
    coord.mark_obligation_failed(obligation_id="o-owed", error="send_path_degraded")
    for i in range(OBLIGATION_MAX_UNDELIVERED_ROWS + 1):
        clock[0] = NOW + 1 + i
        record(coord, f"o-dead-{i}", owner=ME, platform="discord")
        coord.mark_obligation_failed(obligation_id=f"o-dead-{i}", error=DEAD_CHANNEL)
    record(coord, "o-next", owner=ME)
    # CONTRACT: only rows no resend will deliver are bounded (oldest first); a reply still owed is neither counted nor evicted.
    counts = {chat.platform: chat.count for chat in coord.list_undelivered_chats(since=NOW)}
    assert counts == {"discord": OBLIGATION_MAX_UNDELIVERED_ROWS, "telegram": 1}
    assert coord.list_undelivered_chats(since=NOW + 1)[0].count == OBLIGATION_MAX_UNDELIVERED_ROWS
    # CONTRACT: the prune abandons a failed row past the stale cutoff even while its owner lives.
    clock[0] = NOW + 24 * 60 * 60 + 1
    record(coord, "o-later", owner=ME)
    assert coord.list_runtime_retry_candidates("telegram", owner=ME) == ()


def test_crash_left_reply_is_unowned_attempting_and_idempotent(backend, scope_a, clock):
    # CONTRACT: inserted unowned and attempting unless the same session key and content was ledgered since ``since``.
    coord = backend.open(scope_a).coordination
    record(coord, "o-ledgered", content="hello")
    coord.record_crash_left_reply(obligation_id="o-crash-1", session_key="sk-o-ledgered", platform="telegram", chat_id="42", thread_id=None, content="hello", since=NOW - 1)
    coord.record_crash_left_reply(obligation_id="o-crash-2", session_key="sk-new", platform="telegram", chat_id="42", thread_id="7", content="hello", since=NOW - 1, routing_metadata='{"user_id": "42"}')
    coord.record_crash_left_reply(obligation_id="o-crash-2", session_key="sk-new", platform="telegram", chat_id="42", thread_id="7", content="other", since=NOW + 1)
    assert coord.list_obligation_owners() == frozenset({RecordedOwner(11, 111), RecordedOwner(None, None)})
    claimed = coord.sweep_recoverable_obligations(owner=ME, dead_owners=frozenset({RecordedOwner(None, None)}))
    assert [(c.obligation_id, c.thread_id, c.content, c.needs_marker, c.routing_metadata) for c in claimed] == [
        ("o-crash-2", "7", "hello", True, '{"user_id": "42"}')]


def test_release_runtime_claim_refunds_only_this_owners_attempting_row(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-run", owner=ME)
    coord.mark_obligation_attempting(obligation_id="o-run")
    assert coord.release_runtime_obligation_claim(obligation_id="o-run", error="adapter gone", owner=OwnerStamp(pid=22, started_at=None)) is False
    assert coord.release_runtime_obligation_claim(obligation_id="o-run", error="adapter gone", owner=OLD) is False
    assert coord.release_runtime_obligation_claim(obligation_id="o-run", error="adapter gone", owner=ME) is True
    assert coord.list_owned_failed_obligations(owner=ME)[0].last_error == "adapter gone"
    assert coord.release_runtime_obligation_claim(obligation_id="o-run", owner=ME) is False


def test_spending_an_attempt_touches_only_this_owners_claimed_or_failed_row(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-run", owner=ME)

    def spend(owner=ME):
        return coord.spend_obligation_attempt(obligation_id="o-run", owner=owner)
    assert spend() is False, "pending: no claim"
    coord.mark_obligation_attempting(obligation_id="o-run")
    assert spend() is True
    assert spend(OLD) is False
    assert spend(OwnerStamp(pid=22, started_at=None)) is False
    coord.mark_obligation_failed(obligation_id="o-run", error="boom")
    assert spend() is True
    row = coord.list_owned_failed_obligations(owner=ME)[0]
    assert (row.attempts, row.last_error) == (2, "boom")
    coord.mark_obligation_attempting(obligation_id="o-run")
    assert coord.release_runtime_obligation_claim(obligation_id="o-run", owner=ME, refund=False) is True
    assert coord.list_owned_failed_obligations(owner=ME)[0].attempts == 2
    coord.mark_obligation_delivered(obligation_id="o-run")
    assert spend() is False


def test_a_claim_without_spend_leaves_the_stored_attempts(backend, scope_a, clock):
    # CONTRACT: both sweeps still report the attempt the claim is for; only the row keeps the old count.
    coord = backend.open(scope_a).coordination
    record(coord, "o-run")
    (claimed,) = coord.sweep_recoverable_obligations(owner=ME, dead_owners=DEAD, spend=False)
    assert claimed.attempts == 1
    coord.mark_obligation_failed(obligation_id="o-run", error="send_path_degraded")
    (row,) = coord.list_runtime_retry_candidates("telegram", owner=ME)
    assert row.attempts == 0
    due = [RetryDue(obligation_id="o-run", updated_at=row.updated_at, last_error=row.last_error, attempts=0, not_before=NOW)]
    (claimed,) = coord.sweep_failed_obligations_for_runtime("telegram", owner=ME, due=due, spend=False)
    assert claimed.attempts == 1
    coord.mark_obligation_failed(obligation_id="o-run", error="boom")
    assert coord.list_owned_failed_obligations(owner=ME)[0].attempts == 0


def test_recoverable_sweep_claims_dead_owners_rows(backend, scope_a, clock):
    # CONTRACT: ``sweep_recoverable_obligations`` with the probe as data: a live owner's row is skipped; a never-claimed pending row is claimed plainly; others carry the marker; the claim moves to attempting, +1 attempt, stamped to the sweeper.
    coord = backend.open(scope_a).coordination
    record(coord, "o-plain")
    record(coord, "o-failed")
    coord.mark_obligation_failed(obligation_id="o-failed", error="boom")
    record(coord, "o-live", owner=ME)
    claimed = {c.obligation_id: c for c in coord.sweep_recoverable_obligations(owner=ME, dead_owners=DEAD)}
    assert set(claimed) == {"o-plain", "o-failed"}
    assert {c.created_at for c in claimed.values()} == {NOW}
    assert claimed["o-plain"] == ClaimedObligation(obligation_id="o-plain", session_key="sk-o-plain", platform="telegram", chat_id="42", thread_id=None,
                                                   content="reply", profile="default", attempts=1, needs_marker=False)
    assert (claimed["o-failed"].needs_marker, claimed["o-failed"].marker, claimed["o-failed"].attempts, claimed["o-failed"].last_error) == (True, None, 1, "boom")
    assert coord.list_obligation_owners() == frozenset({RecordedOwner(22, 222)})
    # The claimed rows are attempting under the sweeper now: a second sweep by another process sees a live owner.
    assert coord.sweep_recoverable_obligations(owner=OLD, dead_owners=frozenset({RecordedOwner(11, 111)})) == ()


def test_recoverable_sweep_abandons_exhausted_and_filters_targets(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-stale")
    clock[0] += 24 * 3600 + 1
    record(coord, "o-slack", platform="slack")
    record(coord, "o-bot", profile="bot")
    # CONTRACT: rows older than 24 h are abandoned (not claimed); the platform and (platform, profile) filters skip without spending an attempt.
    assert coord.sweep_recoverable_obligations(owner=ME, dead_owners=DEAD, deliverable_platforms=frozenset({"telegram"}),
                                               deliverable_targets=frozenset({("telegram", "default")})) == ()
    assert RecordedOwner(11, 111) in coord.list_obligation_owners()
    claimed = coord.sweep_recoverable_obligations(owner=ME, dead_owners=DEAD)
    assert sorted(c.obligation_id for c in claimed) == ["o-bot", "o-slack"]
    assert [c.profile for c in claimed if c.obligation_id == "o-bot"] == ["bot"]


def test_recoverable_sweep_abandons_spent_budgets(backend, scope_a, clock):
    coord = backend.open(scope_a).coordination
    record(coord, "o-spent")
    for _ in range(3):
        coord.mark_obligation_failed(obligation_id="o-spent", error="boom")
        (claimed,) = coord.sweep_recoverable_obligations(owner=OLD, dead_owners=frozenset({RecordedOwner(11, 111)}))
        assert claimed.obligation_id == "o-spent"
    coord.mark_obligation_failed(obligation_id="o-spent", error="boom")
    assert coord.sweep_recoverable_obligations(owner=ME, dead_owners=DEAD) == ()
    assert coord.list_obligation_owners() == frozenset()


def test_abandoned_is_final_for_late_callbacks(backend, scope_a, clock):
    # CONTRACT: no send callback changes an abandoned row; recording the reply again starts it over.
    coord = backend.open(scope_a).coordination
    record(coord, "o-gone", owner=ME)
    clock[0] += 24 * 3600 + 1
    assert coord.sweep_recoverable_obligations(owner=OLD, dead_owners=frozenset({RecordedOwner(22, 222)})) == ()
    coord.mark_obligation_failed(obligation_id="o-gone", error="late")
    assert coord.list_owned_failed_obligations(owner=ME) == ()
    coord.mark_obligation_attempting(obligation_id="o-gone")
    assert coord.list_obligation_owners() == frozenset()
    coord.mark_obligation_delivered(obligation_id="o-gone")
    assert [chat.count for chat in coord.list_undelivered_chats(since=NOW)] == [1]
    record(coord, "o-gone", owner=ME)
    coord.mark_obligation_failed(obligation_id="o-gone", error="new")
    assert [row.last_error for row in coord.list_owned_failed_obligations(owner=ME)] == ["new"]


def test_recoverable_sweep_adopts_a_flood_row_inside_its_wait(backend, scope_a, clock):
    # CONTRACT: a flood-refused row inside its wait is adopted (owner re-stamped, no attempt spent) and returned with its deadline; past the wait it is claimed with the flood marker and its error cleared.
    coord = backend.open(scope_a).coordination
    record(coord, "o-flood")
    coord.mark_obligation_failed(obligation_id="o-flood", error="flood_control:30")
    (adopted,) = coord.sweep_recoverable_obligations(owner=ME, dead_owners=DEAD)
    assert (adopted.adopted, adopted.not_before, adopted.attempts, adopted.needs_marker) == (True, NOW + 30, 0, False)
    assert coord.list_owned_failed_obligations(owner=ME)[0].last_error == "flood_control:30"
    clock[0] += 31
    (claimed,) = coord.sweep_recoverable_obligations(owner=OLD, dead_owners=frozenset({RecordedOwner(22, 222)}))
    assert (claimed.adopted, claimed.marker, claimed.attempts, claimed.last_error) == (False, OBLIGATION_FLOOD_MARKER, 1, "flood_control:30")


def test_runtime_sweep_claims_due_unchanged_rows_of_this_owner(backend, scope_a, clock):
    # CONTRACT: ``sweep_failed_obligations_for_runtime`` over caller-computed deadlines: an unknown start time returns (); each row must still match its candidate; not yet due is skipped; claims carry the reconnect (or flood) marker and the pre-claim error.
    coord = backend.open(scope_a).coordination
    for oid, error in (("o-due", "send_path_degraded"), ("o-later", "boom"), ("o-flood", "flood_control:5"), ("o-moved", "boom")):
        record(coord, oid, owner=ME)
        coord.mark_obligation_failed(obligation_id=oid, error=error)
    candidates = {c.obligation_id: c for c in coord.list_runtime_retry_candidates("telegram", owner=ME)}
    due = [RetryDue(obligation_id=oid, updated_at=c.updated_at, last_error=c.last_error, attempts=c.attempts,
                    not_before=NOW + (60 if oid == "o-later" else 0)) for oid, c in candidates.items()]
    clock[0] += 1
    coord.mark_obligation_failed(obligation_id="o-moved", error="boom")
    assert coord.sweep_failed_obligations_for_runtime("telegram", owner=OwnerStamp(pid=22, started_at=None), due=due) == ()
    claimed = {c.obligation_id: c for c in coord.sweep_failed_obligations_for_runtime("telegram", owner=ME, due=due)}
    assert set(claimed) == {"o-due", "o-flood"}
    assert (claimed["o-due"].marker, claimed["o-due"].runtime_recovery, claimed["o-due"].last_error, claimed["o-due"].attempts) == (
        OBLIGATION_RECONNECTED_MARKER, True, "send_path_degraded", 1)
    assert claimed["o-flood"].marker == OBLIGATION_FLOOD_MARKER
    assert {row.last_error for row in coord.list_owned_failed_obligations(owner=ME)} == {"boom"}
