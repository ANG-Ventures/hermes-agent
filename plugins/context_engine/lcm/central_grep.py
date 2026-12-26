"""``lcm_grep`` over the sessions of other computers, through the host handle the agent gave the engine.

Only for ``session_scope`` ``all`` and ``session``. The host decides whether anything is asked: with the profile's
``placement.sessions`` not on ``fabric``, the answer passes through as the tool made it.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from functools import wraps
from typing import Any, Optional


def _last_active(store: Any, session_id: str) -> Optional[float]:
    """When the newest message of *session_id* in this computer's ``lcm.db`` is from; None when it has none."""
    newest = store.get_session_tail(session_id, 1)
    return (newest[0]["timestamp"] or 0.0) if newest else None


def with_central_copy(grep: Callable[..., str]) -> Callable[..., str]:
    @wraps(grep)
    def asked(args: dict[str, Any], **kwargs: Any) -> str:
        answer = grep(args, **kwargs)
        engine: Any = kwargs.get("engine")
        host = getattr(engine, "_engine_host", None)
        if host is None or str(args.get("session_scope", "current")).lower() not in ("all", "session"):
            return answer

        def own_rows(limit: int) -> list[dict[str, Any]]:
            return json.loads(grep({**args, "limit": limit, "hit_window_chars": 0}, **kwargs)).get("results", [])
        payload = json.loads(answer)
        merged = None if "error" in payload else host.with_other_computers(
            payload, lambda session: _last_active(engine._store, session), own_rows)
        return answer if merged is None else json.dumps(merged)
    return asked
