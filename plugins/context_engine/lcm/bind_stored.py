"""``hermes lcm bind-stored``: give stored rows their host ids outside a turn (fork-only; t_7597abfa).

A resume binds the rows from before the ids by itself (``HostUidMixin._bind_stored_rows``), but leaves out two kinds of
session: one with more than ``_BIND_ROWS`` rows after its compaction frontier, and one whose live list holds a row the
host merged from several. Here both are searched, with the same ``proven_pairs``. A merged row's stored copy gets its own
id and the merged ones, as a row stored today has them.

The live list is read as the gateway loads it on a resume, and goes through the engine's own resume up to the point
where the rows would be stored. Nothing is stored, and without ``apply`` nothing is written: the store is opened
read-only.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, cast

from persistence.conversation.messages import ConversationRequest
from persistence_assembly import open_persistence_reader

from . import host_uid
from .config import LCMConfig
from .db_bootstrap import configure_connection, refuse_schema_version_too_new
from .engine import LCMEngine
from .sqlite_util import connect_read, guard_connection
from .store import MessageStore

if TYPE_CHECKING:
    from persistence_assembly import Persistence

_COLUMNS = ("session", "why", "rows", "bound", "unproven", "new")


@dataclass(frozen=True)
class Outcome:
    """One session. ``bound``: stored rows given an id, or that would be. ``unproven``: live rows that are stored by
    their text and still have an unknown id. ``new``: live rows the store does not have by either."""
    session: str
    why: str
    rows: int
    bound: int
    unproven: int
    new: int


class _ExistingStore(MessageStore):
    """An ``lcm.db`` as it is: none of the schema work of an engine start, and read-only unless ``writable``."""

    def __init__(self, db_path: str | Path, *, writable: bool, **kwargs: Any) -> None:
        self._writable = writable
        super().__init__(db_path, **kwargs)

    def _init_db(self) -> None:
        uri = f"{self.db_path.resolve().as_uri()}?mode={'rw' if self._writable else 'ro'}"
        conn = guard_connection(connect_read(uri, uri=True, timeout=5.0, check_same_thread=False))
        self._conn = cast(sqlite3.Connection, conn)
        refuse_schema_version_too_new(self._conn)
        if self._writable:
            configure_connection(self._conn)


class _Resumed(Exception):
    """Ends the ingest where the engine has found out which live rows are stored and would store the others."""

    def __init__(self, compared: Optional[list[dict[str, Any]]], text_start: int) -> None:
        super().__init__()
        self.compared, self.text_start = compared, text_start


class _OfflineEngine(LCMEngine):
    """An engine for one resume that stores nothing."""

    def __init__(self, config: LCMConfig, home: str, *, writable: bool) -> None:
        self._writable = writable
        super().__init__(config=replace(config, replay_identity="uid"), hermes_home=home)

    def _bind_storage(self, db_path: str | Path, hermes_home: str = "") -> None:
        self._store = _ExistingStore(db_path, writable=self._writable, ingest_protection_config=self._config,
                                     hermes_home=hermes_home)

    def _payloads_from(self, scan_start: int, count: int) -> int:
        return count

    def _known_after_binding(self, messages, compared, text_start, known, decided):  # type: ignore[override]
        raise _Resumed(compared, text_start)

    def start(self, session_id: str, platform: str) -> None:
        """``on_session_start`` without its writes."""
        self._reset_session_scoped_runtime_state()
        self._ingest_cursor = 0
        self._apply_session_start_metadata(session_id, {"platform": platform})
        row = host_uid._connection(self._store).execute(
            "SELECT current_frontier_store_id FROM lcm_lifecycle_state WHERE current_session_id = ? "
            "ORDER BY updated_at DESC LIMIT 1", (session_id,)).fetchone()
        self._last_compacted_store_id = row[0] if row else 0
        self._schedule_ingest_cursor_reconciliation()

    def why_skipped(self, messages: list[dict[str, Any]]) -> str:
        """Why a resume with this live list leaves the session unbound, or ``""``."""
        if self._count_rows_after_frontier() > host_uid._BIND_ROWS:
            return "long"
        return "merged" if any(len(host_uid.uids_of(msg)) > 1 for msg in messages) else ""

    def bind(self, messages: list[dict[str, Any]], why: str, *, apply: bool) -> Outcome:
        rows = self._store.get_session_count(self._session_id)
        try:
            self._ingest_messages_unlogged(messages)
        except _Resumed as resumed:
            if resumed.compared is not None:
                return self._bind_resumed(messages, resumed.compared, resumed.text_start, why, rows, apply=apply)
        return Outcome(self._session_id, why, rows, 0, 0, 0)

    def _bind_resumed(self, messages: list[dict[str, Any]], compared: list[dict[str, Any]], start: int, why: str,
                      rows: int, *, apply: bool) -> Outcome:
        live = self._live_rows(messages, start)
        # ``bind`` leaves a row alone that has other merged ids and no own id: the dry run must not count it.
        pairs = [(store_id, own) for store_id, own in self._proven_rows(live, compared, start)
                 if not host_uid.has_other_merged_ids(self._store, store_id, own[1:])] if live.wanted else []
        bound = self._write_binding(live, pairs) if apply and live.wanted else len(pairs)
        known = live.found.keys() | {uid for _, own in pairs for uid in own}
        unknown = [idx for idx in live.rows if not (own := live.uids.get(idx)) or not known >= set(own)]
        return Outcome(self._session_id, why, rows, bound, sum(idx < start for idx in unknown),
                       sum(idx >= start for idx in unknown))


def _live_list(state: Persistence, session_id: str) -> list[dict[str, Any]]:
    """The list a resume hands the engine (``gateway/session_transcript.py`` ``load_transcript``)."""
    return [row.as_openai_message() for row in state.messages.read_conversation(
        session_id, ConversationRequest(repair_alternation=True)) if row.role != "session_meta"]


def bind_stored(home: Path, *, session_id: Optional[str] = None, every: bool = False, apply: bool = False,
                config: Optional[LCMConfig] = None) -> Iterator[Outcome]:
    """Bind ``session_id``, or without one every session that a resume leaves out; with ``every`` also those the next
    resume would bind, which would stay unbound if the text matcher were gone by then. A session without a live list, or
    one the filters keep out of the store, has nothing to resume and is passed over."""
    engine = _OfflineEngine(config or LCMConfig.from_env(), str(home), writable=apply)
    try:
        with open_persistence_reader(home) as state:
            for sid in [session_id] if session_id else host_uid.unbound_sessions(engine._store):
                if not (messages := _live_list(state, sid)):
                    continue
                row = state.sessions.list_row(sid)
                engine.start(sid, row.source if row else "")
                why = engine.why_skipped(messages)
                if engine._ingest_cursor_needs_reconcile and (why or every or session_id):
                    yield engine.bind(messages, why or "resume", apply=apply)
    finally:
        engine.shutdown()


def run(home: Path, *, session_id: Optional[str], every: bool, apply: bool) -> int:
    """The command: one line per session, then the totals. Counts only, never text."""
    total = [0, 0, 0, 0]
    sessions = 0
    print("\t".join(_COLUMNS))
    try:
        for one in bind_stored(home, session_id=session_id, every=every, apply=apply):
            counts = (one.rows, one.bound, one.unproven, one.new)
            print("\t".join([one.session, one.why, *map(str, counts)]))
            total = [a + b for a, b in zip(total, counts)]
            sessions += 1
    except sqlite3.Error as exc:
        print(f"Stopped: {type(exc).__name__}: {exc}. The sessions above are done; run the command again for the rest.")
        return 1
    print("\t".join([f"{sessions} sessions", "", *map(str, total)]))
    print("Written. The undo is in the docstring of host_uid.bind." if apply else
        "Dry run: nothing was written. --apply writes.")
    return 0
