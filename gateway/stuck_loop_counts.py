"""Persisted per-session restart-failure counters (``.restart_failure_counts``, #7536).

Every load/mutate/save of the file runs under one lock: session completions clear their
counter from worker threads concurrently, and an unserialized pair rewrites a stale snapshot
that resurrects the other session's counter.

Fork: the file is shared with the replay-loop breaker, whose state (``replay_marks``,
``replay_request_ids``, ``armed``) sits in the same per-session entry
(``gateway/fork_ext/restart_codec.py``). Nothing here may drop it, except a suspension or a completed
turn, which end that session's loop.
"""

import logging
import asyncio
import threading
from collections.abc import Iterable, Mapping
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Nothing re-acquires it while held, so a plain Lock suffices.
_COUNTS_LOCK = threading.Lock()
# A stop gives up crediting here: its watchdog exits the process at 50 s, and the resume marks come after this.
STOP_CREDIT_LIMIT_S = 10.0
# A writer stalled in fsync keeps the lock. A stop waits this long for it once, then only tries it (t_2e6b2560).
STOP_LOCK_WAIT_S = 1.0
# The store has 8 read connections. A read beyond them waits for the writer lock and fails after 5 s (t_d4b54307).
_CREDIT_READERS = 4
UNANSWERED_RETRY_S = 60.0
# One interrupted turn: (conversation stamp, turn token); token is None when no live marker was captured.
Strike = tuple[str, Optional[str]]


def read_restart_failure_counts(path: Path) -> dict:
    """``{key: int}`` counters; a missing, unreadable or non-map file reads as empty, so a
    corrupt file can never raise out of shutdown or crash recovery."""
    return {key: entry["count"] for key, entry in _load(path).items() if entry["count"] > 0}


def _load(path: Path) -> dict[str, dict]:
    from gateway.fork_ext.restart_codec import decode_restart_failure_entry
    from utils import read_json_or_empty
    data = read_json_or_empty(path)
    if not isinstance(data, dict):
        return {}
    return {str(k): decode_restart_failure_entry(v) for k, v in data.items() if not isinstance(v, bool)}


def _breaker_state(entry: dict) -> bool:
    return bool(entry.get("replay_marks") or entry.get("replay_request_ids") or entry.get("armed")
                or entry.get("progress_rowid"))


def _write_entries(path: Path, entries: dict[str, dict], *, fsync_dir: bool = False) -> None:
    from gateway.fork_ext.restart_codec import encode_restart_failure_entry
    from utils import atomic_json_write
    payload = {key: encode_restart_failure_entry(entry) for key, entry in entries.items()
               if entry["count"] > 0 or _breaker_state(entry)}
    if payload:
        atomic_json_write(path, payload, indent=None, fsync_dir=fsync_dir)
    else:
        path.unlink(missing_ok=True)


@contextmanager
def held_within(lock: Any, wait_s: float):
    """Hold *lock*, or raise ``TimeoutError`` after *wait_s* seconds (-1 waits forever)."""
    if not lock.acquire(timeout=wait_s):
        raise TimeoutError(f"restart-failure counters still being written after {wait_s:.0f}s")
    try:
        yield
    finally:
        lock.release()


@contextmanager
def _entries_rmw(path: Path, wait_s: float = -1):
    """One serialized load/mutate/save. Also takes the lock the runner's breaker methods hold for this
    file (``GatewayRunner._restart_failure_counts_rmw``), or the two writers lose each other's update."""
    from gateway import run
    runner_lock = getattr(run, "_restart_failure_counts_lock", None)
    with held_within(_COUNTS_LOCK, wait_s), held_within(runner_lock(path), wait_s) if callable(runner_lock) else nullcontext():
        entries = _load(path)
        before = {key: dict(entry) for key, entry in entries.items()}
        yield entries
        if entries != before:
            try:
                _write_entries(path, entries)
            except Exception:
                logger.debug("Could not write restart-failure counters to %s", path, exc_info=True)


def _reset_count(entries: dict[str, dict], key: str) -> None:
    """Zero *key*'s counter, keeping the breaker state when there is any."""
    entry = entries[key]
    entry["count"] = 0
    entry.pop("strike", None)
    if not _breaker_state(entry):
        del entries[key]


def _strike(entries: dict[str, dict], key: str, strike: Optional[Strike]) -> None:
    """Count one interrupted turn against *key*. A strike binds to the conversation (route entry)
    it hit: compression keeps counting, a replacement (``/new``, ``/resume``) starts from zero,
    and the same turn token is counted once whichever process sees it first."""
    entry = entries.setdefault(key, {"count": 0, "replay_marks": [], "replay_request_ids": [], "armed": False})
    last = entry.get("strike")
    if strike and last:
        if last[0] != strike[0]:
            entry["count"] = 0
        elif strike[1] and last[1] == strike[1]:
            return
    entry["count"] += 1
    if strike:
        entry["strike"] = list(strike)
    else:
        entry.pop("strike", None)


