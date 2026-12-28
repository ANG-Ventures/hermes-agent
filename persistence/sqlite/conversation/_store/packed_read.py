"""Many rows in few driver steps, for the reads that walk a whole session (t_a01318bd).

``sqlite3`` gives up the GIL and takes it back for every row it steps, under ``fetchall`` and ``fetchmany`` alike.
In a gateway with busy threads each of those hand-overs waits its turn, so 135,000 rows took minutes to read.
Here SQLite packs each batch into one JSON text, which is one step.
"""

from __future__ import annotations

import json
import sqlite3
from operator import itemgetter
from typing import Any

from persistence.sqlite.conversation._store.messages_sql import (
    _DISPLAY_FOLD_COLUMNS, _DISPLAY_FOLD_NAMES, _DISPLAY_FOLD_ROWS,
)

PACKED_ROWS = 500

# JSON holds neither bytes nor every digit SQLite's own JSON functions drop from a REAL.
_PACK = {"timestamp": "printf('%!.17g', timestamp)",
         "display_identity": "iif(display_identity IS NULL, NULL, hex(display_identity))"}
_UNPACK = {"timestamp": float, "display_identity": bytes.fromhex}


def packed_batch(conn, columns: tuple[str, ...], sql: str, params: tuple) -> list[Any]:
    """The rows of *sql*, one batch in ``id`` order that selects *columns* (``id`` first), readable by name.

    A batch JSON cannot carry (a BLOB body, a text over SQLite's limit) is read row by row instead."""
    packed = ", ".join(_PACK.get(column, column) for column in columns)
    try:
        text = conn.execute(f"SELECT json_group_array(json_array({packed})) FROM ({sql})", params).fetchone()[0]
        batch: list[list[Any]] = json.loads(text)
        batch.sort(key=itemgetter(0))
        rows = [dict(zip(columns, values)) for values in batch]
    except (sqlite3.Error, ValueError):
        return conn.execute(sql, params).fetchall()
    for column in _UNPACK.keys() & set(columns):
        unpack = _UNPACK[column]
        for row in rows:
            if row[column] is not None:
                row[column] = unpack(row[column])
    return rows


def _list_display_rows(conn, session_id: str, after: int = 0) -> list[Any]:
    """The rows above id *after* a re-fold reads (visible rows and removed steers), by id, without bodies."""
    listing: list[Any] = []
    sql = (f"SELECT {_DISPLAY_FOLD_COLUMNS} FROM messages INDEXED BY idx_messages_session_id "
           f"WHERE session_id = ? AND id > ? AND {_DISPLAY_FOLD_ROWS} ORDER BY id LIMIT {PACKED_ROWS}")
    while batch := packed_batch(conn, _DISPLAY_FOLD_NAMES, sql, (session_id, after)):
        listing.extend(batch)
        after = batch[-1]["id"]
    return listing
