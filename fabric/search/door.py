"""The door that also answers reads: the receiver's own listener with four more calls, or the same door over a
read-only fallback copy.

- ``search``: the store's message search over every conversation of the central store, tails beside it.
- ``age``: whether this is a fallback copy, and up to when the copy holds what the receiver held.
- ``heads``: every session's epoch and chain head.
- ``behind``: which of another store's ``heads`` this store does not hold.

At the receiver every call of ``fabric.receiver`` stays one at a time, its body included: they share the one writer.
The four calls here read through connections of their own, so a long search delays no push.

A fallback copy is opened read-only for each call and let go before the answer is sent: the process that lays the
receiver's pages into the copy waits for its readers. ``push``, ``keep`` and ``purge`` are refused there.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import asdict
from http.server import HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from fabric.receiver import CentralStore, service
from persistence.conversation.search import SearchHit, SearchSort, SenderScope
from persistence_assembly import open_persistence_reader

from . import index

MAX_HITS = 1_000
#: ``behind`` carries one head per session, about 150 bytes each.
MAX_READ_BODY_BYTES = 32 * 1024 ** 2
_PAGE = 500
_PATIENCE_S = 5.0
_READ_ONLY = "this is a read-only fallback copy of the central store: nothing is written here"
#: Arguments of ``search`` handed to the store's ``search_messages`` as they came.
_FILTERS = ("source_filter", "exclude_sources", "role_filter", "after_ts", "before_ts", "session_ids")
_TAIL_ROWS = """
SELECT t.tail_id, t.session_id, t.host, t.epoch, r.row, json_extract(s.export, '$.session.source'),
       json_extract(s.export, '$.session.user_id'), json_extract(s.export, '$.session.chat_id'),
       json_extract(s.export, '$.session.chat_type'), json_extract(s.export, '$.session.started_at')
FROM copy_tails t JOIN copy_rows r ON r.session_id = t.session_id AND r.tail_id = t.tail_id
JOIN copy_sessions s ON s.session_id = t.session_id"""
_HEADS = """
SELECT s.session_id, s.epoch,
       (SELECT batch_hash FROM copy_chain c WHERE c.session_id = s.session_id ORDER BY seq DESC LIMIT 1)
