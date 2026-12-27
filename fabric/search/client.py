"""A computer's side of the central copy's reads: ask the receiver, else the first fallback copy that answers, and lay
the answer beside a search of the computer's own store.

A computer's own store has the latest rows of the sessions it holds; the central copy is up to one push interval
behind them. So for a session held here only the local rows count, and for any other session the central ones do. The
local rows of a session that is not held here are kept when the central copy found nothing of it: a session that was
never pushed is in no other place.

Snippets and context arrive as they are stored. A caller that shows them masks secrets first, as it does for rows of
its own store.
"""
from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from http.client import HTTPException
from itertools import islice, zip_longest
from typing import Any, Optional, TypeVar
from urllib.error import HTTPError

from fabric.contracts import wire
from fabric.receiver import service
from persistence.conversation.search import SearchContext, SearchHit

from .door import MAX_HITS

#: How long a door may take to say it is there. A box that is off answers nothing at all.
PROBE_S = 3.0
_LCM_SORT = {"recency": "newest", "relevance": "relevance", "hybrid": "relevance"}
#: Stands for a session the door's page did not reach; no session has an empty id.
_UNSEEN = ""
#: A hit without its ``context``. Reading that takes nearly all of a search's time: too long for ``MAX_HITS`` of them.
_BARE = [field.name for field in fields(SearchHit) if field.name not in ("message_id", "context")]
Hit = TypeVar("Hit")


class Unreachable(OSError):
    """Neither the receiver nor any fallback copy answered."""


@dataclass(frozen=True)
class Answer:
    """What a door said. ``copy``: it was a fallback copy, ``age_ms`` old (None: nothing vouches for its age)."""

    value: Any
    door: str
    copy: bool
    age_ms: Optional[int]


@dataclass(frozen=True)
class Found:
    """A merged search. ``central`` is the door's answer, None when no door answered and ``hits`` are local only.
    ``tails`` are rows filed beside a conversation, never part of it. ``cut``: the door had more hits than it may give
    in one answer, and too many of them were of sessions held here; hits of other sessions may be missing."""

    hits: tuple[Any, ...]
    tails: tuple[Mapping[str, Any], ...]
    central: Optional[Answer]
    cut: bool = False


def merge(local: Sequence[Hit], central: Sequence[Hit], held: Callable[[str], bool], session: Callable[[Hit], str],
          at: Callable[[Hit], float], sort: str, limit: int) -> tuple[Hit, ...]:
    """One list of *local* and *central* hits under the module's rule. By time for ``newest`` and ``oldest``; the two
    relevance scores do not compare, so by relevance the lists take turns, local first."""
    theirs = [hit for hit in central if not held(session(hit))]
    answered = {session(hit) for hit in theirs}
    ours = [hit for hit in local if held(session(hit)) or session(hit) not in answered]
    merged: Iterable[Any]
    if sort == "relevance":
        merged = (hit for pair in zip_longest(ours, theirs) for hit in pair if hit is not None)
    else:
        merged = sorted([*ours, *theirs], key=at, reverse=sort == "newest")
    return tuple(islice(merged, limit))


def _hit(value: Mapping[str, Any]) -> SearchHit:
    fields: dict[str, Any] = {**value, "context": tuple(SearchContext(**row) for row in value["context"])}
    return SearchHit(**fields)


def _lcm_row(hit: Mapping[str, Any]) -> dict[str, Any]:
    return {"type": "message", "depth": "raw", "store_id": None, "session_id": hit["session_id"],
            "source": hit["source"] or "", "conversation_id": "", "role": hit["role"], "timestamp": hit["timestamp"],
            "snippet": hit["snippet"], "from_current_session": False}


