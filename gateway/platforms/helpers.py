"""Shared helpers for gateway platform adapters: message dedup, markdown
stripping, thread participation tracking, GFM table → bullets, mention-pattern
compilation, and fence-aware markdown chunking."""

import asyncio
import contextlib
import itertools
import json
import logging
import re
import os
import threading
import time
from pathlib import Path
from typing import Any, MutableMapping, Optional
from gateway.platforms.event import MessageEvent
from utils import atomic_json_write

logger = logging.getLogger(__name__)


class MessageDeduplicator:
    """TTL-based message deduplication cache (``if dedup.is_duplicate(msg_id): return``)."""

    def __init__(self, max_size: int = 2000, ttl_seconds: float = 300):
        self._seen: dict[str, float] = {}
        self._max_size = max_size
        self._ttl = ttl_seconds

    def is_duplicate(self, msg_id: str) -> bool:
        """Return True if *msg_id* was already seen within the TTL window."""
        if not msg_id:
            return False
        now = time.time()
        if msg_id in self._seen:
            if now - self._seen[msg_id] < self._ttl:
                return True
            del self._seen[msg_id]  # expired: treat as new
        self._seen[msg_id] = now
        if len(self._seen) > self._max_size:
            cutoff = now - self._ttl
            self._seen = {k: v for k, v in self._seen.items() if v > cutoff}
            if len(self._seen) > self._max_size:
                # All entries still fresh: keep the newest so max_size holds under load.
                self._seen = dict(sorted(self._seen.items(), key=lambda item: item[1])[-self._max_size:])
        return False

    def contains(self, msg_id: str) -> bool:
        """Return whether *msg_id* is live in the cache without inserting it."""
        seen_at = self._seen.get(msg_id) if msg_id else None
        if seen_at is None:
            return False
        if time.time() - seen_at < self._ttl:
            return True
        del self._seen[msg_id]
        return False

    def discard(self, msg_id: str) -> None:
        """Release a claimed message ID after cancelled/failed handoff."""
        self._seen.pop(msg_id, None)

    def clear(self):
        self._seen.clear()

    def absorb(self, other: "MessageDeduplicator") -> None:
        """Adopt *other*'s still-live IDs (at their original seen times) into this cache."""
        cutoff = time.time() - self._ttl
        self._seen.update({k: v for k, v in other._seen.items() if v > cutoff and k not in self._seen})


def carry_inbound_dedup(predecessor: Any, adapter: Any) -> None:
    """Seed a rebuilt adapter's dedup caches from the instance it replaces (call before connect).

    The runner's reconnect path builds a NEW adapter; without this a platform replaying a recent
    inbound ID after the reconnect (websocket resume, webhook retry, unacked poll batch) is
    admitted and answered a second time."""
    if predecessor is None:
        return
    for name, previous in vars(predecessor).items():
        current = getattr(adapter, name, None)
        if isinstance(previous, MessageDeduplicator) and isinstance(current, MessageDeduplicator) and current is not previous:
            current.absorb(previous)


def hand_over_held_inbound(source: Any, target: Any) -> None:
    """Move inbound ``source`` is holding to ``target`` (#132829, #133399).

    The runner calls it at publish time (retired instance -> replacement) and after disposing a
    failed reconnect candidate (candidate -> retained predecessor): a candidate that fails connect
    can hold acked updates and salvage pending batches in disconnect(), which must not die with it."""
    adopt = getattr(target, "adopt_held_inbound", None)
    if source is not None and callable(adopt):
        adopt(source)


# Worker-thread handoff used by the off-loop persist paths.  A module attribute
# so tests can replace THIS seam instead of patching ``asyncio.to_thread``
# globally; it resolves ``asyncio.to_thread`` at call time so a test that does
# patch the global still intercepts the handoff.
async def _to_thread(fn, *args, **kwargs):
    return await asyncio.to_thread(fn, *args, **kwargs)


async def cancel_task(task: Optional[asyncio.Task]) -> None:
    """Cancel *task* and wait for it to unwind. ``None``/finished tasks are no-ops; awaiting the
    current task would deadlock, so a self-cancel only requests cancellation. Exceptions the task
    dies with are swallowed: at teardown nobody is left to handle them."""
    if task is None or task.done():
        return
    task.cancel()
    if task is not asyncio.current_task():
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task


def bounded_put(store: MutableMapping[str, Any], key: str, value: Any, cap: int) -> None:
    """Insert into an insertion-ordered mapping with a hard size bound, evicting the oldest keys. A
    re-put moves the key to the newest position so live entries outlast stale ones."""
    store.pop(key, None)
    store[key] = value
    while len(store) > cap:
        del store[next(iter(store))]


def typing_metadata_for_turn(adapter: Any, chat_id: Any, anchor: Any, metadata: Optional[dict]) -> Any:
    """A turn's typing/status metadata, fixed when the turn starts and reused for every refresh and
    clear. ``anchor`` is the turn's own message id: an adapter whose status thread depends on the turn
    (``status_metadata_for_turn``: a top-level Slack DM's status sits on its triggering message) takes
    it from here, not from per-chat state that a later inbound in the chat overwrites. Looked up on
    the class, so a test double's auto-attributes never stand in for the hook."""
    hook = getattr(type(adapter), "status_metadata_for_turn", None)
    if anchor is None or not callable(hook):
        return metadata
    return hook(adapter, str(chat_id), str(anchor), metadata)


