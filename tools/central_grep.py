"""``lcm_grep`` over the sessions of other computers: its answer merged with the central copy's (``fabric.search``).

The LCM plugin reaches this through its host handle (``EngineHost.with_other_computers``), not by import.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any, Optional

from tools.central_search import CentralSearch, data_use, exact_query, shown_snippet
from tools.connectors.data_use import record_data_use
from tools.session_search_tool import _recall_config, central_for

#: Central hits asked for at least. The central copy also finds its copies of the sessions held here, which are dropped
#: only after it has cut its answer.
_SCAN = 300
_OPERATORS = ("AND", "OR", "NOT", "NEAR")
#: The characters that send a query down the store's Chinese, Japanese and Korean routes.
_CJK = re.compile("[\u3000-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\U00020000-\U0002a6df]")


def _any_term(query: str) -> str:
    """The query of ``match: any`` for a store that has no such mode: its words, any of them."""
    words = dict.fromkeys(re.findall(r"\w+", query))
    return " OR ".join(word for word in words if word not in _OPERATORS) or query


def _all_terms(query: str, central: CentralSearch) -> str:
    """The query of ``match: all`` for the central store, which must not widen it. Closes *central* when the store
    cannot promise that. ``lcm_grep`` has no operators: it reads ``OR`` as a word."""
    if len(re.findall(r"\w+", query)) < 2:
        return query
    if _CJK.search(query):
        central.close("it cannot search for all of several words when one is Chinese, Japanese or Korean")
    exact = exact_query(unit.lower() if unit in _OPERATORS else unit for unit in re.findall(r'"[^"]*"|[^\s"]+', query))
    if exact is None:
        central.close("the query is too long for a search for all of its words")
    return exact or query


def _merged(payload: dict[str, Any], central: CentralSearch) -> dict[str, Any]:
    if payload.get("conversation_id"):
        central.close("it holds no conversation ids")
    query, local, limit = payload["query"], payload["results"], payload["limit"]
    query = _any_term(query) if payload.get("match") == "any" else _all_terms(query, central)
    asked = {**payload, "query": query, "limit": max(limit, _SCAN)}
    found = central.ask(lambda reads: [reads.lcm_grep_all(asked, local)])
    if found is not None:
        own, rows = {id(row) for row in local}, []
        for row in found[0].hits:
            if len(rows) == limit:
                break
            if id(row) not in own:
                stored = central.stored_rows(row["session_id"], row["timestamp"])
                if not stored:
                    continue
                record_data_use(data_use(stored))
                row = {**row, "snippet": shown_snippet(row["snippet"])}
            rows.append(row)
        total = payload["total_results"] - len(local) + len(found[0].hits)
        payload = {**payload, "results": rows, "total_results": total}
    return {**payload, "central_copy": central.line} if central.line else payload


def with_other_computers(answer: dict[str, Any], own_last: Callable[[str], Optional[float]]) -> Optional[dict[str, Any]]:
    """*answer* (what ``lcm_grep`` found in this computer's own store) with the central copy's hits, or None when it
    stands as it is: ``placement.sessions`` is not ``fabric``, or the one session asked for is in the own store.
    *own_last*: when a session was last active in the store *answer* is from, None for one it does not have."""
    central = central_for(_recall_config(), own_last, sender_scoped=False)
    if central is None or (answer.get("session_id") and central.in_own_store(answer["session_id"])):
        return None
    return _merged(answer, central)