class CentralReads:
    """The receiver at *receiver* and its fallback copies in the order they are asked. *held* says whether this
    computer holds a session's lease, *left* how many seconds the caller still has for every call it makes."""

    def __init__(self, receiver: str, copies: Sequence[str], key_id: str, key: bytes, held: Callable[[str], bool],
                 *, call: Callable[..., Any] = service.call, left: Callable[[], float] = lambda: 60.0) -> None:
        self._doors, self._key, self._held, self._call = (receiver, *copies), (key_id, key), held, call
        self._left = left

    def read(self, name: str, args: Mapping[str, Any]) -> Answer:
        """The first door's answer to call *name*. A door that refuses the call (a 4xx) has answered, and that raises;
        ``Unreachable`` when none answered."""
        failed = []
        for door in self._doors:
            try:
                age = self._call(door, "age", {}, *self._key, timeout_s=PROBE_S)    # first: it may only read too old
                return Answer(self._call(door, name, args, *self._key), door, age["copy"], age["age_ms"])
            except (OSError, HTTPException) as error:
                if isinstance(error, HTTPError) and error.code < 500:
                    raise
                failed.append(f"{door}: {error}")
        raise Unreachable("; ".join(failed))

    def pull(self, session_id: str) -> Answer:
        """The conversation as ``CentralStore.export_session`` gives it; ``value`` None when that door holds none."""
        return self.read("session", {"session_id": session_id})

    def _asked(self, args: Mapping[str, Any]) -> Optional[Answer]:
        try:
            return self.read("search", args)
        except Unreachable:
            return None

    def _asked_again(self, first: Answer, args: Mapping[str, Any], end: float) -> Optional[Answer]:
        """The longer page from the door that gave *first*: a hit's session is pulled from the door that gave the hit,
        so another door's page would be of no use. None when it did not come by *end*, or the door refused it."""
        left = end - time.monotonic()
        if left <= 0:
            return None
        try:
            return replace(first, value=self._call(first.door, "search", {**args, "limit": MAX_HITS, "fields": _BARE},
                                                   *self._key, timeout_s=left))
        except (OSError, HTTPException):
            return None

    def _merged(self, central: Optional[Answer], page: int, args: Mapping[str, Any], local: Sequence[Hit],
                shape: Callable[[Mapping[str, Any]], Hit], session: Callable[[Hit], str],
                at: Callable[[Hit], float]) -> Found:
        """*central*, an answer of at most *page* hits, beside *local*."""
        value = central.value if central else {"hits": [], "tails": []}
        theirs, limit = [shape(hit) for hit in value["hits"]], args["limit"]
        hits = merge(local, theirs, self._held, session, at, args["sort"], limit)
        cut = False
        if len(theirs) >= page:
            # The best the next hit could be: of a session not held here, and as good as the page's last one.
            unseen = shape({**value["hits"][-1], "session_id": _UNSEEN})
            shown = merge(local, [*theirs, unseen], lambda sid: sid != _UNSEEN and self._held(sid), session, at,
                          args["sort"], limit)
            cut = any(hit is unseen for hit in shown)
        return Found(hits, tuple(value["tails"][:limit]), central, cut)

    def _found(self, asks: Sequence[tuple[Mapping[str, Any], Sequence[Hit]]], *shape: Any) -> list[Found]:
        """One ``Found`` per (arguments, local hits). The door does not know what is held here, so it cuts its page
        before those hits are dropped; an answer cut short by that is asked for once more, ``MAX_HITS`` long and its
        hits without ``context``. When that fails the first answer stands. All these second asks together get half of
        the time left: the caller must still pull the sessions of the hits it has."""
        answers = [(self._asked(args), args["limit"]) for args, _ in asks]
        end = time.monotonic() + self._left() / 2
        for n, (args, local) in enumerate(asks):
            first, page = answers[n]
            if first and page < MAX_HITS and self._merged(first, page, args, local, *shape).cut:
                more = self._asked_again(first, args, end)
                answers[n] = (more, MAX_HITS) if more else answers[n]
        return [self._merged(*answer, args, local, *shape) for answer, (args, local) in zip(answers, asks)]

    def search(self, query: str, local: Sequence[SearchHit], *, limit: int = 20, sort: str = "relevance",
               **filters: Any) -> Found:
        """*query* over every conversation. *local* is what the computer's own store answered to the same query,
        ``limit``, ``sort`` and *filters* (the names of ``search_messages``; ``sender_scope`` as a mapping)."""
        return self.search_legs(query, [(local, {})], limit=limit, sort=sort, **filters)[0]

    def search_legs(self, query: str, legs: Sequence[tuple[Sequence[SearchHit], Mapping[str, Any]]], *,
                    limit: int = 20, sort: str = "relevance", **filters: Any) -> list[Found]:
        """``search`` once per leg, a leg being its own *local* and filters. Every leg is answered before the first is
        merged, so a *held* that goes by what the answers show gives all of them one verdict on a session."""
        return self._found([({"query": query, "limit": limit, "sort": sort, **filters, **own}, local)
                            for local, own in legs], _hit, lambda hit: str(hit.session_id), lambda hit: hit.timestamp or 0.0)

    def lcm_grep_all(self, args: Mapping[str, Any], local: Sequence[Mapping[str, Any]]) -> Found:
        """``lcm_grep`` over every conversation, or over the one *args* name by ``session_id``: they are the tool's
        own, its times in epoch seconds, and *local* the rows it found in the computer's own ``lcm.db``. A central row
        has their shape with ``store_id`` None: that number names a row of one computer's file, for ``lcm_expand`` there."""
        if args.get("conversation_id"):
            raise ValueError("conversation_id: the central copy holds no conversation ids")
        wanted = {"query": args["query"], "limit": args.get("limit", 10),
                  "sort": _LCM_SORT[args.get("sort") or "recency"],
                  "role_filter": [args["role"]] if args.get("role") else None,
                  "source_filter": [args["source"]] if args.get("source") else None,
                  "session_ids": [args["session_id"]] if args.get("session_id") else None,
                  "message_from": args.get("time_from"), "message_to": args.get("time_to")}
        return self._found([(wanted, local)], _lcm_row, lambda hit: hit["session_id"],
                           lambda hit: hit["timestamp"] or 0.0)[0]


def central_reads(profile_config: Any, *door: Any, **options: Any) -> Optional[CentralReads]:
    """``CentralReads(*door, **options)`` for a profile whose ``placement.sessions`` reads ``fabric``; None for any
    other value (today's path: a search reads the computer's own store and nothing is sent)."""
    if wire.read_switch("placement.sessions", profile_config) != "fabric":
        return None
    return CentralReads(*door, **options)