# Inline markdown-stripping rules, applied in order: bold, italic, bold/italic
# underscore, code fence markers, inline code, headings. Links and the newline
# squeeze run after these, in that order (see ``strip_markdown``).
_STRIP_RULES = (
    (re.compile(r"\*\*(.+?)\*\*", re.DOTALL), r"\1"),
    (re.compile(r"\*(.+?)\*", re.DOTALL), r"\1"),
    (re.compile(r"\b__(?![\s_])(.+?)(?<![\s_])__\b", re.DOTALL), r"\1"),
    (re.compile(r"\b_(?![\s_])(.+?)(?<![\s_])_\b", re.DOTALL), r"\1"),
    (re.compile(r"```[a-zA-Z0-9_+-]*\n?"), ""),
    (re.compile(r"`(.+?)`"), r"\1"),
    (re.compile(r"^#{1,6}\s+", re.MULTILINE), ""),
)
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^\)]+)\)")
_HTTP_TARGET_RE = re.compile(r"https?://", re.IGNORECASE)
_NEWLINE_SQUEEZE_RE = re.compile(r"\n{3,}")


def _keep_link_target(match: re.Match[str]) -> str:
    r"""``[label](https://url)`` -> ``label\nurl``.

    The bare URL is the only thing a platform with its own data detection
    (iMessage) can turn back into a tap target, so dropping it makes the link
    unreachable rather than merely unformatted. Non-http targets (``mailto:``,
    relative paths) are not auto-linked, so they keep the label-only behaviour.
    """
    label, target = match.group(1).strip(), match.group(2).strip()
    if not _HTTP_TARGET_RE.match(target):
        return match.group(1)
    return target if label == target else f"{label}\n{target}"


def strip_markdown(text: str, *, keep_link_targets: bool = False) -> str:
    r"""Strip markdown formatting for plain-text platforms (SMS, iMessage, etc.).

    ``keep_link_targets`` rewrites ``[label](https://url)`` as ``label\nurl``
    instead of discarding the URL; pass it on platforms that auto-link bare URLs.
    """
    for pattern, repl in _STRIP_RULES:
        text = pattern.sub(repl, text)
    text = _MD_LINK_RE.sub(_keep_link_target if keep_link_targets else r"\1", text)
    return _NEWLINE_SQUEEZE_RE.sub("\n\n", text).strip()


# ─── Coalescing off-loop JSON persistence ────────────────────────────────────


_COALESCING_RETRY_DELAY_S = 1.0
_WRITER_REGISTRY_LOCK = threading.Lock()
_WRITER_PATH_LOCKS: "dict[str, threading.Lock]" = {}
# Newest writer generation per path. Plain ints, not weak refs: a superseded
# writer must stay superseded after its replacement is collected.
_WRITER_PATH_OWNERS: "dict[str, int]" = {}
_WRITER_GENERATION = itertools.count(1)
# One lock per participation-registry file, shared by every tracker on it.
_THREAD_REGISTRY_PATH_LOCKS: "dict[str, threading.Lock]" = {}


