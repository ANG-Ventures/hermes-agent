"""Append-only mutation journal for kanban boards.

Provenance (card t_357330bf, 2026-09-21): ``~/.hermes/kanban`` was rmtree'd
wholesale twice in 19 hours. 64 boards / 2,525 tasks were restored from an
11-hour-old snapshot, but everything written after that snapshot was gone --
and on the subs-ace board the **comment threads were the only unrecoverable
part**: cards could be reconstructed from other sources, the discussion could
not.

That is what this module exists for. A periodic snapshot bounds loss to the
snapshot interval; an append-only journal bounds it to a single fsync. The two
are complements, not alternatives:

    snapshot (hourly, scripts/kanban-boards-backup.sh)  +  THIS (per mutation)
    = restore the snapshot, replay the journal tail, lose nothing.

Design constraints, each learned from the incident:

* **Outside the kanban home.** The journal lives under
  ``<root>/state/kanban-journal/``, NOT under ``<root>/kanban/``. The deleter
  took the whole kanban directory; a journal inside it would have died with the
  data it was meant to protect.
* **Append-only, one JSON line per mutation, fsync'd.** No rewrite path, no
  truncation, no compaction in the write path. A junk line is the first part of
  a record whose write was cut short, by a crash or by a disk that took only a
  part of it; the reader skips it. After a short write the whole record follows
  further down. Every write starts with a newline, so the torn part never runs
  into the next record, whichever process writes that one. Hence the blank lines.
* **The journal carries the PAYLOAD, not just the event kind.** ``task_events``
  already records that a comment happened (author + length); it does not record
  the body. Journaling events alone would have preserved the metadata of the
  lost subs-ace threads and none of their content.
* **Never breaks a board write.** Every failure path is swallowed and counted.
  A full disk, a read-only mount or a permissions error must degrade the
  journal, never refuse the mutation the user asked for. Use
  :func:`journal_health` to surface degradation.

Format: one JSON object per line, newline-terminated, UTF-8::

    {"ts": 1790042161.123, "board": "subs-ace", "actor": "apollo",
     "task_id": "t_8388f4f6", "kind": "commented",
     "payload": {"author": "apollo", "body": "...", "session_ref": "a14..."}}

``seq`` (epoch nanoseconds, taken under the board's write lock) gives the commit order, which is not always the
order in the file: a board write puts its lines there once the lock is free. It is the wall clock, as ``ts`` is, and
turns round when the clock is set back.
``mono`` (this boot's id, and the nanoseconds of the monotonic clock, taken under the same lock) gives the commit order
of two lines of one boot whatever is done to the wall clock. :func:`read_entries` sorts by it, and by ``seq`` where one
of the two lines has none. Replay finds the end of a snapshot by it.
``ts`` is the epoch the event row was stamped with; replay matches rows by it. A line taken later than that second has
the wall clock of that moment, which belongs to its ``mono``, as ``wall``. ``kind`` mirrors the ``task_events`` vocabulary plus the content-bearing kinds this
module adds (``comment_body``, ``task_body``, ``result``).

``close_condition`` lines carry a whole row of ``close_conditions``, and only a build that has hermes-agent#2306
(dbb7b9fc8aa) writes or understands them:

* Replay a journal that has such lines with a build that has #2306. An older one restores each line as an audit event
  and leaves the row as the snapshot had it.
* For close rows a journal is complete only from the time on when every process that writes the board runs #2306.
  Older builds wrote the row and no line, with ``records.close`` in ``shadow`` or ``on``, so nothing restores a gate
  or a settlement of that time: take a snapshot after the last process was updated, and restore from that or a newer one.
* A close written while the clock is set back comes back only when every process that writes the board runs
  hermes-agent#2509 (59b25bec3d15), not only #2306. Older builds write no ``line_id``: when one of them wrote the
  snapshot's newest event, nothing says where in the file the snapshot ends, and replay goes by the time alone.
* Two more cases need every one of them to write ``mono`` as well: a line that reached the file before an older one, with
  the clock set back between the two, and a board that was once restored without its journal (a later clock can make the
  lost lines look new). For both rules, too: take a new snapshot after the last process was updated.
"""

from __future__ import annotations

import errno
import functools
import json
import logging
import math
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = [
    "journal_dir",
    "journal_path",
    "append",
    "OpenJournal",
    "read_entries",
    "journal_health",
    "JOURNAL_DISABLED_ENV",
]

JOURNAL_DISABLED_ENV = "HERMES_KANBAN_JOURNAL"
"""Set to ``off`` to disable journaling (operator escape hatch)."""

# Counters for :func:`journal_health`. Degradation must be VISIBLE: a journal
# that silently stopped writing is the same class of failure as the backup tier
# that silently stopped on 2026-08-09 and was not noticed for six weeks.
_stats_lock = threading.Lock()
_stats: Dict[str, Any] = {"written": 0, "failed": 0, "last_error": None, "last_write": None}

_write_lock = threading.Lock()

