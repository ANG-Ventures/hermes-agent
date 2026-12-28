"""Stored rows as a replay identity reads them, a page per SQLite result.

``sqlite3`` gives the GIL up for every result row and queues to get it back, up to ``sys.getswitchinterval()`` (5 ms) each
while another thread computes. 10,000 result rows took 0.07 s alone, and 14 to 42 s beside one busy thread.
"""

from __future__ import annotations

import json
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from .sqlite_util import StoreClosed

if TYPE_CHECKING:
    from .storage_security import RowCipher
    from .store import MessageStore

# Parsing a page holds the GIL, a few ms for this many rows.
ROWS_PER_PAGE = 1000


def stored_tool_calls(cipher: RowCipher, value: str | None) -> Any:
    """A ``tool_calls`` column, decrypted and parsed; text that is not JSON stays text."""
    value = cipher.decrypt_text(value, field="tool_calls")
    if isinstance(value, str) and value:
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            pass
    return value


def match_rows_after(store: MessageStore, session_id: str, after: int, limit: int = ROWS_PER_PAGE) -> list[dict[str, Any]]:
    """The rows of ``MessageStore.get_session_messages_after``, with only the columns a replay identity is made of."""
    conn, cipher = store.connection, store._cipher
    if conn is None:
        raise StoreClosed(f"LCM message store {store.db_path} is closed")
    # CAST: JSON holds no BLOB. The columns are TEXT, so it changes nothing else.
    page, = conn.execute(
        """SELECT json_group_array(json_array(store_id, role, CAST(content AS TEXT), CAST(tool_call_id AS TEXT),
                                              CAST(tool_calls AS TEXT)))
           FROM (SELECT store_id, role, content, tool_call_id, tool_calls FROM messages
                 WHERE session_id = ? AND store_id > ? AND superseded_by IS NULL ORDER BY store_id LIMIT ?)""",
        (session_id, after, limit)).fetchone()
    return [
        {
            "store_id": store_id, "session_id": session_id, "role": role,
            "content": cipher.decrypt_text(content, field="content"),  # sidecar-exempt: LCM store row, no sidecar column
            "tool_call_id": tool_call_id, "tool_calls": stored_tool_calls(cipher, tool_calls),
        }
        for store_id, role, content, tool_call_id, tool_calls in sorted(json.loads(page), key=itemgetter(0))
    ]