class CoalescingJsonWriter:
    """Persist a JSON snapshot at most once per ``min_interval_s``, off the loop.

    WHY: ``atomic_json_write`` ends in mkstemp + fsync + ``os.replace``, whose
    duration is unbounded under filesystem contention.  On 2026-09-24 the
    Discord adapter paid that rename inline on every outbound ``send`` (via
    ``_DiscordRestartRecoveryState.mark_channel_active``) and the kanban
    notifier's sends blocked the gateway event loop 46 times in 40 minutes
    (``PHASE=event_loop_blocked site=utils.py:230 atomic_replace``, up to 20 s).

    Contract:

    * ``schedule()`` is cheap and never touches the disk: it marks the state
      dirty and wakes a single daemon writer thread.  Safe to call from a
      coroutine.
    * The writer thread coalesces: any number of ``schedule()`` calls inside
      one interval produce ONE write of the *latest* snapshot (leading edge if
      the last write is older than the interval, trailing edge otherwise).
    * ``snapshot`` is called on the writer thread at write time, so it must
      take whatever lock guards the owner's state and return a JSON-able copy.
    * ``flush()`` writes synchronously now (graceful shutdown / tests).  It is
      a blocking call: coroutines use ``flush_async``.
    * Snapshot + write happen under one lock, so a slower background write can
      never land AFTER a newer flush and clobber it with older state.
    """

    def __init__(
        self,
        path_fn,
        snapshot,
        *,
        min_interval_s: float,
        name: str = "json-writer",
        **dump_kwargs,
    ):
        # Resolve the target ONCE, here.  A path_fn evaluated on the writer
        # thread at write time follows whatever HERMES_HOME is current then, so
        # a late write from one owner could land in another owner's home and
        # resurrect foreign state on its next load (t_73d1988f).
        self._path = path_fn() if callable(path_fn) else path_fn
        # Writers of one file share a lock, and only the newest writer may
        # write in the background: a superseded owner's pending snapshot is
        # older than its replacement's and must not land after it (C7 k96).
        self._path_key = os.path.abspath(os.fspath(self._path))
        with _WRITER_REGISTRY_LOCK:
            self._write_lock = _WRITER_PATH_LOCKS.setdefault(self._path_key, threading.Lock())
            self._generation = next(_WRITER_GENERATION)
            _WRITER_PATH_OWNERS[self._path_key] = self._generation
        self._snapshot = snapshot
        self._interval = max(0.0, float(min_interval_s))
        self._name = name
        self._dump_kwargs = dump_kwargs
        self._cv = threading.Condition()
        self._dirty = False
        self._stop = False
        self._thread: threading.Thread | None = None
        self._busy = False  # writer thread has claimed a snapshot, not yet written
        self._last_write_mono: float | None = None
        self.writes = 0  # observable for tests / diagnostics

    # -- producer side (loop-safe) -----------------------------------------

    def schedule(self) -> None:
        """Mark dirty and wake the writer. Never blocks on I/O."""
        with self._cv:
            self._dirty = True
            if self._thread is None or not self._thread.is_alive():
                self._stop = False
                self._thread = threading.Thread(
                    target=self._run, name=self._name, daemon=True
                )
                self._thread.start()
            self._cv.notify_all()

    # -- writer thread -----------------------------------------------------

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._dirty and not self._stop:
                    self._cv.wait()
                if self._stop and not self._dirty:
                    return
                # Honour the per-file rate limit; wakeups from further
                # schedule() calls just re-check the deadline.
                while self._dirty and not self._stop:
                    last = self._last_write_mono
                    if last is None:
                        break
                    remaining = last + self._interval - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cv.wait(remaining)
                if not self._dirty:
                    continue  # a flush() already wrote it
                self._dirty = False
                self._busy = True
            try:
                self._write_now(background=True)
            except Exception:
                logger.debug("[%s] background persist failed", self._name, exc_info=True)
                # Keep the snapshot pending and retry after a bounded delay;
                # otherwise a transient failure loses it until the next
                # schedule() (C7 k97).
                with self._cv:
                    if not self._stop:
                        self._dirty = True
                        self._last_write_mono = time.monotonic() + max(
                            0.0, _COALESCING_RETRY_DELAY_S - self._interval
                        )
            finally:
                with self._cv:
                    self._busy = False
                    self._cv.notify_all()

    def _write_now(self, *, background: bool = False) -> None:
        with self._write_lock:
            owner = _WRITER_PATH_OWNERS.get(self._path_key)
            if background and owner is not None and owner != self._generation:
                logger.debug("[%s] superseded writer skipped a stale write", self._name)
                return
            payload = self._snapshot()
            atomic_json_write(self._path, payload, **self._dump_kwargs)
            self._last_write_mono = time.monotonic()
            self.writes += 1

    # -- synchronous / shutdown side ---------------------------------------

    def flush(self) -> None:
        """Write the current snapshot now, regardless of the interval.

        Blocking (disk I/O).  Coroutines must use :meth:`flush_async`.
        """
        with self._cv:
            self._dirty = False
        self._write_now()

    async def flush_async(self) -> None:
        await asyncio.to_thread(self.flush)

    def close(self, *, flush: bool = True) -> None:
        """Stop the writer thread (optionally after a final flush). Blocking."""
        if flush:
            self.flush()
        with self._cv:
            self._stop = True
            self._cv.notify_all()
            thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Block until no write is pending or in flight (tests / diagnostics)."""
        deadline = time.monotonic() + timeout
        with self._cv:
            while self._dirty or self._busy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cv.wait(remaining)
            return True


class ThreadParticipationTracker:
    """Persistent set of threads the bot has participated in (``<platform>_threads.json``);
    ``thread_id in tracker`` checks membership, ``tracker.mark(thread_id)`` persists.

    Every persist MERGES with the file on disk rather than writing the in-memory
    set over it: the result is the union of on-disk and in-memory IDs, minus IDs
    this process discarded.  On 2026-10-13 a gateway holding 4 IDs in memory
    replaced a 377-ID file with its 4 because the old ``_save`` wrote the whole
    snapshot it had read at construction; an ID another writer (a restore, a
    sibling process) put on disk must survive this process's next mark.  Order
    is recency (the trim keeps the newest ``max_tracked``): on-disk order first,
    then IDs first seen in memory, then marks not yet persisted (so a fresh mark
    of an ID already old on disk is the newest, never the first trimmed).  The
    read+merge+write runs under a lock shared by path: a process-wide threading
    lock plus a cross-process file lock on ``<file>.lock``, so two trackers or
    two processes cannot both merge the old file and overwrite each other.  The
    file is written tmp+rename at 0600.
    """

    _MAX_TRACKED = 500

    def __init__(self, platform_name: str, max_tracked: int = 500):
        self._platform = platform_name
        self._max_tracked = max_tracked
        # ``mark_async`` runs the persist on a worker thread, which removes the
        # accidental serialization the event loop used to provide.  Two locks,
        # never nested the other way round:
        #   ``_lock``    guards ONLY the in-memory state (``_remember``,
        #                ``__contains__``, ``clear`` and the merge in
        #                ``_save``/``reload``); held for microseconds, safe on the loop.
        #   ``_io_lock()`` worker-only; per-PATH (threads + processes), serializes
        #                read+merge+write so two persists cannot interleave and
        #                lose an entry.
        # ``_save`` must NOT hold ``_lock`` across the disk read or ``os.replace``:
        # the adapters' ``thread_id in tracker`` gate runs on the loop thread and
        # would stall for the whole rename.
        self._lock = threading.Lock()
        # IDs discarded in memory but possibly still on disk; the merge must not
        # resurrect them.  Cleared once a write that excluded them lands.
        self._discarded: set[str] = set()
        # IDs marked but not yet durably written, in mark order, each with the
        # generation of its latest mark.  The merge puts them last so the trim
        # cannot drop a mark it was asked to record; a write clears only the
        # generations it snapshotted, so a re-mark during that write (or a write
        # that failed, e.g. a Windows lock timeout) stays owed.
        self._fresh: dict[str, int] = {}
        self._mark_gen = itertools.count(1)
        self._threads: dict[str, None] = dict.fromkeys(str(t) for t in self._load())

    def _state_path(self) -> Path:
        from hermes_constants import get_hermes_home
        return get_hermes_home() / f"{self._platform}_threads.json"

    @contextlib.contextmanager
    def _io_lock(self):
        path = self._state_path()
        key = os.path.abspath(os.fspath(path))
        with _WRITER_REGISTRY_LOCK:
            thread_lock = _THREAD_REGISTRY_PATH_LOCKS.setdefault(key, threading.Lock())
        from tools.skill_usage import skill_file_lock

        with thread_lock, skill_file_lock(Path(key + ".lock")):
            yield

    def _load(self) -> list[str]:
        try:
            data = json.loads(self._state_path().read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            return []
        except Exception:
            logger.warning("%s_threads.json unreadable; merging as empty", self._platform, exc_info=True)
            return []
        return [str(thread_id) for thread_id in data] if isinstance(data, list) else []

    def _merge_locked(self, on_disk: list[str]) -> list[str]:
        """Union *on_disk* into memory (caller holds ``_lock``); return the trimmed list."""
        fresh = self._fresh
        # A fresh ID is pulled out of the on-disk order ONLY when memory will re-append it (it is
        # still in ``_threads``).  An owed mark that a trim or reload already dropped from memory
        # keeps its on-disk slot instead of being deleted (Prism 2cac297da412), and stops being owed.
        appended = [t for t in fresh if t in self._threads]
        for thread_id in [t for t in fresh if t not in self._threads]:
            del fresh[thread_id]
        merged = dict.fromkeys(t for t in on_disk if t not in self._discarded and t not in fresh)
        for thread_id in self._threads:
            if thread_id not in fresh:
                merged.setdefault(thread_id, None)
        merged.update(dict.fromkeys(appended))
        thread_list = list(merged)
        if len(thread_list) > self._max_tracked:
            thread_list = thread_list[-self._max_tracked:]
        self._threads = dict.fromkeys(thread_list)
        return thread_list

    def reload(self) -> None:
        """Merge the on-disk set into memory without writing (blocking; see :meth:`reload_async`).

        Adapters call this on connect so a long-lived process picks up IDs another
        writer persisted since construction.
        """
        with self._io_lock():
            on_disk = self._load()
            with self._lock:
                self._merge_locked(on_disk)

    async def reload_async(self) -> None:
        await _to_thread(self.reload)

    def _save(self) -> None:
        with self._io_lock():
            on_disk = self._load()
            with self._lock:
                thread_list = self._merge_locked(on_disk)
                written_discards = set(self._discarded)
                written_fresh = dict(self._fresh)
            atomic_json_write(self._state_path(), thread_list, indent=None, mode=0o600)
            with self._lock:
                self._discarded -= written_discards
                for thread_id, gen in written_fresh.items():
                    if self._fresh.get(thread_id) == gen:
                        del self._fresh[thread_id]

    def _remember(self, thread_id: str) -> bool:
        """Record *thread_id* in memory; ``True`` when a persist is still owed.

        The in-memory half stays synchronous even for :meth:`mark_async` so that
        a ``thread_id in tracker`` check immediately after marking is correct --
        the mention-gating logic in the adapters depends on that.
        """
        with self._lock:
            self._discarded.discard(thread_id)
            if thread_id in self._threads and thread_id not in self._fresh:
                return False
            # A mark that is new, or whose persist is still owed (in flight or
            # failed), moves to the newest slot and asks for a save.
            self._threads.pop(thread_id, None)
            self._threads[thread_id] = None
            self._fresh.pop(thread_id, None)
            self._fresh[thread_id] = next(self._mark_gen)
            return True

    def mark(self, thread_id: str) -> None:
        """Mark *thread_id* as participated and persist.

        Blocking: ends in ``atomic_json_write`` -> ``os.replace``.  Coroutines
        must use :meth:`mark_async` instead;
        ``tests/gateway/test_thread_tracker_mark_off_loop.py`` enforces that
        as an AST class sweep.
        """
        if self._remember(thread_id):
            self._save()

    async def mark_async(self, thread_id: str) -> None:
        """Off-loop form of :meth:`mark`.

        ``_save`` ends in ``atomic_json_write`` -> ``os.replace``, whose
        duration is unbounded under filesystem pressure.  Every caller of this
        tracker sits on an inbound-message coroutine in the Discord and Matrix
        adapters, so the rename must not be paid inline on the event loop -- it
        stalls every other adapter's polling and every in-flight turn for as
        long as it runs.
        """
        if self._remember(thread_id):
            await _to_thread(self._save)

    async def discard_async(self, thread_id: str) -> None:
        """Forget *thread_id* (e.g. the thread was deleted) and persist off-loop."""
        with self._lock:
            if thread_id not in self._threads:
                return
            del self._threads[thread_id]
            self._fresh.pop(thread_id, None)
            self._discarded.add(thread_id)
        await _to_thread(self._save)

    def __contains__(self, thread_id: str) -> bool:
        with self._lock:
            return thread_id in self._threads

    def clear(self) -> None:
        """Forget the in-memory set only; the next persist re-merges the file."""
        with self._lock:
            self._threads.clear()


async def send_chunks(chunks: list, send_one) -> Any:
    """Send ``chunks`` in order through ``send_one(chunk) -> SendResult``, stopping at the first failure.

    A failure after earlier chunks landed carries the ``partial_overflow`` contract that
    ``BasePlatformAdapter._is_partial_delivery`` reads, so no caller (send retry, plain-text
    fallback, cron standalone fallback) re-sends the head the recipient already has.
    """
    from gateway.platforms.base import SendResult
    result = SendResult(success=False, error="nothing to send")
    for delivered, chunk in enumerate(chunks):
        result = await send_one(chunk)
        if not result.success:
            if delivered:
                raw = dict(result.raw_response) if isinstance(result.raw_response, dict) else {}
                raw.update(partial_overflow=True, delivered_chunks=delivered, total_chunks=len(chunks))
                result.raw_response = raw
            break
    return result


def redact_phone(phone: str) -> str:
    """Redact a phone number for logging, preserving country code and last 4."""
    if not phone:
        return "<none>"
    if len(phone) <= 8:
        return phone[:2] + "****" + phone[-2:] if len(phone) > 4 else "****"
    return phone[:4] + "****" + phone[-4:]


# ─── GFM table → bullets. Discord calls convert_table_to_bullets(); Telegram imports the
# primitives but keeps its own MarkdownV2-aware renderer.
# Delimiter row: optional outer pipes, dash cells (optional alignment colons). Requires at
# least one internal '|' so a lone '---' rule is NOT matched.
TABLE_SEPARATOR_RE = re.compile(r'^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*){1,}\|?\s*$')


def is_table_row(line: str) -> bool:
    """Return True if *line* could plausibly be a table data row."""
    return '|' in line.strip()


def split_markdown_table_row(line: str) -> list[str]:
    """Split a GFM table row into stripped cells (delegates to agent.markdown_tables)."""
    from agent.markdown_tables import split_table_row
    return split_table_row(line)


def _render_table_block(table_block: list[str]) -> str:
    """Render a GFM table as bold-heading + bullet groups (same alignment logic as Telegram's
    renderer: without a row-label column the full row is data and the heading bullet is skipped)."""
    headers = split_markdown_table_row(table_block[0]) if len(table_block) >= 3 else []
    if len(headers) < 2:
        return "\n".join(table_block)
    has_row_label_col = len(split_markdown_table_row(table_block[2])) == len(headers) + 1
    rendered_groups: list[str] = []
    for index, row in enumerate(table_block[2:], start=1):
        cells = split_markdown_table_row(row)
        if has_row_label_col:
            heading = cells[0] if cells and cells[0] else f"Row {index}"
            data_cells = cells[1:]
        else:
            heading = next((cell for cell in cells if cell), f"Row {index}")
            data_cells = cells
        data_cells = (data_cells + [""] * len(headers))[: len(headers)]
        bullets = [f"• {header}: {value}" for header, value in zip(headers, data_cells)
                   if has_row_label_col or value != heading]
        rendered_groups.append("\n".join([f"**{heading}**", *bullets]))
    return "\n\n".join(rendered_groups)


def convert_table_to_bullets(text: str) -> str:
    """Rewrite GFM pipe tables into bold-heading + bullet groups; fenced code is left alone."""
    if '|' not in text or '-' not in text:
        return text
    lines = text.split('\n')
    out: list[str] = []
    in_fence = False
    i = 0
    while i < len(lines):
        line = lines[i]
        is_fence_line = line.lstrip().startswith('```')
        in_fence ^= is_fence_line
        if not (in_fence or is_fence_line) and '|' in line and i + 1 < len(lines) \
                and TABLE_SEPARATOR_RE.match(lines[i + 1]):
            j = i + 2
            while j < len(lines) and is_table_row(lines[j]):
                j += 1
            out.append(_render_table_block(lines[i:j]))
            i = j
        else:
            out.append(line)
            i += 1
    return '\n'.join(out)


def compile_mention_patterns(raw, *, log_prefix: str, platform_label: str | None = None,
                             display_label: str | None = None, defaults: list[str] | None = None,
                             logger_: logging.Logger | None = None) -> list[re.Pattern]:
    """Compile regex wake-word/mention patterns from config or env values.

    * **Config-style** (dingtalk, telegram): pass ``platform_label``. ``raw`` must be a
      list or string (else warn + ``[]``); non-string entries skipped; info log on load.
    * **Wakeword-style** (photon, bluebubbles): pass ``defaults``. ``raw`` may be None
      (defaults), a string (JSON list or comma/newline separated), a list, or a scalar.
    ``log_prefix`` is interpolated into every log line so per-adapter output stays
    byte-identical to the historical inline implementations.
    """
    log = logger_ or logger

    def _compile(patterns, warn_fmt, *warn_args):
        compiled: list[re.Pattern] = []
        for pattern in patterns:
            try:
                compiled.append(re.compile(pattern, re.IGNORECASE))
            except re.error as exc:
                log.warning(warn_fmt, log_prefix, *warn_args, pattern, exc)
        return compiled

    if platform_label is not None:
        display = display_label or platform_label
        if raw is None:
            return []
        patterns = [raw] if isinstance(raw, str) else raw
        if not isinstance(patterns, list):
            log.warning("[%s] %s mention_patterns must be a list or string; got %s",
                        log_prefix, platform_label, type(patterns).__name__)
            return []
        compiled = _compile([p for p in patterns if isinstance(p, str) and p.strip()],
                            "[%s] Invalid %s mention pattern %r: %s", display)
        if compiled:
            log.info("[%s] Loaded %d %s mention pattern(s)", log_prefix, len(compiled), display)
        return compiled
    if raw is None:
        patterns = list(defaults or [])
    elif isinstance(raw, str):
        text = raw.strip()
        try:
            loaded = json.loads(text) if text else []
        except Exception:
            loaded = None
        patterns = loaded if isinstance(loaded, list) else [
            part.strip() for line in text.splitlines() for part in line.split(",")]
    else:
        patterns = raw if isinstance(raw, list) else [raw]
    texts = [t for t in (str(p).strip() for p in patterns) if t]
    return _compile(texts, "[%s] Invalid mention pattern %r: %s")


# ─── Fence-Aware Markdown Chunking ───────────────────────────────────────────
# Shared core for gateway/stream_consumer.py (``prefer_paragraphs=False, balance_fences=True``),
# yuanbao (``prefer_paragraphs=True, balance_fences=False``) and weixin (``greedy_pack_blocks``).


def text_has_unclosed_fence(text: str) -> bool:
    """Return True when *text* ends inside an unclosed ``` code fence."""
    return sum(line.startswith('```') for line in text.split('\n')) % 2 == 1