_REORDER_NS = 60 * 10**9
"""How far apart in time :func:`read_entries` still puts two swapped lines back in order. A line is late by the time
between its COMMIT and its write: at most a few seconds."""


def _root() -> Path:
    """The hermes root, resolved exactly as the rest of kanban_db resolves it.

    ``kanban_home()`` is the root DIRECTORY (``<root>``), not ``<root>/kanban``
    -- ``boards_root()`` builds ``kanban_home() / "kanban" / "boards"`` on top
    of it. Reusing it keeps the journal on the same root as the data it
    protects, including under ``HERMES_KANBAN_SANDBOX``.
    """
    from hermes_cli import kanban_db

    return kanban_db.kanban_home()


def journal_dir() -> Path:
    """``<root>/state/kanban-journal`` -- deliberately OUTSIDE ``<root>/kanban``."""
    override = (os.environ.get("HERMES_KANBAN_JOURNAL_DIR") or "").strip()
    if override:
        return Path(override)
    return _root() / "state" / "kanban-journal"


def journal_path(board: Optional[str]) -> Path:
    """The journal file for ``board``."""
    slug = (board or "default").strip() or "default"
    slug = slug.replace("/", "_").replace("..", "_")
    return journal_dir() / (slug + ".jsonl")


def disabled() -> bool:
    return (os.environ.get(JOURNAL_DISABLED_ENV) or "").strip().lower() == "off"


class OpenJournal:
    """The journal lines of one board write. They are kept here while the write lock is held, go to the file in one
    write as soon as COMMIT has returned (:meth:`write_out`), and get their fsync before the board call returns.

    Nothing touches the file under the lock. An fsync takes seconds on a busy disk (t_5f2a0f7b), and macOS now and then
    stops every write that makes a file longer, on the whole APFS container, for 0.1 to 1 s (t_da0ad835): each time
    all other board writers waited too. Dropping it without the call, as a rollback does, drops the lines."""

    def __init__(self, board: Optional[str]) -> None:
        self.board = board
        self._fd: Optional[int] = None
        self._lines: List[bytes] = []

    def add(self, line: bytes) -> None:
        self._lines.append(line)

    def take_lines(self, other: OpenJournal) -> None:
        self._lines += other._lines
        other._lines = []

    def write_out(self) -> bool:
        """Put the lines in the file, without the fsync. Never raises; True when all of them are in it."""
        lines, self._lines = self._lines, []
        if not lines:
            return True
        count, stuck = len(lines), False
        try:
            if self._fd is None:
                path = journal_path(self.board)
                path.parent.mkdir(parents=True, exist_ok=True)
                # O_APPEND: concurrent writers from separate processes interleave
                # whole lines rather than overwriting each other. The kanban CLI,
                # the gateway and the dispatcher are all separate processes.
                self._fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            while lines:
                # The disk may take only a part. Never write just the rest: another process's line can be behind the
                # torn record by now. That record is written again, whole.
                data = b"\n" + b"".join(lines)
                taken = os.write(self._fd, data)
                whole = data.count(b"\n", 1, taken + 1)     # + 1: the next write's newline can end the last one
                if stuck and not whole:
                    raise OSError(errno.EIO, "the journal file takes no whole line")
                lines, stuck = lines[whole:], not whole
        except (OSError, ValueError) as exc:
            _note_failure(exc, len(lines))
        if len(lines) < count:
            with _stats_lock:
                _stats["written"] += count - len(lines)
                _stats["last_write"] = time.time()
        return not lines

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __call__(self) -> bool:
        """Write what :meth:`write_out` has not, then the fsync owed for the lines. Never raises; False when one failed."""
        written = self.write_out()
        # fsync, not just flush: the incident's failure mode was an
        # abrupt loss of the whole directory tree, and a write sitting
        # in the page cache is a write that did not happen.
        try:
            try:
                if self._fd is not None:
                    os.fsync(self._fd)
            finally:
                self.close()
        except OSError as exc:
            _note_failure(exc)
            return False
        return written

    __del__ = close


@functools.lru_cache(maxsize=1)
def _boot() -> str:
    """Asked once: every line needs it under the board's lock, and no process outlives its boot."""
    # Not at module top: it loads kanban_db, and the CLI parser imports this module.
    from hermes_cli.kanban_db_connect import _boot_id

    return _boot_id()


def monotonic() -> list:
    """``mono`` of a line, as of now; empty when the boot has no id."""
    boot = _boot()
    return [boot, time.monotonic_ns()] if boot else []


