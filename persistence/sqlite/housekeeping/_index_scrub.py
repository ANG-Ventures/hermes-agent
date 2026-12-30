"""Taking the words of deleted chats out of the full-text indexes, a few milliseconds of write lock at a time.

An FTS5 delete does not touch the segment that holds the row's words: it adds a marker in a new segment, and words,
positions and marker all stay readable in the file until one merge has read both. A user's delete therefore marks the
indexes as due, and a pass merges every segment of each into one. That is FTS5's ``'optimize'`` cut into steps: the
first ``'merge'`` with a negative page count puts all segments of that moment into one merge, the positive ones after it
carry on, and one that finds nothing to do says it is over. That holds only at a ``usermerge`` of 2 (the floor the
store's own merges set too): at FTS5's default of 4, two or three segments written meanwhile hide the open merge.

FTS5's own ``secure-delete`` option is not used: it held the write lock 8 to 10 s for a 40-message chat, and an SQLite
before 3.42 cannot read an index it touched.
"""

from __future__ import annotations

import json

from .._schema import _FTS_TABLES
from ..conversation._store.retirement import INDEX_SCRUB_DUE, mark_wal_scrub_due

__all__ = ["scrub_index_step"]

#: How far the pass is: ``{"mark": the due mark it answers, "left": [table, ...], "begun": whether the first one is}``.
PASS_KEY = "fts.scrub.pass.v1"
#: Index pages one step writes: 12 ms of write lock at the median, 26 ms at most, on a 330 MB pair of indexes.
STEP_PAGES = 100


def _present(conn) -> list[str]:
    names = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return [table for table in _FTS_TABLES if table in names]


def scrub_index_step(conn) -> bool:
    """One step, inside the caller's write transaction -> whether no delete is waiting for the indexes any more.

    A delete during a pass is newer than what that pass merges, so its mark outlives the pass and gets the next one."""
    read = "SELECT value FROM state_meta WHERE key=?"
    if (due := conn.execute(read, (INDEX_SCRUB_DUE,)).fetchone()) is None:
        return True
    saved = conn.execute(read, (PASS_KEY,)).fetchone()
    present = _present(conn)
    state = json.loads(saved[0]) if saved else {}
    mark: str = state.get("mark", due[0])
    left: list[str] = state.get("left", present)
    begun: bool = state.get("begun", False)
    while left:
        table = left[0]
        if table in present:  # else a rebuild dropped it, and its words with it
            if not begun:
                conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('usermerge', 2)")
            before = conn.total_changes
            conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('merge', ?)", (STEP_PAGES if begun else -STEP_PAGES,))
            if not begun or conn.total_changes - before >= 2:  # the INSERT itself counts as one
                conn.execute("INSERT INTO state_meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (PASS_KEY, json.dumps({"mark": mark, "left": left, "begun": True})))
                return False
        left, begun = left[1:], False
    conn.execute("DELETE FROM state_meta WHERE key=?", (PASS_KEY,))
    conn.execute("DELETE FROM state_meta WHERE key=? AND value=?", (INDEX_SCRUB_DUE, mark))
    mark_wal_scrub_due(conn)  # the log still holds the pages the merge replaced
    return due[0] == mark