def _as_strikes(strikes: "Mapping[str, Optional[Strike]] | Iterable[str]") -> dict:
    return dict(strikes) if isinstance(strikes, Mapping) else dict.fromkeys(strikes)


def increment_restart_failure_counts(
    path: Path, strikes: "Mapping[str, Optional[Strike]] | Iterable[str]", wait_s: float = -1,
) -> None:
    """Graceful stop: count each stuck turn in *strikes* (``{key: (conversation, turn_token)}``, or bare
    keys) and reset every other counter (their loop is broken)."""
    struck = _as_strikes(strikes)
    with _entries_rmw(path, wait_s) as entries:
        for key in [k for k in entries if k not in struck]:
            _reset_count(entries, key)
        for key, strike in struck.items():
            _strike(entries, key, strike)


def _stop_lock_wait(runner: Any) -> float:
    return 0.0 if getattr(runner, "_stop_counts_stalled", False) else STOP_LOCK_WAIT_S


def count_stop_strikes(runner: Any, strikes: "Mapping[str, Optional[Strike]] | Iterable[str]") -> None:
    """``increment_restart_failure_counts`` for a stop, which runs it on the event loop. Skipped while a
    writer is stalled: the next boot counts the interrupted turns from their markers."""
    try:
        increment_restart_failure_counts(runner._stuck_loop_counts_path(), strikes, _stop_lock_wait(runner))
    except TimeoutError as exc:
        runner._stop_counts_stalled = True
        logger.warning("Stop: interrupted turns not counted for %d chat(s): %s", len(_as_strikes(strikes)), exc)


def record_stop_replay_mark(runner: Any, key: str) -> bool:
    """A stop's replay mark for a chat resumed this boot; True when it newly arms the breaker.

    Not for a chat whose progress credit did not finish: it may have made progress, and the third mark
    suspends it here, before the next boot can credit it. A real loop still reaches the restart count."""
    if key in getattr(runner, "_stop_uncredited", ()):
        return False
    try:
        return runner._record_restart_replay_mark(key, lock_wait_s=_stop_lock_wait(runner))
    except TimeoutError as exc:
        runner._stop_counts_stalled = True
        logger.warning("Stop: no replay mark for %s: %s", key, exc)
        return False


def add_restart_failure_counts(path: Path, strikes: "Mapping[str, Optional[Strike]] | Iterable[str]") -> None:
    """Unclean exit: count each crash-left turn and keep every other counter (nothing ran the
    graceful rewrite, so no other session is known to have broken its loop)."""
    with _entries_rmw(path) as entries:
        for key, strike in _as_strikes(strikes).items():
            _strike(entries, key, strike)


def drop_restart_failure_counts(path: Path, session_keys: Iterable[str]) -> None:
    """Forget the entries of *session_keys* (just suspended); every other one survives."""
    with _entries_rmw(path) as entries:
        for key in session_keys:
            entries.pop(key, None)


def clear_restart_failure_count(path: Path, session_key: str) -> None:
    """Drop a completed session's entry; removes the file once none is left.

    Blocking (``atomic_json_write`` fsyncs): callers on the event loop run it via ``asyncio.to_thread``.
    """
    drop_restart_failure_counts(path, (session_key,))


async def count_crash_left_turns(runner: Any, max_age_seconds: int) -> None:
    """Unclean start: count each turn the dead process left in flight that recovery is about to
    re-arm (same age bound: a marker recovery discards is not a replay). The dead process never
    reached shutdown's count, so a resume that hangs until the next SIGKILL was otherwise replayed
    at every boot (#96181). A turn a timed-out stop already counted keeps its token and is skipped."""
    struck = await runner.async_session_store.turn_strikes(max_age_seconds)
    if struck:
        await asyncio.to_thread(add_restart_failure_counts, runner._stuck_loop_counts_path(), struck)