def text_ends_with_table_row(text: str) -> bool:
    """True when the last non-empty line starts and ends with ``|``."""
    return _is_pipe_row(text.rstrip().split('\n')[-1])


def is_fence_atom(text: str) -> bool:
    """True when an atomic block is a code block (starts with ```)."""
    return text.lstrip().startswith('```')


def _is_pipe_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith('|') and stripped.endswith('|')


def is_table_atom(text: str) -> bool:
    """True when an atomic block is a table (first line is ``|...|``)."""
    return _is_pipe_row(text.split('\n')[0])


_SENTENCE_END_NEWLINE_RE = re.compile(r'[。！？.!?]\n')


def _cp_budget(text, budget, len_fn):
    """Code-point count of the longest prefix of *text* within *budget* ``len_fn`` units
    (callers guarantee ``len_fn(text) > budget``, so plain ``len`` needs no search)."""
    if len_fn is len:
        return budget
    from gateway.platforms.base import _custom_unit_to_cp  # heavyweight; lazy
    return _custom_unit_to_cp(text, budget, len_fn)


def split_at_paragraph_boundary(text, max_chars, len_fn=None):
    """Split at the nearest paragraph boundary within *max_chars*; return (head, tail).

    Priority: blank line → newline after sentence-ending punctuation (CJK/ASCII)
    → last newline → forced split at the window boundary. ``head + tail == text``
    always holds. *len_fn* measures in custom units (e.g. UTF-16 code units).
    """
    _len = len_fn or len
    if _len(text) <= max_chars:
        return text, ''
    window = text[:_cp_budget(text, max_chars, _len)]
    pos = window.rfind('\n\n')
    sentence_ends = [m.end() for m in _SENTENCE_END_NEWLINE_RE.finditer(window)]
    cut = pos + 2 if pos > 0 else (sentence_ends[-1] if sentence_ends else 0)
    if not cut:
        pos = window.rfind('\n')
        cut = pos + 1 if pos > 0 else len(window)
    return text[:cut], text[cut:]


