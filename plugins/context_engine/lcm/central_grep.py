"""``lcm_grep`` over the sessions of other computers: its answer merged with the central copy's (``fabric.search``).

Only for ``session_scope`` ``all``, and ``session`` for a session this computer's own store does not have, and only when
the profile's ``placement.sessions`` reads ``fabric``. Otherwise the answer passes through as the tool made it.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any

from persistence_assembly import open_persistence_reader
from tools.session_search_tool import central_for, shown_snippet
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


def with_central_copy(grep: Callable[..., str]) -> Callable[..., str]:
    @wraps(grep)
    def asked(args: dict[str, Any], **kwargs: Any) -> str:
        answer = grep(args, **kwargs)
        if str(args.get("session_scope", "current")).lower() not in ("all", "session"):
            return answer
        config = load_config_readonly()
        if central_for(config, None, sender_scoped=False) is None:
            return answer
        payload = json.loads(answer)
        if "error" in payload:
            return answer
        with open_persistence_reader(Path(kwargs["engine"]._hermes_home or get_hermes_home())) as store:
            central = central_for(config, store, sender_scoped=False)
            if central is None or (payload.get("session_id") and central.in_own_store(payload["session_id"])):
                return answer
            return json.dumps(_merged(payload, central))
    return asked
