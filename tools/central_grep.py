"""``lcm_grep`` over the sessions of other computers: its answer merged with the central copy's (``fabric.search``).

The LCM plugin reaches this through its host handle (``EngineHost.with_other_computers``), not by import.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Optional

from tools.central_search import CentralSearch, data_use, exact_query
from tools.connectors.data_use import record_data_use
from tools.session_search_tool import _recall_config, central_for, central_snippet

OwnRows = Callable[[int], list[dict[str, Any]]]
#: Central hits asked for at least. The central copy also finds its copies of the sessions held here, which are dropped
#: only after it has cut its answer.
_SCAN = 300
_OPERATORS = ("AND", "OR", "NOT", "NEAR")
#: The characters that send a query down the store's Chinese, Japanese and Korean routes.
_CJK = re.compile("[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\U00020000-\U0002a6df]")


def _literal(unit: str) -> str:
    """*unit* as a word to look for: the store reads a bare operator as one, on its tool route in any case."""
    return f'"{unit}"' if unit.upper() in _OPERATORS else unit


def _any_term(query: str) -> str:
    """The query of ``match: any`` for a store that has no such mode: its words, any of them. ``lcm_grep`` itself looks
    for no ``and`` or ``or`` then."""
    words = dict.fromkeys(re.findall(r"\w+", query))
    return " OR ".join(_literal(word) for word in words if word.upper() not in ("AND", "OR")) or query


def _all_terms(query: str, central: CentralSearch) -> str:
    """The query of ``match: all`` for the central store, which must not widen it. Closes *central* when the store
    cannot promise that. ``lcm_grep`` has no operators: it reads ``OR`` as a word."""
    if len(re.findall(r"\w+", query)) < 2:
        return query
    if _CJK.search(query):
        central.close("it cannot search for all of several words when one is Chinese, Japanese or Korean")
    exact = exact_query(map(_literal, re.findall(r'"[^"]*"|[^\s"]+', query)))
    if exact is None:
        central.close("the query is too long for a search for all of its words")
    return exact or query


def _merged(payload: dict[str, Any], central: CentralSearch, own_rows: OwnRows) -> dict[str, Any]:
    if payload.get("conversation_id"):
        central.close("it holds no conversation ids")
    query, local, limit, total = payload["query"], payload["results"], payload["limit"], payload["total_results"]
    if total > len(local):      # rows past the limit move up when those of a session that went on elsewhere go
        shown = {row["store_id"] for row in local}
        local = [*local, *(row for row in own_rows(total) if row["store_id"] not in shown)]
    query = _any_term(query) if payload.get("match") == "any" else _all_terms(query, central)
    asked = {**payload, "query": query, "limit": max(limit, _SCAN)}
    found = central.ask(lambda reads: [reads.lcm_grep_all(asked, local)])
    if found is not None:
        own, rows = {id(row) for row in local}, []
        for row in found[0].hits:
            if len(rows) == limit:
                break
            if id(row) not in own:
                stored = central.stored_rows(row["session_id"], row["timestamp"], row["snippet"])
                if not stored:
                    continue
                record_data_use(data_use(stored))
                row = {**row, "snippet": central_snippet(row["snippet"], stored[0])}
            rows.append(row)
        payload = {**payload, "results": rows, "total_results": total - len(local) + len(found[0].hits)}
    return {**payload, "central_copy": central.line} if central.line else payload


def with_other_computers(answer: dict[str, Any], own_last: Callable[[str], Optional[float]],
                         own_rows: OwnRows) -> Optional[dict[str, Any]]:
    """*answer* (what ``lcm_grep`` found in this computer's own store) with the central copy's hits, or None when it
    stands as it is: ``placement.sessions`` is not ``fabric``, or the one session asked for is in the own store.
    *own_last*: when a session was last active in the store *answer* is from, None for one it does not have.
    *own_rows*: the first so many rows of the same search there."""
    central = central_for(_recall_config(), own_last, sender_scoped=False)
    if central is None or (answer.get("session_id") and central.in_own_store(answer["session_id"])):
        return None
    return _merged(answer, central, own_rows)
