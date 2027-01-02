"""Process-wide registry of active LCM runtime clones by session/lane.

Isolated from ``engine.py`` (WS5 seam): an LCM clone registers when it binds a
session, so post-turn ingest can follow the active clone instead of the
process-wide plugin singleton. What an engine is bound to is read from the
engine itself. Several engines can serve one session (gateway hygiene builds a
second agent for a chat): the one bound last answers, and when it closes the one
before it answers again (t_843e8f7c).
"""

from __future__ import annotations

import threading
import weakref
from typing import Any

_ACTIVE_ENGINES_LOCK = threading.Lock()
_ACTIVE_ENGINES: weakref.WeakSet[Any] = weakref.WeakSet()


def register_active_engine(engine: Any) -> None:
    with _ACTIVE_ENGINES_LOCK:
        _ACTIVE_ENGINES.add(engine)


def unregister_active_engine(engine: Any) -> None:
    with _ACTIVE_ENGINES_LOCK:
        _ACTIVE_ENGINES.discard(engine)


def serves_home(engine: Any, hermes_home: str) -> bool:
    """Whether *engine* stores for this profile, ``""`` for any. One process serves several profiles, and two of them can
    have a session of the same id."""
    from hermes_constants import hermes_home_key

    return not hermes_home or hermes_home_key(engine._hermes_home) == hermes_home_key(hermes_home)


def resolve_active_lcm_engine(session_id: str = "", conversation_id: str = "", hermes_home: str = "") -> Any:
    """Return the LCM runtime clone most recently bound to a session, or to a lane when no session is given.

    Newer Hermes Agent hosts pass the active per-agent context engine directly
    to ``post_llm_call`` hooks. Older hosts may only pass session/lane ids.
    """
    attribute, wanted = ("_session_id", session_id) if session_id else ("_conversation_id", conversation_id)
    if not wanted:
        return None
    with _ACTIVE_ENGINES_LOCK:
        engines = list(_ACTIVE_ENGINES)
    bound = [e for e in engines if getattr(e, attribute) == str(wanted) and serves_home(e, hermes_home)]
    return max(bound, key=lambda e: e._bound_at, default=None)
