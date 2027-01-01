"""Taking the words of deleted chats out of the full-text indexes, a few milliseconds of write lock at a time.

An FTS5 delete does not touch the segment that holds the row's words: it adds a marker in a new segment, and words,
positions and marker all stay readable in the file until one merge has read both. A user's delete therefore marks the
indexes as due, and a pass merges every segment of each into one. That is FTS5's ``'optimize'`` cut into steps: the
first ``'merge'`` with a negative page count puts all segments of that moment into one merge, the positive ones after it
carry on, and one that finds nothing to do says it is over. That holds only at a ``usermerge`` of 2 (the floor the
store's own merges set too): at FTS5's default of 4, two or three segments written meanwhile hide the open merge.

A merge drops delete markers only when it writes to the last level of the index. A lone segment is not merged again, and
segments that share a level are merged into the next one, which need not be the last: ``spread_segments`` first gives
the index a layout that FTS5 merges into a new last level.

That new level is there to stay: FTS5 adds one or two per merge of a whole index and takes none away before the index is
rebuilt, up to 65. Its automatic merge may write 64 pages for each of them inside one message's commit, so
``_drop_empty_levels`` takes the empty ones out of the index's structure record.

A pass writes the whole index again, however small the deleted chat: each new page and the old one it replaces, zeroed by
``secure_delete``, go through the log and then to scattered places of the file, 31 to 75 KB on a Mac's drive for a page of
4 KB. So on a large index one pass a week takes the words of all deletes since the last one began (``pass_waits``), as in
``lcm.db``: the owner's ruling for that store (2026-12-30) holds here too.

FTS5's own ``secure-delete`` option is not used: it held the write lock 8 to 10 s for a 40-message chat, and an SQLite
before 3.42 cannot read an index it touched.
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Optional

from .._schema import _FTS_TABLES
from .._side_checkpoint import truncating_checkpoint
from ..conversation._store.retirement import INDEX_SCRUB_DUE, mark_wal_scrub_due

__all__ = ["CHECKPOINT_STEPS", "optimize_index", "pass_waits", "room_for_steps", "scrub_index_step", "settle_index_scrub"]

logger = logging.getLogger("hermes_state")

#: How far the pass is: ``{"mark": the due mark it answers, "left": [table, ...], "begun": whether the first one is,
#: "version": PASS_VERSION}``.
PASS_KEY = "fts.scrub.pass.v1"
#: A pass that another version of ``scrub_index_step`` left open starts again on every index: before 2, a merge began
#: without ``spread_segments`` and could keep the markers.
PASS_VERSION = 2
#: When the last pass began, a Unix time. Key, week and rule are those of ``lcm.db`` (``index_pass.py`` of its engine,
#: which the core does not import).
BEGAN_AT_KEY = "fts.scrub.began_at.v1"
#: From the start of one pass over a large index to the start of the next.
PASS_EVERY_S = 7 * 86400.0
#: An index over this size is large. A smaller one is merged on the next tick after a delete.
WEEKLY_OVER_BYTES = 500_000_000
#: What FTS5 fills of an index page.
_PAGE_BYTES = 4050
#: The structure record of an index when ``optimize_index`` was last through with it, as hex; the table's name follows.
_OPTIMIZED_PREFIX = "fts.optimized.v1."
#: Index pages one step writes: 12 ms of write lock at the median, 26 ms at most, on a 330 MB pair of indexes.
STEP_PAGES = 100
#: Steps between two looks at the disk and the ``-wal`` (``room_for_steps``). On a store of 800 MB beside two writers
#: the log reaches 100 to 150 MB; the most measured is 168 MB, after a look that a reader kept from emptying it.
CHECKPOINT_STEPS = 20
#: The size of a ``-wal`` that could not be emptied, because a reader holds it, at which the pass waits.
WAL_BYTES_MAX = 64 << 20
#: Free disk below which the pass waits: more than those 168 MB, all of them new.
FREE_BYTES_MIN = 256 << 20
#: How long emptying the ``-wal`` may hold other writers up while it waits for a reader.
_CHECKPOINT_WAIT_MS = 20
#: Levels of an index when a pass begins its merge, which adds two. 13 is what FTS5 builds by itself in a store of 2.5 GB:
#: on a lower level the merged segment, nearly the whole index, would meet newer ones and be rewritten more often.
LEVELS_KEPT = 11
#: Whether this process has said that it could not take the empty levels out of an index (``_trim_levels``).
_trim_failure_logged = False
#: A filler row's text: a few leaf pages in the index of either tokenizer, while its delete marker takes one.
_FILLER = "xxx " * 10_000


#: The indexes of ``state.db``, each with the column its words come from.
_STATE_INDEXES = dict.fromkeys(_FTS_TABLES, "content")


def _present(conn, indexes: Mapping[str, str]) -> list[str]:
    names = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return [table for table in indexes if table in names]


def _varint(block: bytes, at: int) -> tuple[int, int]:
    """The SQLite varint at *at* -> (its value, where the next one starts). None in a structure record is 9 bytes long."""
    value = 0
    while block[at] & 128:
        value, at = value << 7 | block[at] & 127, at + 1
    return value << 7 | block[at], at + 1


def segments(conn, table: str) -> list[tuple[int, int, int]]:
    """``(segment id, first page, last page)`` of the segments of *table*. A merge that is open has moved the first page
    of each segment it reads up to where it is. The layout is that in ``_drop_empty_levels``."""
    block, = conn.execute(f"SELECT block FROM {table}_data WHERE id=10").fetchone()
    count, at = _varint(block, 4)
    _total, at = _varint(block, at)
    _written, at = _varint(block, at)
    found = []
    for _level in range(count):
        _merging, at = _varint(block, at)
        held, at = _varint(block, at)
        for _segment in range(held):
            segment, at = _varint(block, at)
            first, at = _varint(block, at)
            last, at = _varint(block, at)
            found.append((segment, first, last))
    return found


def _drop_empty_levels(conn, table: str) -> None:
    """Take empty levels out of the structure record of *table*, the highest first, down to ``LEVELS_KEPT`` levels. FTS5
    has no command for it. The order of the levels, which is the age of their segments, stays, and so does a merge that
    is open: neither its level nor the next one is empty. FTS5 reads the record again after a ``'merge'`` command, so
    this comes right after one; a connection that still had the old record would only bring the empty levels back.

    The record: a 4-byte cookie, then varints: levels, segments, a write counter, and for each level its merging and
    all its segments and three numbers for each of these. The layout of an index of another kind is left alone, and a
    record that does not read as this one to its last byte raises ``ValueError`` or ``IndexError``, unwritten."""
    block, = conn.execute(f"SELECT block FROM {table}_data WHERE id=10").fetchone()
    if block[4:8] == b"\xff\0\0\1":  # a contentless index that takes deletes
        return
    count, start = _varint(block, 4)
    total, at = _varint(block, start)
    _written, at = _varint(block, at)
    head, levels, found = block[start:at], [], 0
    for _level in range(count):
        begin = at
        _merging, at = _varint(block, at)
        segments, at = _varint(block, at)
        found += segments
        for _number in range(3 * segments):
            _value, at = _varint(block, at)
        levels.append(block[begin:at])
    if at != len(block) or found != total:
        raise ValueError(f"{len(block) - at} bytes after the last level, {found} segments for {total}")
    for n in reversed(range(count)):
        if len(levels) > LEVELS_KEPT and levels[n] == b"\0\0":
            del levels[n]
    if len(levels) > 127:  # the count is written as one byte; FTS5 itself stops at 65
        raise ValueError(f"{len(levels)} levels")
    if len(levels) < count:
        conn.execute(f"UPDATE {table}_data SET block=? WHERE id=10",
                     (block[:4] + bytes([len(levels)]) + head + b"".join(levels),))


def _trim_levels(conn, table: str) -> None:
    """``_drop_empty_levels``, but a failure leaves the index as it is and the caller goes on: more levels make later
    writes slow, while a pass that stops here keeps the words of a deleted chat. An SQLite in defensive mode, for one,
    refuses every write to an index's own tables."""
    global _trim_failure_logged
    try:
        _drop_empty_levels(conn, table)
    except Exception as exc:
        if not conn.in_transaction:  # a full disk or an I/O error ended it: what follows would commit by itself
            raise
        if not _trim_failure_logged:
            _trim_failure_logged = True
            logger.warning("Could not take the empty levels out of the search index %s (%s: %s). The words of deleted "
                           "sessions are cleared all the same; messages written meanwhile can be slow. Said once per "
                           "process", table, type(exc).__name__, exc)


