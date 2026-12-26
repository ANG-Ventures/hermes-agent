"""``lcm_grep`` over the sessions of other computers: its answer merged with the central copy's (``fabric.search``).

The LCM plugin reaches this through its host handle (``EngineHost.with_other_computers``), not by import.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from persistence_assembly import open_persistence_reader
from tools.central_search import shown_snippet
from tools.session_search_tool import central_for
from hermes_cli.config import load_config_readonly
from hermes_constants import get_hermes_home


def _any_term(query: str) -> str:
    """The query of ``match: any`` for a store that has no such mode: its words, any of them."""
    words = dict.fromkeys(re.findall(r"\w+", query))
    return " OR ".join(word for word in words if word not in ("AND", "OR", "NOT", "NEAR")) or query


def _merged(payload: dict[str, Any], central: Any) -> dict[str, Any]:
    if payload.get("conversation_id"):
        central.close("it holds no conversation ids")
    query, local = payload["query"], payload["results"]
    if payload.get("match") == "any":
        query = _any_term(query)
    found = central.ask(lambda reads: reads.lcm_grep_all({**payload, "query": query}, local))
    if found is not None:
        own = {id(row) for row in local}
        rows = [row if id(row) in own else {**row, "snippet": shown_snippet(row["snippet"])} for row in found[0].hits]
        payload = {**payload, "results": rows, "total_results": max(payload["total_results"], len(rows))}
    return {**payload, "central_copy": central.line} if central.line else payload


def with_other_computers(answer: dict[str, Any]) -> Optional[dict[str, Any]]:
    """*answer* (what ``lcm_grep`` found in this computer's own store) with the central copy's hits, or None when it
    stands as it is: ``placement.sessions`` is not ``fabric``, or the one session asked for is in the own store."""
    config = load_config_readonly()
    if central_for(config, None, sender_scoped=False) is None:
        return None
    with open_persistence_reader(get_hermes_home()) as store:
        central = central_for(config, store, sender_scoped=False)
        if central is None or (answer.get("session_id") and central.in_own_store(answer["session_id"])):
            return None
        return _merged(answer, central)