async def credit_interrupted_progress(runner: Any, *, draining: set[str] | None = None) -> None:
    """Break the streak before the drain replay mark, or on boot if shutdown never saw the receipt."""
    from gateway.auto_resume import resume_progress_checkpoint
    from gateway.run import _is_messaging_resume_source

    path = runner._stuck_loop_counts_path()
    if draining is None:
        entries = await asyncio.to_thread(_load, path)
        keys = {key for key, entry in entries.items()
                if entry.get("count") or entry.get("progress_rowid") or entry.get("replay_marks")}
    else:
        keys = draining
    if not keys:
        return
    due = []
    for entry in await runner.async_session_store.snapshot_entries():
        key = entry.session_key
        if (key not in keys or (draining is None and not entry.resume_pending)
                or entry.suspended or entry.user_stopped_at is not None
                or entry.resume_kind == "self" or entry.resume_reason in ("restart_consumed", "restart_consumed_interrupted")
                or getattr(runner, "_session_initiated_restart", {}).get(key)
                or not _is_messaging_resume_source(entry.origin)):
            continue
        due.append(entry)

    readers = asyncio.Semaphore(_CREDIT_READERS)
    # One writer: each waits for the counts lock in a thread, and a stalled one would use up the stop's threads.
    writer = asyncio.Lock()
    unread = {entry.session_key for entry in due}
    unwritten: set[str] = set()

    async def credit(entry: Any) -> None:
        key = entry.session_key
        try:
            async with readers:
                rows = await runner._stored_message_rows(entry.session_id, session_key=key, last_turn=True)
            checkpoint = resume_progress_checkpoint(rows)
            unread.discard(key)
            if checkpoint:
                unwritten.add(key)
                async with writer:
                    credited = await asyncio.to_thread(_credit_progress, path, runner._get_auto_resume_attempt_store(),
                                                       key, checkpoint, draining is not None)
                if credited:
                    unwritten.discard(key)
        except Exception:
            logger.debug("Cannot verify interrupted progress for %s", key, exc_info=True)

    # Together: on a busy gateway each read mostly waits for the GIL, and a stop cannot pay that once per chat.
    try:
        async with asyncio.timeout(None if draining is None else STOP_CREDIT_LIMIT_S):
            await asyncio.gather(*map(credit, due))
    except TimeoutError:
        runner._stop_counts_stalled = bool(unwritten)
    if draining is not None and (unread or unwritten):
        # Skipped: the reset of these chats' restart-failure streak. They are still marked and resumed.
        runner._stop_uncredited = unread | unwritten
        logger.warning("Stop: no progress credit for %d of %d resumed chat(s) (limit %.0fs); not read: %s; not written: %s",
                       len(unread | unwritten), len(due), STOP_CREDIT_LIMIT_S,
                       " ".join(sorted(unread)) or "none", " ".join(sorted(unwritten)) or "none")


def _credit_progress(path: Path, store: Any, key: str, checkpoint: int, draining: bool) -> bool:
    """False when the attempt store could not take the credit: new progress then stays uncredited."""
    from gateway.run import _restart_failure_counts_lock

    with _COUNTS_LOCK, _restart_failure_counts_lock(path):
        entries = _load(path)
        entry = entries.get(key)
        if not entry or entry.get("armed"):
            return True

        applied = entry.get("progress_rowid", 0)
        if checkpoint < applied or not (entry.get("strike") or entry.get("replay_marks") or applied == checkpoint):
            return True

        def apply_breaker_credit(count: int) -> int:
            if applied == checkpoint:
                return entry.get("covered_attempts", 0)
            entry["covered_attempts"] = count
            # Never forget request-id deduplication. At boot the current cut has
            # already been counted, so retain its token and one strike.
            entry["progress_rowid"] = checkpoint
            entry["replay_marks"] = []
            if draining:
                _reset_count(entries, key)
            elif entry.get("strike"):
                entry["count"] = 1
            _write_entries(path, entries, fsync_dir=True)
            return count

        # A checkpoint the breaker was already reset for is no new progress, whatever the store says.
        return store.credit_progress(key, checkpoint, apply_breaker_credit) or applied == checkpoint


def suspend_stuck_loop_sessions(path: Path, store: Any, threshold: int) -> int:
    """Suspend sessions active across *threshold* consecutive restarts (startup, after crash-turn
    recovery). Only their counters are cleared: the rest must survive the boot or no count ever
    reaches the threshold (#96181)."""
    counts = read_restart_failure_counts(path)
    stuck_keys = [k for k, v in counts.items() if v >= threshold]
    if not stuck_keys:
        return 0
    suspended_keys: list[str] = []
    ok = False
    if callable(getattr(store, "suspend_sessions", None)) and not hasattr(store, "_mock_name"):
        with suppress(Exception):
            suspended_keys = store.suspend_sessions(stuck_keys)
            ok = True
    else:
        store_lock = getattr(store, "_lock", None)
        with store_lock if store_lock is not None else nullcontext():
            for session_key in stuck_keys:
                with suppress(Exception):
                    entry = store._entries.get(session_key)
                    if entry and not entry.suspended:
                        entry.suspended = True
                        suspended_keys.append(session_key)
            if suspended_keys:
                with suppress(Exception):
                    store._save()
                    ok = True
            else:
                ok = True
    for session_key in suspended_keys:
        logger.warning(
            "Auto-suspended stuck session %s (active across %d consecutive restarts — likely a stuck loop)",
            session_key, counts[session_key],
        )
    if ok:
        drop_restart_failure_counts(path, stuck_keys)
    return len(suspended_keys)


