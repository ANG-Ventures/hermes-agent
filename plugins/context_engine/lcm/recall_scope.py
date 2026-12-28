"""What a caller may read of ``lcm.db`` when the host limits recall (``group_sessions.recall_scope``).

``session_search`` and the ``lcm_*`` tools answer the same question for the same people, so the host decides for both
(``EngineHost.recall_filter``). A limited caller is served by a copy of the engine whose message store holds only the
sessions that caller may recall; the tools run on it unchanged.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any, Dict, List, Optional

from .store import MessageStore


class ScopedMessageStore(MessageStore):
    """The reads of *store*, on its connection, limited to ``readable_sessions``. A row outside them reads as absent."""

    readable_sessions: frozenset[str]

    def __init__(self, store: MessageStore, readable_sessions: frozenset[str]) -> None:
        self.__dict__.update(vars(store))
        self.readable_sessions = readable_sessions

    def close(self) -> None:
        """The connection is the engine's own store's to close; ``__del__`` comes here too."""

    def _limit_sessions(self, where: list[str], args: list[Any], column: str, session_id: str | None) -> None:
        super()._limit_sessions(where, args, column, session_id)
        where.append(f"{column} IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(sorted(self.readable_sessions)))

    def _session_load_where(self, session_id: str, **filters: Any) -> tuple[list[str], list[Any]]:
        where, args = super()._session_load_where(session_id, **filters)
        return (where if session_id in self.readable_sessions else [*where, "0"]), args

    def get(self, store_id: int) -> Optional[Dict[str, Any]]:
        row = super().get(store_id)
        return row if row is not None and row["session_id"] in self.readable_sessions else None

    def get_batch(self, store_ids: List[int]) -> Dict[int, Dict[str, Any]]:
        return {store_id: row for store_id, row in super().get_batch(store_ids).items()
                if row["session_id"] in self.readable_sessions}

    def load_session_window(self, session_id: str, **window: Any) -> List[Dict[str, Any]]:
        return super().load_session_window(session_id, **window) if session_id in self.readable_sessions else []

    def scan_evidence_rows(self, *, limit: int = 4096) -> Dict[str, Any]:
        """``truncated``: rows left out are not whole-corpus coverage, and the caller must not take them for it."""
        scan = super().scan_evidence_rows(limit=limit)
        rows = [row for row in scan["rows"] if row["session_id"] in self.readable_sessions]
        return {**scan, "rows": rows, "returned_rows": len(rows), "truncated": True}


def _stored_sessions(store: MessageStore) -> list[str]:
    with store._write_lock:
        connection = store.connection
        return [] if connection is None else [
            str(row[0]) for row in connection.execute("SELECT DISTINCT session_id FROM messages")]


def recall_reader(engine: Any) -> Any:
    """*engine*, or the copy a limited caller's tools run on. The chat the caller is in stays readable: it is the
    context being answered. What LCM derives from all sessions together names no session to judge it by, so a limited
    caller goes without it."""
    host = engine._engine_host
    admits: Callable[[str], bool] | None = host.recall_filter() if host is not None else None
    if admits is None:
        return engine
    reader = copy.copy(engine)
    reader._store = ScopedMessageStore(engine._store, frozenset(
        [engine.current_session_id, *filter(admits, _stored_sessions(engine._store))]))
    reader._assertions = reader._query_views = reader._adaptive_retrieval = None
    return reader


def may_read(engine: Any, session_id: str) -> bool:
    readable = getattr(engine._store, "readable_sessions", None)
    return readable is None or session_id in readable


def readable_sessions(engine: Any) -> Optional[list[str]]:
    """The sessions a search of vectors, which has its own connection, is limited to; None for all of them."""
    readable = getattr(engine._store, "readable_sessions", None)
    return None if readable is None else sorted(readable)
