"""``lcm_grep`` over the sessions of other computers, through the host handle the agent gave the engine.

Only for ``session_scope`` ``all`` and ``session``. The host decides whether anything is asked: with the profile's
``placement.sessions`` not on ``fabric``, the answer passes through as the tool made it.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from functools import wraps
from typing import Any


def with_central_copy(grep: Callable[..., str]) -> Callable[..., str]:
    @wraps(grep)
    def asked(args: dict[str, Any], **kwargs: Any) -> str:
        answer = grep(args, **kwargs)
        host = getattr(kwargs.get("engine"), "_engine_host", None)
        if host is None or str(args.get("session_scope", "current")).lower() not in ("all", "session"):
            return answer
        payload = json.loads(answer)
        merged = None if "error" in payload else host.with_other_computers(payload)
        return answer if merged is None else json.dumps(merged)
    return asked
