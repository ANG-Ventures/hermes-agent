"""Session activity stamps waiting for one shared write.

Every running turn stamps its session about once a minute, from its own threads. Each stamp used to queue alone for
the store's writer mutex, so one long hold refused them all and a refused stamp was lost. Here a stamp waits in memory
and one thread at a time writes every waiting stamp in a single statement."""

import sqlite3
import threading
from typing import NamedTuple, Optional

from persistence.sqlite._holder import StoreHolder


class ActivityStamp(NamedTuple):
    at: float
    description: str
    provenance: str


class ActivityStamps:
    """The newest unwritten stamp per session of one holder. A stamp leaves only once its write committed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._writer = threading.Lock()
        self._waiting: dict[str, ActivityStamp] = {}
        self._writing: dict[str, ActivityStamp] = {}

    def put(self, session_id: str, stamp: ActivityStamp) -> None:
        with self._lock:
            waiting = self._waiting.get(session_id)
            if waiting is None or waiting.at < stamp.at:
                self._waiting[session_id] = stamp

    def blank(self, session_id: str, unlabelled: str) -> Optional[float]:
        """Empty the labels of *session_id*'s waiting stamp and return its time, None when there is none. The
        stamp stays: a write in progress may still commit the old labels, and the next one then clears them."""
        with self._lock:
            waiting = self._waiting.get(session_id)
            if waiting is None:
                return None
            self._waiting[session_id] = ActivityStamp(waiting.at, "", unlabelled)
            return waiting.at

    def write_waiting(self, holder: StoreHolder) -> None:
        """Write what waits, unless another thread already does."""
        while self.claim():
            try:
                holder._execute_write(self.write, patience_s=holder._ACTIVITY_WRITE_PATIENCE_S)
                self.settle()
            finally:
                self.release()

    def claim(self) -> bool:
        """True when stamps wait and the caller is now their one writer (it must ``release()``). False leaves them
        to the current writer, which claims again after its release and so finds a stamp put meanwhile."""
        return bool(self._waiting) and self._writer.acquire(blocking=False)

    def release(self) -> None:
        self._writer.release()

    def write(self, conn: sqlite3.Connection) -> None:
        """Write every waiting stamp, never moving ``last_activity_at`` backwards (an equal time still writes: it
        is a blanked stamp). One statement: each step of a statement hands the GIL over, which under load costs
        far more than the update."""
        with self._lock:
            self._writing = dict(self._waiting)
        if not self._writing:
            return
        conn.execute(
            f"WITH stamp(id, at, description, provenance) AS (VALUES {', '.join(['(?, ?, ?, ?)'] * len(self._writing))}) "
            "UPDATE sessions SET last_activity_at = stamp.at, last_activity_description = stamp.description, "
            "last_activity_provenance = stamp.provenance FROM stamp "
            "WHERE sessions.id = stamp.id AND (last_activity_at IS NULL OR last_activity_at <= stamp.at)",
            [value for session_id, stamp in self._writing.items() for value in (session_id, *stamp)])

    def settle(self) -> None:
        """The write committed: forget what it wrote, keep any newer stamp."""
        with self._lock:
            for session_id, stamp in self._writing.items():
                if self._waiting.get(session_id) is stamp:
                    del self._waiting[session_id]


def activity_stamps(holder: StoreHolder) -> ActivityStamps:
    return vars(holder).setdefault("_activity_stamps", ActivityStamps())