def split_markdown_atoms(text: str) -> list[str]:
    """Split markdown into indivisible atoms: fenced code blocks, tables
    (consecutive ``|...|`` lines) and paragraphs. Blank lines belong to no atom."""
    atoms: list[str] = []
    current_lines: list[str] = []
    in_fence = False

    def _flush_current() -> None:
        if current_lines:
            atom = '\n'.join(current_lines)
            if atom.strip():
                atoms.append(atom)
            current_lines.clear()

    for line in text.split('\n'):
        if in_fence:
            current_lines.append(line)
            if line.startswith('```'):
                in_fence = False
                _flush_current()
        elif line.startswith('```'):
            _flush_current()
            in_fence = True
            current_lines.append(line)
        elif line.strip() == '':
            _flush_current()
        else:
            # A table line and a non-table line never share an atom.
            if current_lines and _is_pipe_row(current_lines[-1]) != _is_pipe_row(line):
                _flush_current()
            current_lines.append(line)
    _flush_current()
    return atoms


def infer_block_separator(prev_chunk: str, next_chunk: str) -> str:
    """``'\\n'`` when the boundary sits at a code fence or a continued table, else ``'\\n\\n'``."""
    prev_trimmed = prev_chunk.rstrip()
    next_trimmed = next_chunk.lstrip()
    if prev_trimmed.endswith('```') or next_trimmed.startswith('```'):
        return '\n'
    if text_ends_with_table_row(prev_chunk) and next_trimmed and _is_pipe_row(next_trimmed.split('\n')[0]):
        return '\n'
    return '\n\n'


