"""Fork: ``store.fork``, the session verbs fork callers use that upstream's contracts do not have.

Each verb runs a function of a private store module on the handle's holder and returns what the old
``SessionDB`` method of that name returned. It is a SQLite-only door: ``PersistenceStore`` does not declare it.
"""

from __future__ import annotations

import importlib
from typing import Any, Callable

from ._backend import SQLiteStore, register_repository, translated

__all__ = ["FORK_VERBS", "SQLiteForkRepository"]

_STORE = "persistence.sqlite.conversation._store."

# Verb -> the module that defines ``<verb>(holder, ...)``.
FORK_VERBS: dict[str, str] = {
    **dict.fromkeys(("restore_ids", "bump_redo_count", "update_message_finish_reason"), _STORE + "fork_undo"),
    **dict.fromkeys((
        "record_compression_skew_history", "get_compression_skew_history", "clear_compression_skew_history",
        "record_model_skew_history", "get_model_skew_history", "clear_model_skew_history",
    ), _STORE + "skew"),
    **dict.fromkeys((
        "upsert_desktop_resume_marker", "get_desktop_resume_marker", "clear_desktop_resume_marker",
        "claim_desktop_auto_resume", "clear_desktop_auto_resume_breaker", "sweep_desktop_auto_resume_state",
    ), _STORE + "resume_markers"),
    **dict.fromkeys((
        "most_recent_interrupt_close_session", "get_last_turn_usage", "person_message_rows",
        "search_sessions_by_title",
    ), _STORE + "fork_reads"),
    **dict.fromkeys((
        "active_user_row_by_message_uid", "user_message_contains", "get_messages_by_ids",
        "active_user_row_ids_flagged", "has_steered_platform_message_id", "rewind_to_message",
    ), _STORE + "messages"),
    "set_auto_title_if_empty": _STORE + "titles",
    **dict.fromkeys(("get_session_turn_lease_holder", "get_compression_chain"), _STORE + "compression"),
    "audit_effective_last_active": "persistence.sqlite._last_active",
}
# Verbs the holder itself carries.
_HOLDER_VERBS = frozenset({"get_meta_committed", "compare_and_set_meta"})


class SQLiteForkRepository:
    """The verbs of :data:`FORK_VERBS`, and the holder's committed ``state_meta`` read and compare-and-set."""

    def __init__(self, store: SQLiteStore) -> None:
        self._store = store

    def __getattr__(self, name: str) -> Callable[..., Any]:
        if name not in FORK_VERBS and name not in _HOLDER_VERBS:
            raise AttributeError(name)

        def verb(*args: Any, **kwargs: Any) -> Any:
            with translated():
                holder = self._store.holder()
                if name in _HOLDER_VERBS:
                    return getattr(holder, name)(*args, **kwargs)
                return getattr(importlib.import_module(FORK_VERBS[name]), name)(holder, *args, **kwargs)

        verb.__name__ = name
        return verb

    def __dir__(self) -> list[str]:
        return sorted({*super().__dir__(), *FORK_VERBS, *_HOLDER_VERBS})


register_repository("fork", SQLiteForkRepository)