def spread_segments(conn, table: str, column: str = "content") -> None:
    """Leave the segments of *table* on two levels at least, whatever levels they were on, inside the caller's write
    transaction: the next ``'optimize'`` or negative ``'merge'`` then puts all of them into a merge to a new last level.

    A filler row is written, merged for a page and deleted. Its marker is a new segment on the first level. What the
    merge finished is on a higher one, and longer than the marker, else FTS5 would move it down beside it; what it did
    not finish spans two levels. Message ids start at 1, so row 0 is free.

    The levels are trimmed before the filler is deleted: in the inline layout that delete has the connection read the
    structure record and keep it, and the next merge would write the old one back."""
    conn.execute(f"INSERT INTO {table}(rowid, {column}) VALUES(0, ?)", (_FILLER,))
    conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('merge', -1)")
    _trim_levels(conn, table)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (f"{table}_content",)).fetchone():  # the inline layout
        conn.execute(f"DELETE FROM {table} WHERE rowid=0")
    else:
        conn.execute(f"INSERT INTO {table}({table}, rowid, {column}) VALUES('delete', 0, ?)", (_FILLER,))


def optimize_index(conn, table: str) -> None:
    """Merge *table* into one segment without delete markers, inside the caller's write transaction, which lasts as long
    as the index is large. One that nothing has written to since the last time is left alone: ``spread_segments`` would
    have it rewritten whole again. Its structure record tells, which counts every page ever written to the index."""
    def structure() -> str:
        return conn.execute(f"SELECT hex(block) FROM {table}_data WHERE id=10").fetchone()[0]
    key = _OPTIMIZED_PREFIX + table
    if conn.execute("SELECT 1 FROM state_meta WHERE key=? AND value=?", (key, structure())).fetchone():
        return
    spread_segments(conn, table)  # else 'optimize' can keep the words of deleted messages
    conn.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
    _put(conn, key, structure())