def append(
    board: Optional[str],
    task_id: Optional[str],
    kind: str,
    payload: Optional[dict] = None,
    *,
    actor: Optional[str] = None,
    run_id: Optional[int] = None,
    ts: Optional[float] = None,
    seq: Optional[int] = None,
    line_id: Optional[str] = None,
    mono: Optional[list] = None,
    wall: Optional[float] = None,
    into: Optional[OpenJournal] = None,
) -> bool:
    """Append one mutation record. Returns True when it reached the disk (with ``into``: when ``into`` has the
    line, and the caller owes the write and the fsync, by calling ``into``).

    NEVER raises. A journal failure must not fail the board write that
    triggered it -- the journal is a safety net, and a safety net that can
    break the thing it protects is a liability. Failures are counted and
    surfaced through :func:`journal_health`.

    ``ts``: the clock reading the event row was stamped with. Replay matches rows by their second, so a
    second reading taken here could fall into the next one and restore the event twice.
    ``seq``: its place in the commit order, for a caller that took it under the lock and writes the line later.
    ``line_id``: random, and also in the event row the line is for.
    ``mono``: :func:`monotonic` as of the board write, for a caller that writes the line later.
    ``wall``: the wall clock at ``mono``, when ``ts`` is an earlier second than that.
    """
    if disabled():
        return False
    mono = monotonic() if mono is None else mono
    record = {
        "ts": time.time() if ts is None else ts,
        "seq": time.time_ns() if seq is None else seq,
        "board": (board or "default"),
        "kind": kind,
        "task_id": task_id,
        "actor": actor,
        "run_id": run_id,
        "payload": payload if payload is not None else {},
        **({"line_id": line_id} if line_id else {}),
        **({"mono": mono} if mono else {}),
        **({"wall": wall} if wall is not None else {}),
    }
    try:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        _note_failure(exc)
        return False

    data = (line + "\n").encode("utf-8", "replace")    # half a surrogate pair is no text, and no board can hold it
    if into is not None:        # the caller has the board's write lock: no file, and no wait for a thread that writes one
        into.add(data)
        return True
    with _write_lock:
        journal = OpenJournal(board)
        journal.add(data)
        return journal()


def _note_failure(exc: BaseException, lost: int = 0) -> None:
    """``lost``: how many lines did not get into the file."""
    logger.warning("kanban journal: %d line(s) lost: %s", lost, exc)
    with _stats_lock:
        _stats["failed"] += lost or 1
        _stats["last_error"] = exc.__class__.__name__ + ": " + str(exc)


def stamp(record: dict, field: str = "ts") -> float:
    """The ``ts`` of a line; 0 when it has none that can be read."""
    try:
        return float(record.get(field) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def mono_gap(record: dict, other: dict) -> Optional[float]:
    """How many nanoseconds after ``other`` was ``record`` written; None when one of them has no ``mono``. Of two boots
    only the order is known, by the place in the file: no writer lives through a reboot."""
    a, b = record.get("mono"), other.get("mono")
    if not (isinstance(a, list) and isinstance(b, list) and len(a) == len(b) == 2
            and isinstance(a[1], int) and isinstance(b[1], int)):
        return None
    if a[0] == b[0]:
        return a[1] - b[1]
    return math.inf if record["pos"] > other["pos"] else -math.inf


def read_entries(board: Optional[str], *, since: float = 0.0) -> Iterator[dict]:
    """Yield journal records for ``board``, oldest first: in commit order, by ``mono``, or by ``seq`` between two
    records of which one has no ``mono``. A record
    without a ``seq`` (older code wrote it) keeps its place in the file, and so does one that got there more than
    60 s after its commit (``_REORDER_NS``): sorting those too would mean holding the whole file.

    Each record gets its place in the file as ``pos``: the only order that no clock can turn round.

    A torn line -- the expected shape after a crash mid-write or a short write --
    is skipped, not raised on. Anything else malformed is skipped too: a
    replay tool must be able to recover everything that IS readable rather
    than refusing the whole file over one bad byte.
    """
    held: Deque[Tuple[int, dict]] = deque()     # in commit order; a line is seldom late, so the search below is short
    newest = 0

    def gap(one: Tuple[int, dict], other: Tuple[int, dict]) -> float:
        known = mono_gap(one[1], other[1])
        return one[0] - other[0] if known is None else known

    for n, record in enumerate(_file_entries(board, since)):
        record["pos"] = n
        seq = record.get("seq")
        if not held and not isinstance(seq, int):       # the lines from before ``seq``, gigabytes of them: not held here
            yield record
            continue
        key = seq if isinstance(seq, int) else newest
        newest = max(newest, key)
        entry, at = (key, record), len(held)
        while at and gap(entry, held[at - 1]) < 0:
            at -= 1
        held.insert(at, entry)
        while gap(entry, held[0]) > _REORDER_NS:
            yield held.popleft()[1]
    for _, record in held:
        yield record


def _file_entries(board: Optional[str], since: float) -> Iterator[dict]:
    path = journal_path(board)
    if not path.exists():
        return
    with path.open("r", encoding="utf-8-sig", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            try:
                if float(record.get("ts") or 0.0) < since:
                    continue
            except (TypeError, ValueError):
                pass
            yield record


def journal_health() -> dict:
    """Counters for a watchdog: writes, failures, last error, last write."""
    with _stats_lock:
        out = dict(_stats)
    out["enabled"] = not disabled()
    try:
        out["dir"] = str(journal_dir())
    except Exception:  # pragma: no cover - defensive
        out["dir"] = None
    return out