FROM copy_sessions s"""
_HOLDS = """
SELECT epoch, EXISTS (SELECT 1 FROM copy_chain c WHERE c.session_id = s.session_id AND c.batch_hash = ?)
FROM copy_sessions s WHERE session_id = ?"""


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _read_only(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=_PATIENCE_S, isolation_level=None)


def _within(value: Optional[float], low: Optional[float], high: Optional[float]) -> bool:
    return (low is None or (value or 0) >= low) and (high is None or (value or 0) <= high)


def _groups(query: str) -> list[tuple[list[str], list[str]]]:
    """*query* as alternatives of (words that must appear, words that must not)."""
    groups: list[tuple[list[str], list[str]]] = [([], [])]
    negated = False
    for word in query.replace('"', " ").split():
        if word == "OR":
            groups.append(([], []))
        elif word not in ("AND", "NOT") and word.strip("*"):
            groups[-1][negated].append(word.strip("*").lower())
        negated = word == "NOT"
    return [group for group in groups if group[0]]


def _tail_hits(conn: sqlite3.Connection, args: Mapping[str, Any], scope: Optional[SenderScope]) -> list[dict[str, Any]]:
    """The tail rows, newest first, that hold every word of the query somewhere in their text, under the filters of
    ``search``. Tails are few and short-lived, so their rows are read, not indexed."""
    sources, hidden, roles = args.get("source_filter"), args.get("exclude_sources") or (), args.get("role_filter")
    sessions, after, before = args.get("session_ids"), args.get("after_ts"), args.get("before_ts")
    groups, found = _groups(args["query"]), []
    for tail_id, session, host, epoch, text, source, user, chat, kind, started in conn.execute(_TAIL_ROWS):
        if (source in hidden or (sources is not None and source not in sources)
                or (sessions is not None and session not in sessions) or not _within(started, after, None)
                or (before is not None and (started or 0) >= before)
                or (scope is not None and not scope.admits(source, user, chat, kind))):
            continue
        row = json.loads(text)
        if (roles and row.get("role") not in roles) or row.get("display_kind") == "hidden" or not _within(
                row.get("timestamp"), args.get("message_from"), args.get("message_to")):
            continue
        body = "\n".join(str(row.get(name) or "") for name in ("content", "tool_name", "tool_calls"))
        lowered = body.lower()
        match = next((words for words, without in groups if all(word in lowered for word in words)
                      and not any(word in lowered for word in without)), None)
        if match:
            start = max(0, lowered.find(match[0]) - 40)
            found.append({"tail_id": tail_id, "session_id": session, "host": host, "epoch": epoch, "role": row.get("role"),
                          "timestamp": row.get("timestamp"), "snippet": body[start:start + 120]})
    return sorted(found, key=lambda hit: hit["timestamp"] or 0, reverse=True)


class _Reads:
    """The read calls over the central store file at ``path``."""

    path: Path

    def search(self, args: Mapping[str, Any]) -> dict[str, Any]:
        """``hits``: what ``search_messages`` answers for ``query`` under the given filters, each a ``SearchHit`` as an
        object. ``message_from`` and ``message_to`` (epoch seconds, inclusive) also bound the message's own time.
        ``tails``: the matching rows of the tails, which are in no conversation."""
        unknown = set(args) - {"query", "limit", "sort", "sender_scope", "message_from", "message_to", *_FILTERS}
        if unknown:
            raise ValueError(f"{min(unknown)}: unknown argument")
        query, limit, sort = args["query"], args.get("limit", 20), SearchSort(args.get("sort") or "relevance")
        if type(limit) is not int or not 0 < limit <= MAX_HITS:
            raise ValueError(f"limit: must be a whole number from 1 to {MAX_HITS}")
        scope = SenderScope(**args["sender_scope"]) if args.get("sender_scope") is not None else None
        since, until = args.get("message_from"), args.get("message_to")
        size = limit if since is None and until is None else _PAGE
        filters = {name: args.get(name) for name in _FILTERS}
        hits: list[SearchHit] = []
        with open_persistence_reader(self.path, patience_s=_PATIENCE_S, record_init_error=False) as reader:
            def pages() -> Iterator[tuple[SearchHit, ...]]:
                offset = 0
                while page := reader.search.search_messages(query, limit=size, offset=offset, sort=sort,
                                                            sender_scope=scope, **filters):
                    yield page
                    offset += size

            for page in pages():
                hits += [hit for hit in page if _within(hit.timestamp, since, until)]
                if len(hits) >= limit or len(page) < size:
                    break
        with closing(_read_only(self.path)) as conn:
            tails = _tail_hits(conn, args, scope)
        return {"hits": [asdict(hit) for hit in hits[:limit]], "tails": tails[:limit]}

    def heads(self) -> dict[str, Any]:
        """``heads``: session id -> [epoch, chain head]. ``at_ms``: every one of them was held by then."""
        with closing(_read_only(self.path)) as conn:
            heads = {session: [epoch, head] for session, epoch, head in conn.execute(_HEADS)}
        return {"heads": heads, "at_ms": _now_ms()}

    def behind(self, heads: Mapping[str, Any]) -> list[dict[str, str]]:
        """The sessions of *heads* whose head this store has not reached, each with why. A store that has gone past a
        head still holds it in the chain, or is at a later epoch."""
        found = []
        with closing(_read_only(self.path)) as conn:
            conn.execute("BEGIN")
            for session, (epoch, head) in sorted(heads.items()):
                held = conn.execute(_HOLDS, (head, session)).fetchone()
                if held is None:
                    found.append({"session_id": session, "why": "not in the copy"})
                elif held[0] < epoch:
                    found.append({"session_id": session, "why": f"at epoch {held[0]}, the receiver is at {epoch}"})
                elif held[0] == epoch and not held[1]:
                    found.append({"session_id": session, "why": f"its chain does not hold the head {head[:12]}"})
        return found


class SearchableStore(_Reads, CentralStore):
    """The central store with its full-text index, opened by its one writer: the receiver."""

    def __init__(self, path: Path, keys: Mapping[str, bytes], **options: Any) -> None:
        super().__init__(path, keys, **options)
        self.path = path
        try:
            index.ensure(self._conn)
        except BaseException:
            self.close()
            raise

    def age(self) -> dict[str, Any]:
        return {"copy": False, "as_of_ms": None, "age_ms": 0}


class FallbackCopy(_Reads, CentralStore):
    """A page-level copy of the central store, read-only. *as_of* is the file the process that keeps the copy writes:
    ``{"as_of_ms": N}``, the time up to which the copy holds everything the central store held."""

    def __init__(self, path: Path, keys: Mapping[str, bytes], as_of: Path, *,
                 now_ms: Callable[[], int] = _now_ms) -> None:
        # CentralStore's own __init__ takes the writer's lock and creates tables; a copy gets neither.
        self.path, self._as_of, self._local = path, as_of, threading.local()
        self._keys, self._now_ms = dict(keys), now_ms

    @property
    def _conn(self) -> sqlite3.Connection:
        """This call's connection, inside one read transaction: a pull reads one state of the copy."""
        if getattr(self._local, "conn", None) is None:
            self._local.conn = _read_only(self.path)
            self._local.conn.execute("BEGIN")
        return self._local.conn

    def close(self) -> None:
        """Let go of this call's connection; the next call opens its own."""
        conn, self._local.conn = getattr(self._local, "conn", None), None
        if conn is not None:
            conn.close()

    def age(self) -> dict[str, Any]:
        """``age_ms`` is None when nothing vouches for the copy."""
        try:
            as_of = int(json.loads(self._as_of.read_text(encoding="utf-8"))["as_of_ms"])
        except (OSError, ValueError, KeyError, TypeError):
            return {"copy": True, "as_of_ms": None, "age_ms": None}
        return {"copy": True, "as_of_ms": as_of, "age_ms": max(0, self._now_ms() - as_of)}

    def push(self, batch: Any) -> dict[str, Any]:
        raise ValueError(_READ_ONLY)

    def keep_tail(self, tail_id: int) -> bool:
        raise ValueError(_READ_ONLY)

    def purge_tails(self, older_than_ms: int) -> int:
        raise ValueError(_READ_ONLY)