def merge_streaming_fences(chunks: list[str]) -> list[str]:
    """Rejoin chunks truncated mid-fence: while chunk *i* has an unclosed fence
    and a successor exists, merge the successor in via :func:`infer_block_separator`."""
    result: list[str] = []
    i = 0
    while i < len(chunks):
        current = chunks[i]
        while text_has_unclosed_fence(current) and i + 1 < len(chunks):
            current = current + infer_block_separator(current, chunks[i + 1]) + chunks[i + 1]
            i += 1
        result.append(current)
        i += 1
    return result


def balance_fences_across_chunks(chunks: list[str]) -> list[str]:
    """Close orphaned ``` fences at each chunk boundary and reopen (with the
    original language tag) on the next, so every chunk is fence-balanced alone."""
    if len(chunks) <= 1:
        return chunks
    out: list[str] = []
    carry_lang = None
    for chunk in chunks:
        body = f"```{carry_lang}\n{chunk}" if carry_lang is not None else chunk
        in_code, lang = fence_state_after(chunk, carry_lang is not None, carry_lang or "")
        carry_lang = lang if in_code else None
        out.append(body + "\n```" if in_code else body)
    return out


def fence_state_after(text: str, in_code: bool = False, lang: str = "") -> tuple[bool, str]:
    """Walk ``text`` line by line toggling on ``` lines; return the final (in_code, lang)."""
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            tag = stripped[3:].split()
            in_code, lang = (False, "") if in_code else (True, tag[0] if tag else "")
    return in_code, lang


