"""The registry of background units as its database holds it: no validation, no quarantine, no lock."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from tools import async_delegation_store as store
from tools.delegation_store import units


def rows_db(home: Path | None = None) -> Path:
    return units.db_path(store.registry_path(home))


def sql(statement: str, *args: Any, home: Path | None = None) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(rows_db(home))) as conn, conn:
        return conn.execute(statement, args).fetchall()


def stored(home: Path | None = None) -> dict[str, Any]:
    """The registry; ``records`` in its order."""
    if not rows_db(home).exists():
        return {"records": {}}
    meta = sql("SELECT head FROM delegation_units_meta", home=home)
    records = sql("SELECT delegation_id, body FROM delegation_units ORDER BY seq", home=home)
    return {**(json.loads(meta[0][0]) if meta else {}), "records": {rid: json.loads(body) for rid, body in records}}


def put_record(delegation_id: str, record: Any, home: Path | None = None) -> None:
    """Another process's write of one record as it is, its ``integrity`` included: how a damaged one gets there."""
    body = json.dumps(record)
    with closing(sqlite3.connect(rows_db(home))) as conn, conn:
        conn.execute("UPDATE delegation_units_meta SET rev = rev + 1")
        done = conn.execute("UPDATE delegation_units SET body = ?, sha256 = ?, rev = (SELECT rev FROM delegation_units_meta)"
                            " WHERE delegation_id = ?", (body, units._sha256(delegation_id, body), delegation_id))
        assert done.rowcount == 1, f"no row {delegation_id}"
