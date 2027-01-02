"""The mark of an accepted input (``display_metadata.gateway_input_owner``): who has its row, and the append that
writes the row only when nobody has."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from typing import Any, Optional

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._schema_ddl import _non_continuation_child_sql
from persistence.sqlite.conversation._store.detached_results import _first_lineage_match, _precheck_lineage

_LIVE = "(m.active = 1 OR m.compacted = 1)"
#: The session this one is the compression continuation of: the rule of ``_is_compression_child_row``, on one connection.
_CONTINUED_SQL = ("SELECT p.id FROM sessions c JOIN sessions p ON p.id = c.parent_session_id "
                  f"WHERE c.id = ? AND p.end_reason = 'compression'\n{_non_continuation_child_sql('c.', 'p.id')}")


def _marked_sql(state: str) -> str:
    """A condition on ``m``: an unobserved ``user`` row in *state* that carries the mark ``?``. It allocates no message
    bodies or archives."""
    return (f"m.role = 'user' AND m.observed = 0 AND {state} AND CASE WHEN json_valid(m.display_metadata) "
            "THEN json_extract(m.display_metadata, '$.gateway_input_owner') END = ?")


def has_gateway_input_owner(holder: StoreHolder, session_id: str, owner: str, taken_back: bool = False) -> bool:
    """Whether the session has a row of the mark; *taken_back*: also an inactive one."""
    return holder._read_one(
        f"SELECT 1 FROM messages m WHERE m.session_id = ? AND {_marked_sql('1' if taken_back else _LIVE)} LIMIT 1",
        (session_id, owner)) is not None


def gateway_input_owner_row(holder: StoreHolder, session_id: str, owner: str) -> Optional[int]:
    """Row id of the newest active row of the mark, or ``None``."""
    row = holder._read_one(
        f"SELECT m.id FROM messages m WHERE m.session_id = ? AND {_marked_sql('m.active = 1')} ORDER BY m.id DESC LIMIT 1",
        (session_id, owner))
    return None if row is None else int(row[0])


def _continued(conn: Any, session_id: str) -> Iterator[str]:
    """The session, then each one it continues after a compression, nearest first (once each)."""
    seen: set[str] = set()
    current: Optional[str] = session_id
    while current and current not in seen:
        seen.add(current)
        yield current
        row = conn.execute(_CONTINUED_SQL, (current,)).fetchone()
        current = row[0] if row else None


def input_owner_check(holder: StoreHolder, session_id: str, owner: str, taken_back: bool) -> Callable[[Any], bool]:
    """``append_message``'s *unless*: whether the session, or one it continues, has a row of the mark.

    The rows there are now are read here, before the writer is taken (a miss reads them all); the insert's transaction
    reads those committed since. When this read fails, the transaction reads them all."""
    match = _marked_sql("1" if taken_back else _LIVE)
    try:
        found, horizon, read = _precheck_lineage(holder, session_id, match, (owner,), _continued)
    except sqlite3.Error:
        found, horizon, read = None, 0, frozenset()
    return lambda conn: found is not None or _first_lineage_match(
        conn, session_id, match, (owner,), newer_than=horizon, read=read, lineage=_continued) is not None