def greedy_pack_blocks(blocks, max_length, len_fn=None, sep="\n\n", overflow=None):
    """Greedily pack *blocks* (joined with *sep*) into chunks of at most *max_length*; an
    oversized block goes through *overflow(block)* (-> list of chunks) if given, else as-is."""
    _len = len_fn or len
    packed: list[str] = []
    current = ""
    for block in blocks:
        candidate = block if not current else f"{current}{sep}{block}"
        if _len(candidate) <= max_length:
            current = candidate
            continue
        if current:
            packed.append(current)
            current = ""
        if _len(block) <= max_length:
            current = block
        elif overflow is not None:
            packed.extend(overflow(block))
        else:
            packed.append(block)
    if current:
        packed.append(current)
    return packed


def split_text_fence_aware(text, limit, len_fn=None, *, prefer_paragraphs=True,
                           balance_fences=False):
    """Split markdown into chunks of at most *limit*, respecting fences.

    ``prefer_paragraphs=True`` (yuanbao-derived): atoms (fences, tables, paragraphs) are
    greedily merged, oversized non-atomic chunks split at paragraph boundaries, small
    neighbours re-merged; a single atom larger than *limit* is emitted oversize, not broken.
    ``prefer_paragraphs=False`` (stream_consumer-derived): newline-preferred hard splitting
    with headroom reserved for fence markers. ``balance_fences=True`` closes/reopens fences
    at chunk boundaries so each chunk renders standalone.
    """
    if not text:
        return []
    if prefer_paragraphs:
        chunks = _chunk_markdown_paragraphs(text, limit, len_fn)
    else:
        chunks = _chunk_newline_preferred(text, limit, len_fn or len)
    return balance_fences_across_chunks(chunks) if balance_fences else chunks


