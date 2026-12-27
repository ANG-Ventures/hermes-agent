"""Which past sessions a delegation unit with ``delegation.unit_store: own`` may read: only its own lineage.

That is the calling child's session, the sessions it was compacted from and the sessions it created: the unit reading
itself, so no sender limit applies. Everything else ``session_search`` can reach is refused, whoever dispatched the
unit. ``unit_store: home`` binds nothing here.
"""
from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Callable, Optional

from hermes_constants import get_hermes_home, hermes_home_key

REFUSAL = ("this background task can read only its own session history (its own session_id, or one it was compacted from "
           "or created); searching or reading any other session is not available to it yet (t_ee1c3607)")

#: True in a unit whose setting is ``own``, wherever its store ended up. Child threads inherit it.
OWN_LINEAGE_ONLY: ContextVar[bool] = ContextVar("HERMES_UNIT_OWN_LINEAGE_ONLY", default=False)


def reading_own_lineage(run: Callable[[], Any]) -> Callable[[], Any]:
    """*run*, the whole of a unit, limited to its own lineage."""
    def bound() -> Any:
        token = OWN_LINEAGE_ONLY.set(True)
        try:
            return run()
        finally:
            OWN_LINEAGE_ONLY.reset(token)
    return bound


def is_own_history(store: Any, current: Optional[str], session_id: Any, anchor: Any, profile: Any) -> bool:
    """True when every session the call can answer from is the caller's own: the one named, its compaction chain, and
    the one that holds the *anchor* (a scroll follows the anchor into a related session). A call that names no session
    searches or lists them all, and one that names another profile asks for another store: neither is."""
    wanted = session_id.strip() if isinstance(session_id, str) else ""
    if not wanted or not current or not _is_this_profile(profile):
        return False
    chain = store.lineage.lineage(current)  # compaction only: a delegate's creator is not itself
    root = chain[0] if chain else current
    asked = {wanted, *store.lineage.lineage(wanted)}
    try:
        state = store.messages.message_storage_state(int(anchor)) if anchor is not None else None
    except (TypeError, ValueError):
        state = None  # no such message: the call answers with an error
    if state is not None:
        asked.add(state.session_id)
    return all(_descends(store, sid, root) for sid in asked)


def _is_this_profile(selector: Any) -> bool:
    """No profile named, or the one this unit runs in (a ``@session:<profile>/<id>`` link to its own history)."""
    from hermes_cli.profiles import get_profile_dir  # health: allow PLC0415 -- only a call that names a profile needs it

    if selector is None or not str(selector).strip():
        return True
    try:
        return hermes_home_key(get_profile_dir(selector)) == hermes_home_key(get_hermes_home())
    except ValueError:  # not a profile name
        return False


def _descends(store: Any, session_id: Optional[str], root: str) -> bool:
    seen: set[str] = set()
    while session_id and session_id not in seen:
        row = store.sessions.get(session_id)
        if row is None:
            return False
        if session_id == root:
            return True
        seen.add(session_id)
        session_id = row.parent_session_id
    return False