_CALLS: dict[str, Callable[[Any, Mapping[str, Any]], Any]] = {
    "search": lambda store, args: store.search(args),
    "age": lambda store, args: store.age(),
    "heads": lambda store, args: store.heads(),
    "behind": lambda store, args: store.behind(args["heads"]),
}


def listen(store: SearchableStore | FallbackCopy, host: str, port: int) -> HTTPServer:
    """``service.listen`` for *store* with the read calls added; the caller runs ``serve_forever()``. The calls join the
    receiver's table for the whole process, so each of them passes the receiver's own check of a call."""
    service.CALLS.update(_CALLS)
    receiver = service.listen(store, host, 0)
    receiver.server_close()     # only its handler is used: how a call is checked stays the receiver's
    base: Any = receiver.RequestHandlerClass
    is_copy, writer = isinstance(store, FallbackCopy), threading.Lock()

    class Handler(base):
        def do_POST(self) -> None:
            if not is_copy and self.path.lstrip("/") not in _CALLS:
                with writer:
                    return super().do_POST()
            length = self.headers.get("Content-Length", "")
            if length.isascii() and length.isdigit() and int(length) > MAX_READ_BODY_BYTES:
                return self._refuse_unread(413, f"Content-Length: at most {MAX_READ_BODY_BYTES} bytes are read")
            return super().do_POST()

        def _answer(self, status: int, value: Any) -> None:
            if is_copy:
                store.close()
            super()._answer(status, value)

    handler: Any = Handler
    return ThreadingHTTPServer((host, port), handler)