def _chunk_markdown_paragraphs(text, max_chars, len_fn=None):
    """Yuanbao-derived paragraph/atom chunking pipeline (see module docs)."""
    _len = len_fn or len
    if _len(text) <= max_chars:
        return [text]
    # Phase 2: greedy merge; oversized fence/table atoms stay indivisible.
    chunks: list[str] = []
    indivisible_set: set[int] = set()
    current_parts: list[str] = []
    current_len = 0
    for atom in split_markdown_atoms(text):
        atom_len = _len(atom)
        sep_len = 2 if current_parts else 0
        if current_len + sep_len + atom_len > max_chars and current_parts:
            chunks.append('\n\n'.join(current_parts))
            current_parts, current_len, sep_len = [], 0, 0
        if (not current_parts and atom_len > max_chars
                and (is_fence_atom(atom) or is_table_atom(atom))):
            indivisible_set.add(len(chunks))
            chunks.append(atom)
            continue
        current_parts.append(atom)
        current_len += sep_len + atom_len
    if current_parts:
        chunks.append('\n\n'.join(current_parts))
    # Phase 3: split still-oversized divisible chunks at paragraph boundaries.
    result: list[str] = []
    for idx, chunk in enumerate(chunks):
        if _len(chunk) <= max_chars or idx in indivisible_set or text_has_unclosed_fence(chunk):
            result.append(chunk)
            continue
        remaining = chunk
        while _len(remaining) > max_chars:
            head, remaining = split_at_paragraph_boundary(remaining, max_chars, len_fn=len_fn)
            if not head:
                head, remaining = remaining[:max_chars], remaining[max_chars:]
            if head:
                result.append(head)
        if remaining:
            result.append(remaining)
    # Phase 4: merge small chunks with neighbours.
    merged: list[str] = result[:1]
    for chunk in result[1:]:
        combined = merged[-1] + '\n\n' + chunk
        if _len(combined) <= max_chars:
            merged[-1] = combined
        else:
            merged.append(chunk)
    return [c for c in merged if c]


def _chunk_newline_preferred(text, limit, len_fn):
    """Stream-consumer-derived newline-preferred splitting (no balancing)."""
    if len_fn(text) <= limit:
        return [text]
    # Reserve headroom for fence markers a balancing pass may add.
    split_limit = max(limit - 16, limit // 2, 1) if "```" in text else limit
    chunks: list[str] = []
    remaining = text
    while len_fn(remaining) > split_limit:
        budget = _cp_budget(remaining, split_limit, len_fn)
        split_at = remaining.rfind("\n", 0, budget)
        if split_at < budget // 2:
            split_at = budget
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


# ─── Discord channel obfuscation (Bot API change, mandatory Nov 16 2026) ───────
# Channels a bot lacks VIEW_CHANNEL on are still dispatched over the Gateway with the
# name replaced by "___hidden___", sensitive fields nulled and flag 1 << 17 set; over
# HTTP they are omitted. https://discord.com/developers/docs/change-log (Aug 12, 2026)
DISCORD_CHANNEL_OBFUSCATED_FLAG = 1 << 17
DISCORD_OBFUSCATED_CHANNEL_NAME = "___hidden___"


def is_discord_channel_obfuscated(channel) -> bool:
    """True when a discord.py channel object is an obfuscated placeholder.

    Skip these wherever guild channels are enumerated (channel directory, message
    backfill): history reads and sends always fail with a permission error. Flag
    first; the sentinel name is the fallback for discord.py builds that don't
    expose the flag (a visible channel literally named ``___hidden___`` is then
    also skipped — deliberate bias toward hiding). #90154
    """
    try:
        flag_value = channel.flags.value
    except AttributeError:
        flag_value = None
    if isinstance(flag_value, int) and flag_value & DISCORD_CHANNEL_OBFUSCATED_FLAG:
        return True
    return getattr(channel, "name", None) == DISCORD_OBFUSCATED_CHANNEL_NAME


def platform_http_client(**kwargs: Any) -> Any:
    """``httpx.AsyncClient`` for a platform adapter: connect-time SSRF validation
    (``tools.url_safety.create_ssrf_safe_async_client``), every redirect hop re-checked
    (``gateway.platforms.base.ssrf_redirect_guard``, run before any caller ``response`` hooks) and the
    shared keepalive pool limits (``platform_httpx_limits()``; pass ``limits=None`` for httpx's
    defaults). Defaults ``timeout=30.0`` and ``follow_redirects=True``; other kwargs go to httpx."""
    from gateway.platforms._http_client_limits import platform_httpx_limits
    from gateway.platforms.base import ssrf_redirect_guard
    from tools.url_safety import create_ssrf_safe_async_client
    hooks = dict(kwargs.pop("event_hooks", None) or {})
    hooks["response"] = [ssrf_redirect_guard, *hooks.get("response", ())]
    kwargs.setdefault("timeout", 30.0)
    kwargs.setdefault("follow_redirects", True)
    if "limits" not in kwargs:
        kwargs["limits"] = platform_httpx_limits()
    elif kwargs["limits"] is None:
        del kwargs["limits"]
    return create_ssrf_safe_async_client(event_hooks=hooks, **kwargs)