def _put(conn, key: str, value: str, meta: str = "state_meta") -> None:
    conn.execute(f"INSERT INTO {meta}(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _get(conn, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM state_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def pass_waits(conn) -> bool:
    """Whether the deletes that are due in ``state.db`` wait for the week to be over: its index is large, and the last
    pass has ended and began less than seven days ago. A pass that is open goes on to its end. A few reads."""
    if _get(conn, INDEX_SCRUB_DUE) is None or _get(conn, PASS_KEY) is not None:
        return False
    since = time.time() - float(_get(conn, BEGAN_AT_KEY) or 0.0)
    if not 0 <= since < PASS_EVERY_S:  # below 0 the clock was set back: nobody knows when the week is over
        return False
    pages = sum(last - first + 1 for table in _present(conn, _STATE_INDEXES) for _segment, first, last in segments(conn, table))
    return pages * _PAGE_BYTES > WEEKLY_OVER_BYTES


def settle_index_scrub(conn, mark: Optional[str]) -> None:
    """``optimize_index`` has merged every index since *mark* was the due mark: that was this week's pass, and an open one
    has nothing left to do. A later delete's mark stays."""
    if mark is not None:
        _put(conn, BEGAN_AT_KEY, str(time.time()))
        conn.execute("DELETE FROM state_meta WHERE key=? OR (key=? AND value=?)", (PASS_KEY, INDEX_SCRUB_DUE, mark))
        mark_wal_scrub_due(conn)


def room_for_steps(holder) -> bool:
    """Whether the next ``CHECKPOINT_STEPS`` steps may run. A pass writes its indexes several times over, all of it
    through the ``-wal``, and a full disk stops every write to the store: so the log is emptied here, and a disk without
    room or a reader that holds the log ends the tick. A PASSIVE checkpoint alone does not do: SQLite starts the log over
    only at a write that finds all of it copied, and beside other writers none does."""
    emptied = holder._try_wal_checkpoint(partial(truncating_checkpoint, wait_ms=_CHECKPOINT_WAIT_MS))
    free = shutil.disk_usage(holder.db_path.parent).free
    if free < FREE_BYTES_MIN:
        logger.warning("The words of deleted sessions stay in the search index of %s for now: clearing them needs %d MB "
                       "of free disk and %d MB are free. It goes on by itself when there is room",
                       holder.db_path, FREE_BYTES_MIN >> 20, free >> 20)
        return False
    wal = Path(f"{holder.db_path}-wal")
    return bool(emptied) or not wal.exists() or wal.stat().st_size <= WAL_BYTES_MAX


def scrub_index_step(conn, indexes: Mapping[str, str] = _STATE_INDEXES, meta: str = "state_meta") -> bool:
    """One step, inside the caller's write transaction -> whether no delete is waiting for the indexes any more.

    A delete during a pass is newer than what that pass merges, so its mark outlives the pass and gets the next one.
    *indexes* and *meta*, the key/value table that holds the marks, are those of the file *conn* is of."""
    read = f"SELECT value FROM {meta} WHERE key=?"
    if (due := conn.execute(read, (INDEX_SCRUB_DUE,)).fetchone()) is None:
        return True
    saved = conn.execute(read, (PASS_KEY,)).fetchone()
    if meta == "state_meta" and (saved is None or _get(conn, BEGAN_AT_KEY) is None):  # a plugin keeps its own clock
        _put(conn, BEGAN_AT_KEY, str(time.time()))  # the second case: a release without this key began the pass
    present = _present(conn, indexes)
    state = json.loads(saved[0]) if saved else {}
    if state.get("version") != PASS_VERSION:
        state = {}
    mark: str = state.get("mark", due[0])
    left: list[str] = state.get("left", present)
    begun: bool = state.get("begun", False)
    while left:
        table = left[0]
        if table in present:  # else a rebuild dropped it, and its words with it
            if not begun:
                conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('usermerge', 2)")
                spread_segments(conn, table, indexes[table])
            before = conn.total_changes
            conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('merge', ?)", (STEP_PAGES if begun else -STEP_PAGES,))
            if not begun or conn.total_changes - before >= 2:  # the INSERT itself counts as one
                _put(conn, PASS_KEY, json.dumps({"mark": mark, "left": left, "begun": True, "version": PASS_VERSION}), meta)
                return False
        left, begun = left[1:], False
    conn.execute(f"DELETE FROM {meta} WHERE key=?", (PASS_KEY,))
    conn.execute(f"DELETE FROM {meta} WHERE key=? AND value=?", (INDEX_SCRUB_DUE, mark))
    if meta == "state_meta":
        mark_wal_scrub_due(conn)  # the log still holds the pages the merge replaced
    return due[0] == mark