def unanswered_messages(rows: Iterable[dict]) -> int:
    """How many stored messages of a person no finished reply follows. A draft the turn went on from is none."""
    from gateway.response_filters import is_machinery_display_kind
    from session_rules.origin import is_human
    from session_rules.turns import is_interim_draft, is_interrupted_fragment
    waiting = 0
    for row in rows:
        if row.get("role") == "user":
            waiting += bool(row.get("content") and is_human(row) and not is_machinery_display_kind(row.get("display_kind")))
        elif (row.get("role") == "assistant" and row.get("content") and not row.get("tool_calls")
              and row.get("finish_reason") != "interrupt_close" and not is_interim_draft(row)
              and not is_interrupted_fragment(row)):
            waiting = 0
    return waiting


def unanswered_notice(count: int, person: str = "", *, replaced: bool = False) -> str:
    """*person*: who wrote them, in a channel where each person has a conversation of their own. *replaced*: a newer
    conversation has the chat already."""
    whose, it = f"{person}, your" if person else "The", "it" if count == 1 else "them"
    earlier = "earlier" if replaced else "last"
    what = f"{whose} {earlier} message here was" if count == 1 else f"{whose} {earlier} {count} messages here were"
    fresh = "This chat has a new conversation since then" if replaced else "Your next message starts a new conversation"
    return (f"⚠️ {what} not answered. The gateway stopped several times in a row while it was working in this chat, "
            f"so I did not try again. Please send {it} again if you still need an answer. {fresh}; "
            "/resume brings the old one back.")


async def tell_unanswered(runner: Any) -> int:
    """Owe each chat a breaker suspended mid-turn a notice that its message was not answered. Every start runs it, so
    a suspension made during a stop, or by a start that was killed, is told too. The notice is in the delivery ledger
    before the resume mark is cleared; until then the chat's messages do not count as finished
    (``SessionStore.owes_unanswered_notice``). Returns how many could not be stored (``keep_telling_unanswered``)."""
    from gateway.run import _is_messaging_resume_source
    from gateway.session_lifecycle import untold_cut_turns

    failed = 0
    for entry in await runner.async_session_store.snapshot_entries():
        if not _is_messaging_resume_source(entry.origin):
            continue
        for cut in untold_cut_turns(entry):
            try:
                await _tell_cut_turn(runner.async_session_store, entry, cut)
            except Exception:
                failed += not cut.expired  # an old one ends the retries; the next start looks at it once more
                logger.warning("Suspended chat %s: its unanswered message is not told yet", entry.session_key, exc_info=True)
    return failed


async def _tell_cut_turn(store: Any, entry: Any, cut: Any) -> None:
    from gateway.bot_peer_notices import automatic_notices_allowed
    from gateway.delivery_ledger import compute_obligation_id, ledger_enabled, record_boot_notice

    origin, key = cut.origin, entry.session_key
    count = 0
    if cut.expired:  # not read: a transcript that never can be would be tried every hour for ever
        logger.warning("PHASE=unanswered_notice_expired key=%s: the turn was cut over a day ago, the chat is not told", key)
    else:
        await store.hint_session_owner(cut.session_id, key)  # a replaced one is in no route: a named profile's has its own store
        count = unanswered_messages(await store.load_transcript_rows(cut.session_id))
    if count and automatic_notices_allowed(origin):
        if not await asyncio.to_thread(ledger_enabled):
            logger.warning("Suspended chat %s has an unanswered message and cannot be told: "
                           "gateway.delivery_ledger is off", key)
            return
        own = origin.chat_type != "dm" and origin.user_id and key.endswith(f":{origin.user_id}")
        text = unanswered_notice(count, origin.user_name or "" if own else "", replaced=cut.replaced)
        await asyncio.to_thread(
            record_boot_notice, content=text, session_key=key, platform=origin.platform.value,
            obligation_id=compute_obligation_id(key, f"unanswered:{cut.marked_at}", ""),
            chat_id=origin.chat_id, thread_id=origin.thread_id, adapter_profile=cut.transport_profile,
            routing_metadata={k: getattr(origin, k) for k in ("scope_id", "user_id", "profile")})
        logger.warning("PHASE=unanswered_notice key=%s messages=%d", key, count)
    if not cut.replaced:
        await store.clear_resume_pending(key, marked_at=entry.last_resume_marked_at)
    await store.unanswered_told(key, cut.session_id)  # also when a message replaced it during the write


async def keep_telling_unanswered(runner: Any) -> None:
    """A start could not store every notice (the disk was full, the store busy): try again until it can, at most an
    hour apart, and send what was stored. The adapters are up by then."""
    failed, wait = 1, UNANSWERED_RETRY_S
    while failed:
        await asyncio.sleep(wait)
        failed, wait = await tell_unanswered(runner), min(wait * 2, 3600.0)
        await runner._redeliver_pending_obligations()
