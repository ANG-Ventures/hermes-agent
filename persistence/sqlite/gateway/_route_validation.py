"""Fork: the routing-identity uniqueness check of a route save, run mostly outside the write lock."""

from __future__ import annotations

import json

from persistence.sqlite._holder import ReadHolder

# Snapshot for the single-route save (t_5351bc6b). The scope's rows are read as ONE aggregate value,
# both for the authoritative check outside the writer and for the exact recheck inside it. One
# sqlite3_step matters: a per-row fetch releases and re-takes the GIL each row, and with one
# runnable Python thread a 929-row fetchall took ~4.5 s (held under BEGIN IMMEDIATE before this).
# Each value is framed by its exact UTF-8 byte length (CAST AS BLOB counts every byte; length() of
# text stops at a NUL), so the string is a lossless encoding of the ordered pairs. Non-text values
# (NULL, BLOB, number) are counted, never framed: their framing could equal a text twin's. The
# byte counts are in the DATABASE encoding, so a non-UTF-8 database never takes this path.
_GATEWAY_ROUTE_SNAPSHOT_SQL = (
    "SELECT (SELECT encoding FROM pragma_encoding), count(*), "
    "total(typeof(session_key) <> 'text' OR typeof(entry_json) <> 'text'), "
    "group_concat(length(CAST(session_key AS BLOB)) || ':' || session_key"
    " || length(CAST(entry_json AS BLOB)) || ':' || entry_json, '') "
    "FROM (SELECT session_key, entry_json FROM gateway_routing WHERE scope = ? ORDER BY session_key)")


def _gateway_route_snapshot_pairs(row):
    """Decode one _GATEWAY_ROUTE_SNAPSHOT_SQL row into its ordered (key, entry_json) pairs; None
    when the scope holds a non-text value or the framing does not parse exactly."""
    encoding, count, unsupported, encoded = row
    if encoding != "UTF-8" or unsupported != 0:
        return None
    data, pairs, pos = (encoded or "").encode("utf-8"), [], 0
    try:
        while pos < len(data):
            fields = []
            for _ in range(2):
                colon = data.index(b":", pos)
                end = colon + 1 + int(data[pos:colon])
                if end > len(data):
                    return None
                fields.append(data[colon + 1:end].decode("utf-8"))
                pos = end
            pairs.append(tuple(fields))
    except ValueError:
        return None
    return pairs if len(pairs) == count else None


def _prevalidate_gateway_route(holder: ReadHolder, entries, scope):
    """Run the authoritative check on a pooled-reader snapshot, outside the writer.

    Returns the snapshot row only when the check PASSED; None on a conflict, a read failure or an
    unsupported row. A negative result is never reused: the caller runs the full in-transaction
    check, which raises the original error in the original order."""
    try:
        rows = holder._read_all(_GATEWAY_ROUTE_SNAPSHOT_SQL, (scope,))
        snapshot = tuple(rows[0])
        pairs = _gateway_route_snapshot_pairs(snapshot)
        if pairs is None:
            return None
        _assert_unique_gateway_route_rows(entries, dict(pairs))
    except Exception:
        return None
    return snapshot


def _gateway_route_snapshot_current(conn, scope, snapshot) -> bool:
    """Inside the write transaction: are the scope's durable rows exactly the validated snapshot?"""
    if snapshot is None:
        return False
    try:
        return tuple(conn.execute(_GATEWAY_ROUTE_SNAPSHOT_SQL, (scope,)).fetchone()) == snapshot
    except Exception:
        # SQLite may have rolled the write transaction back (e.g. SQLITE_NOMEM): the full check would
        # then run in autocommit, unlocked. Fall back only while the transaction is still ours.
        if not conn.in_transaction:
            raise
        return False


def _assert_unique_gateway_routes(conn, entries, scope, *, retired_keys=()):
    durable = dict(conn.execute(
        "SELECT session_key, entry_json FROM gateway_routing WHERE scope = ?", (scope,)
    ).fetchall())
    _assert_unique_gateway_route_rows(entries, durable, retired_keys=retired_keys)


def _assert_unique_gateway_route_rows(entries, durable, *, retired_keys=()):
    """The authoritative decode + routing-identity uniqueness check over raw rows."""
    from gateway.routing_identity import assert_unique_routing_entries

    def decode(rows):
        decoded = {}
        for key, value in rows.items():
            try:
                decoded[key] = json.loads(value)
            except (ValueError, TypeError):
                decoded[key] = {}  # Key-only ownership still guards legacy rows.
        return decoded

    assert_unique_routing_entries(decode(entries), decode(durable), retired_keys=retired_keys)
