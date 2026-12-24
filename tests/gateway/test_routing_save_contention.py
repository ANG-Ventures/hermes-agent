"""Single-route save validates off the writer, then proves the snapshot exactly inside it (t_5351bc6b).

The single-route save used to decode every row of the scope inside BEGIN IMMEDIATE; with one
other runnable Python thread that held the writer for seconds at ~900 routes. The save now runs the
authoritative check on a reader snapshot first and, inside EVERY write attempt, reuses that result
only if the durable rows are byte-identical to the snapshot. Everything else takes the original
full in-transaction check. These tests pin both halves: the fast path does no whole-scope decode
under the writer, and no interleaving lets a conflicting row through or changes an outcome.

The save lives in persistence/sqlite/gateway/routing.py and its check in _route_validation.py;
_RouteStore gives the cases one handle on the routing verbs and the store holder under them.
"""
from __future__ import annotations

import json
import random
import sqlite3

import pytest

from gateway.routing_identity import SessionKeyConflict
from persistence import PersistenceError, ProfileScope
from persistence.sqlite import SQLiteBackend
from persistence.sqlite.gateway import _route_validation, routing


def _key(chat: str, user: str = "u1", platform: str = "discord", kind: str = "group") -> str:
    return f"agent:main:{platform}:{kind}:{chat}:{user}"


def _entry(key: str, chat: str, user: str = "u1", platform: str = "discord", kind: str = "group",
           **extra) -> str:
    origin = {"platform": platform, "chat_id": chat, "chat_type": kind, "user_id": user}
    return json.dumps({"session_key": key, "origin": origin, **extra})


def _route(chat: str, user: str = "u1", **extra):
    key = _key(chat, user)
    return key, _entry(key, chat, user, **extra)


def _alias(chat: str, user: str = "u1", kind: str = "channel"):
    """A different chat-type spelling that claims the same routing owner as _route(chat, user)."""
    key = _key(chat, user, kind=kind)
    return key, _entry(key, chat, user, kind=kind)


class _RouteStore:
    """One state.db: the public routing verbs, plus the holder whose writer the cases interleave."""

    def __init__(self, path):
        scope = ProfileScope(profile_dir=path.parent, name="test")
        self._backend = SQLiteBackend({scope.hermes_home_key: path})
        self._routing = self._backend.open(scope).routing
        self.holder = self._backend.open(scope).holder()
        self.db_path = path

    def save(self, key, value, *, scope, timings=None):
        self._routing.upsert_routing_entry(key, value, routing_scope=scope, timings=timings)

    def replace(self, entries, *, scope, retired_keys=()):
        self._routing.replace_routing_entries(entries, routing_scope=scope, retired_keys=retired_keys)

    def load(self, *, scope):
        return self._routing.load_routing_entries(routing_scope=scope)

    def prevalidate(self, scope):
        return _route_validation._prevalidate_gateway_route(self.holder, {}, scope)

    def close(self):
        self._backend.close()


@pytest.fixture()
def db(tmp_path):
    database = _RouteStore(tmp_path / "state.db")
    yield database
    database.close()


def _rows(db, scope="s"):
    return db.load(scope=scope)


def _foreign_write(db, sql, params):
    """Commit through a second, independent connection (another process's view)."""
    conn = sqlite3.connect(str(db.db_path), timeout=5)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _foreign_insert(db, key, value, scope="s"):
    _foreign_write(db, "INSERT OR REPLACE INTO gateway_routing (scope, session_key, entry_json, updated_at) "
                       "VALUES (?, ?, ?, 0)", (scope, key, value))


def _seed(db, n=40, scope="s"):
    db.replace(dict(_route(str(1000 + i)) for i in range(n)), scope=scope)


class _DecodeCounter:
    """Proxy for the route check's json module: counts json.loads calls made while the writer
    connection is inside a transaction (i.e. under BEGIN IMMEDIATE)."""

    def __init__(self, db):
        self._db = db
        self.locked = 0
        self.unlocked = 0

    def __getattr__(self, name):
        return getattr(json, name)

    def loads(self, *args, **kwargs):
        conn = self._db.holder._conn
        if conn is not None and conn.in_transaction:
            self.locked += 1
        else:
            self.unlocked += 1
        return json.loads(*args, **kwargs)


def _disable_snapshot(monkeypatch):
    monkeypatch.setattr(routing, "_prevalidate_gateway_route", lambda holder, entries, scope: None)


# --- fast path ---------------------------------------------------------------------------------

def test_valid_unchanged_scope_decodes_nothing_under_the_writer(db, monkeypatch):
    _seed(db, 50)
    counter = _DecodeCounter(db)
    monkeypatch.setattr(_route_validation, "json", counter)
    timings = {}
    key, value = _route("1007", total_tokens=5)
    db.save(key, value, scope="s", timings=timings)
    assert counter.locked == 0, f"{counter.locked} JSON decodes ran inside BEGIN IMMEDIATE"
    assert counter.unlocked >= 51  # the authoritative check still ran, on the snapshot
    assert timings["route_check_mode"] == "snapshot"
    assert all(timings[stage] >= 0 for stage in ("route_precheck_s", "route_check_s", "route_sql_s"))
    assert json.loads(_rows(db)[key])["total_tokens"] == 5


def test_new_key_and_empty_scope_take_the_snapshot_path(db):
    timings = {}
    db.save(*_route("1"), scope="empty", timings=timings)
    assert timings["route_check_mode"] == "snapshot"
    timings = {}
    db.save(*_route("2"), scope="empty", timings=timings)
    assert timings["route_check_mode"] == "snapshot"
    assert len(_rows(db, "empty")) == 2


def test_unrelated_foreign_writes_do_not_invalidate_the_snapshot(db, monkeypatch):
    _seed(db, 20)
    original = db.holder._execute_write

    def write_after_foreign_commits(fn, *args, **kwargs):
        _foreign_insert(db, *_route("1001"), scope="other")  # same identity, other scope
        _foreign_write(db, "INSERT INTO state_meta (key, value) VALUES ('t5351', 'x') "
                           "ON CONFLICT(key) DO UPDATE SET value = 'y'", ())
        return original(fn, *args, **kwargs)

    monkeypatch.setattr(db.holder, "_execute_write", write_after_foreign_commits)
    timings = {}
    db.save(*_route("1001", total_tokens=9), scope="s", timings=timings)
    assert timings["route_check_mode"] == "snapshot"
    assert json.loads(_rows(db)[_key("1001")])["total_tokens"] == 9


# --- the snapshot is re-proved inside the writer -------------------------------------------------

def test_alias_inserted_by_another_connection_after_precheck_is_rejected(db, monkeypatch):
    _seed(db, 20)
    original = db.holder._execute_write
    alias_key, alias_value = _alias("2000")

    def write_after_foreign_alias(fn, *args, **kwargs):
        _foreign_insert(db, alias_key, alias_value)
        return original(fn, *args, **kwargs)

    monkeypatch.setattr(db.holder, "_execute_write", write_after_foreign_alias)
    timings = {}
    with pytest.raises(SessionKeyConflict):
        db.save(*_route("2000"), scope="s", timings=timings)
    assert timings["route_check_mode"] == "full"
    assert _key("2000") not in _rows(db)


@pytest.mark.parametrize("mutation", ["update_value", "delete_row", "insert_unrelated_row"])
def test_any_same_scope_change_falls_back_to_the_full_check(db, monkeypatch, mutation):
    _seed(db, 10)
    original = db.holder._execute_write
    target = _key("1003")

    def write_after_change(fn, *args, **kwargs):
        if mutation == "update_value":
            _foreign_write(db, "UPDATE gateway_routing SET entry_json = ? WHERE scope='s' AND session_key=?",
                           (_entry(target, "1003", total_tokens=1), target))
        elif mutation == "delete_row":
            _foreign_write(db, "DELETE FROM gateway_routing WHERE scope='s' AND session_key=?", (target,))
        else:
            _foreign_insert(db, *_route("4444"))
        return original(fn, *args, **kwargs)

    monkeypatch.setattr(db.holder, "_execute_write", write_after_change)
    timings = {}
    db.save(*_route("3000"), scope="s", timings=timings)
    assert timings["route_check_mode"] == "full"
    assert _key("3000") in _rows(db)


def test_every_write_attempt_re_proves_the_snapshot(db, monkeypatch):
    """Attempt 1 hits a lock error after its check; a foreign alias commits before the retry. The
    retry must not reuse attempt 1's positive result."""
    _seed(db, 10)
    alias_key, alias_value = _alias("5000")
    attempts = {"n": 0}
    original_write = db.holder._execute_write
    original_current = routing._gateway_route_snapshot_current
    modes = []

    def current(conn, scope, fingerprint):
        result = original_current(conn, scope, fingerprint)
        modes.append(result)
        return result

    def flaky_write(fn, *args, **kwargs):
        def wrapped(conn):
            attempts["n"] += 1
            result = fn(conn)
            if attempts["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return result
        return original_write(wrapped, *args, **kwargs)

    def sleep_then_alias(deadline, patience_s):
        _foreign_insert(db, alias_key, alias_value)
        return True

    monkeypatch.setattr(routing, "_gateway_route_snapshot_current", current)
    monkeypatch.setattr(db.holder, "_execute_write", flaky_write)
    monkeypatch.setattr(db.holder, "_sleep_before_write_retry", sleep_then_alias)
    with pytest.raises(SessionKeyConflict):
        db.save(*_route("5000"), scope="s")
    assert attempts["n"] == 2
    assert modes == [True, False]  # proved on attempt 1, re-proved (and refuted) on attempt 2
    assert _rows(db).get(_key("5000")) is None
    assert alias_key in _rows(db)


def test_rolled_back_attempt_retries_cleanly_on_the_snapshot(db, monkeypatch):
    _seed(db, 10)
    attempts = {"n": 0}
    original_write = db.holder._execute_write

    def flaky_write(fn, *args, **kwargs):
        def wrapped(conn):
            attempts["n"] += 1
            result = fn(conn)
            if attempts["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return result
        return original_write(wrapped, *args, **kwargs)

    monkeypatch.setattr(db.holder, "_execute_write", flaky_write)
    monkeypatch.setattr(db.holder, "_sleep_before_write_retry", lambda deadline, patience_s: True)
    timings = {}
    db.save(*_route("6000"), scope="s", timings=timings)
    assert attempts["n"] == 2
    assert timings["route_check_mode"] == "snapshot"
    assert _key("6000") in _rows(db)


class _RollingBackConn:
    """Writer-connection proxy: the in-transaction snapshot aggregate makes SQLite roll the write
    transaction back and raise (what SQLITE_NOMEM mid-statement does). Records every statement with
    whether a transaction was open when it ran."""

    def __init__(self, real):
        self._real = real
        self.statements = []

    def execute(self, sql, *args):
        self.statements.append((sql, self._real.in_transaction))
        if sql == _route_validation._GATEWAY_ROUTE_SNAPSHOT_SQL:
            self._real.rollback()
            raise sqlite3.OperationalError("out of memory")
        return self._real.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_rolled_back_snapshot_recheck_propagates_and_writes_nothing_unlocked(db, monkeypatch):
    """Prism 050adca40866: if the locked aggregate read rolls the transaction back, the save must
    raise, not run the full check and the UPSERT in autocommit outside the writer lock."""
    _seed(db, 10)
    original_write = db.holder._execute_write
    proxies = []

    def rolling_back_write(fn, *args, **kwargs):
        def wrapped(conn):
            proxy = _RollingBackConn(conn)
            proxies.append(proxy)
            return fn(proxy)
        return original_write(wrapped, *args, **kwargs)

    monkeypatch.setattr(db.holder, "_execute_write", rolling_back_write)
    with pytest.raises(PersistenceError, match="out of memory"):
        db.save(*_route("6100"), scope="s")
    statements = [st for proxy in proxies for st in proxy.statements]
    assert statements, "the write callback never ran"
    assert all(in_txn for _, in_txn in statements), \
        [sql.split()[0] for sql, in_txn in statements if not in_txn]
    assert not any("INSERT" in sql for sql, _ in statements)
    assert _key("6100") not in _rows(db)


@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be"])
def test_utf16_database_never_takes_the_snapshot_path(tmp_path, encoding):
    """Prism 4aff19322f0c: CAST AS BLOB counts bytes in the DATABASE encoding. A UTF-16 database
    must fall back to the full check, and the pad crafted to mis-frame under UTF-8 slicing must
    not let a second alias of the same routing owner through."""
    path = tmp_path / "state.db"
    raw = sqlite3.connect(str(path))
    raw.execute(f"PRAGMA encoding = '{encoding}'")
    raw.execute("CREATE TABLE _enc (x)")
    raw.commit()
    raw.close()
    database = _RouteStore(path)
    try:
        assert database.holder._read_all("PRAGMA encoding")[0][0] == encoding
        pad = '{"pad":"' + "x" * 20 + "55:" + "x" * 53 + '"}'
        timings = {}
        database.save(_key("42", kind="channel"), pad, scope="s", timings=timings)
        assert timings["route_check_mode"] == "full"
        timings = {}
        with pytest.raises(SessionKeyConflict):
            database.save(_key("42"), "{}", scope="s", timings=timings)
        assert timings["route_check_mode"] == "full"
        assert set(_rows(database)) == {_key("42", kind="channel")}
        # Ordinary routes keep exact identity too: both spellings of one owner still conflict.
        database.save(*_route("43"), scope="s")
        with pytest.raises(SessionKeyConflict):
            database.save(*_alias("43"), scope="s")
    finally:
        database.close()


def test_negative_precheck_is_never_reused(db, monkeypatch):
    """A conflict seen on the snapshot is not trusted either way: the writer runs the full check."""
    alias_key, alias_value = _alias("7000")
    db.save(alias_key, alias_value, scope="s")
    original = db.holder._execute_write

    def write_after_alias_removed(fn, *args, **kwargs):
        _foreign_write(db, "DELETE FROM gateway_routing WHERE session_key=?", (alias_key,))
        return original(fn, *args, **kwargs)

    monkeypatch.setattr(db.holder, "_execute_write", write_after_alias_removed)
    timings = {}
    db.save(*_route("7000"), scope="s", timings=timings)
    assert timings["route_check_mode"] == "full"
    assert list(_rows(db)) == [_key("7000")]


# --- unsupported rows fall back -----------------------------------------------------------------

@pytest.mark.parametrize("value_sql", ["CAST(? AS BLOB)", "?"])
def test_non_text_rows_fall_back_to_the_full_check(db, value_sql):
    _seed(db, 5)
    payload = b"\x00\xff" if value_sql == "?" else _entry(_key("8"), "8")
    _foreign_write(db, "INSERT INTO gateway_routing (scope, session_key, entry_json, updated_at) "
                       f"VALUES ('s', ?, {value_sql}, 0)", (_key("8"), payload))
    timings = {}
    db.save(*_route("8001"), scope="s", timings=timings)
    assert timings["route_check_mode"] == "full"


def test_blob_twin_of_the_snapshot_text_is_not_accepted(db):
    """A BLOB framed by its byte length equals the same text's framing; the type guard must refute it."""
    key, value = _route("9")
    db.save(key, value, scope="s")
    snapshot = db.prevalidate("s")
    assert snapshot is not None
    _foreign_write(db, "UPDATE gateway_routing SET entry_json = CAST(entry_json AS BLOB) WHERE session_key=?",
                   (key,))
    assert db.prevalidate("s") is None
    with db.holder._lock:
        db.holder._conn.execute("BEGIN IMMEDIATE")
        try:
            assert _route_validation._gateway_route_snapshot_current(db.holder._conn, "s", snapshot) is False
        finally:
            db.holder._conn.rollback()


def test_snapshot_round_trips_awkward_text_exactly(db):
    pairs = {_key("a,b;c:1"): "{\"x\": \"\\u00e9\u00e9 ;,:12:\u2603\U0001f600\"}",
             _key("nul"): "pre\x00post", _key("z"): "not json at all", "12:34": "", "": "5:x"}
    for k, v in pairs.items():
        _foreign_insert(db, k, v, scope="w")
    raw = [tuple(row) for row in db.holder._conn.execute(
        "SELECT session_key, entry_json FROM gateway_routing WHERE scope='w'").fetchall()]
    snapshot = db.prevalidate("w")
    assert _route_validation._gateway_route_snapshot_pairs(snapshot) == sorted(raw) == sorted(pairs.items())
    with db.holder._lock:
        db.holder._conn.execute("BEGIN IMMEDIATE")
        try:
            assert _route_validation._gateway_route_snapshot_current(db.holder._conn, "w", snapshot)
            db.holder._conn.execute("UPDATE gateway_routing SET entry_json = 'pre' || char(0) || 'posu' "
                             "WHERE scope='w' AND session_key=?", (_key("nul"),))
            assert not _route_validation._gateway_route_snapshot_current(db.holder._conn, "w", snapshot)
        finally:
            db.holder._conn.rollback()


@pytest.mark.parametrize("encoded", ["3:abc", "3:abc1:", "x:abc1:d", "9:abc1:d", "3:abc1:d2:ef"])
def test_snapshot_pairs_refuse_malformed_framing(encoded):
    count = 1
    assert _route_validation._gateway_route_snapshot_pairs(("UTF-8", count, 0.0, encoded)) is None


@pytest.mark.parametrize("encoding", ["UTF-16le", "UTF-16be", None])
def test_snapshot_pairs_refuse_non_utf8_databases(encoding):
    """Well-formed framing is still refused unless the database encoding is UTF-8."""
    assert _route_validation._gateway_route_snapshot_pairs(("UTF-8", 1, 0.0, "1:a1:b")) == [("a", "b")]
    assert _route_validation._gateway_route_snapshot_pairs((encoding, 1, 0.0, "1:a1:b")) is None


# --- parity with the original full in-transaction check -----------------------------------------

def _outcome(db, monkeypatch, snapshot_enabled, setup, key, value, scope="s"):
    if not snapshot_enabled:
        _disable_snapshot(monkeypatch)
    setup(db)
    try:
        db.save(key, value, scope=scope)
        result = ("ok",)
    except Exception as exc:  # noqa: BLE001 - outcome parity includes the exception type and args
        result = (type(exc).__name__, exc.args)
    monkeypatch.undo()
    return result, {s: _rows(db, s) for s in ("s", "other")}


PARITY_CASES = {
    "malformed_row_key_only_ownership": (
        lambda db: _foreign_insert(db, _key("10"), "{not json"), *_route("10")),
    "malformed_row_alias_conflict": (
        lambda db: _foreign_insert(db, _alias("11")[0], "{not json"), *_route("11")),
    "legacy_short_key_row": (
        lambda db: _foreign_insert(db, "discord:12", _entry("discord:12", "12")), *_route("12")),
    "legacy_short_key_candidate": (
        lambda db: _seed(db, 3), "discord:13", _entry("discord:13", "1001")),
    "conflict_error_ordering": (
        lambda db: (_foreign_insert(db, *_alias("14")), _foreign_insert(db, *_alias("14", kind="dm"))),
        *_route("14")),
    "existing_duplicate_owners": (
        lambda db: (_foreign_insert(db, *_route("15")), _foreign_insert(db, *_alias("15"))), *_route("16")),
    "scope_isolation": (
        lambda db: _foreign_insert(db, *_alias("17"), scope="other"), *_route("17")),
    "non_dict_json_row": (
        lambda db: _foreign_insert(db, _key("18"), "[1, 2]"), *_route("18")),
}


@pytest.mark.parametrize("case", sorted(PARITY_CASES))
def test_outcome_parity_with_full_check(tmp_path, monkeypatch, case):
    setup, key, value = PARITY_CASES[case]
    results = []
    for enabled in (False, True):
        database = _RouteStore(tmp_path / f"{case}-{enabled}.db")
        try:
            results.append(_outcome(database, monkeypatch, enabled, setup, key, value))
        finally:
            database.close()
    assert results[0] == results[1]


def test_retirement_and_bulk_replace_are_unchanged(db):
    old_key, old_value = _alias("20")
    db.save(old_key, old_value, scope="s")
    new_key, new_value = _route("20")
    with pytest.raises(SessionKeyConflict):
        db.replace({old_key: old_value, new_key: new_value}, scope="s")
    db.replace({new_key: new_value}, scope="s", retired_keys=(old_key,))
    assert list(_rows(db)) == [new_key]
    timings = {}
    db.save(new_key, _entry(new_key, "20", total_tokens=3), scope="s", timings=timings)
    assert timings["route_check_mode"] == "snapshot"
    with pytest.raises(SessionKeyConflict):
        db.save(old_key, old_value, scope="s")


@pytest.mark.parametrize("seed", range(12))
def test_randomized_differential_against_full_check(tmp_path, monkeypatch, seed):
    """Same op sequence, with and without the snapshot path, interleaving foreign commits between
    the precheck and the writer: identical outcomes and identical tables after every step."""
    rng = random.Random(seed)
    ops = []
    for _ in range(60):
        chat = str(rng.randrange(12))
        kind = rng.random()
        if kind < 0.45:
            ops.append(("save", *_route(chat, total_tokens=rng.randrange(3))))
        elif kind < 0.6:
            ops.append(("save", *_alias(chat)))
        elif kind < 0.7:
            ops.append(("save", f"discord:{chat}", _entry(f"discord:{chat}", chat)))
        elif kind < 0.8:
            ops.append(("foreign", *_alias(chat), rng.choice(["s", "other"])))
        elif kind < 0.88:
            ops.append(("foreign", _key(chat), "{broken", "s"))
        elif kind < 0.95:
            ops.append(("foreign_delete", _key(chat) if rng.random() < .5 else _alias(chat)[0]))
        else:
            ops.append(("save_other_scope", *_route(chat)))
    traces = []
    for enabled in (False, True):
        database = _RouteStore(tmp_path / f"diff-{seed}-{enabled}.db")
        original = database.holder._execute_write
        pending = []

        def write_with_interleave(fn, *args, _orig=original, _db=database, _pending=pending, **kwargs):
            while _pending:
                _pending.pop(0)(_db)
            return _orig(fn, *args, **kwargs)

        database.holder._execute_write = write_with_interleave
        if not enabled:
            _disable_snapshot(monkeypatch)
        trace = []
        try:
            for op in ops:
                if op[0] in ("foreign", "foreign_delete"):
                    if op[0] == "foreign":
                        pending.append(lambda d, o=op: _foreign_insert(d, o[1], o[2], scope=o[3]))
                    else:
                        pending.append(lambda d, o=op: _foreign_write(
                            d, "DELETE FROM gateway_routing WHERE session_key=?", (o[1],)))
                    continue
                scope = "other" if op[0] == "save_other_scope" else "s"
                try:
                    database.save(op[1], op[2], scope=scope)
                    trace.append("ok")
                except Exception as exc:  # noqa: BLE001
                    trace.append((type(exc).__name__, exc.args))
                trace.append((sorted(_rows(database, "s").items()), sorted(_rows(database, "other").items())))
        finally:
            monkeypatch.undo()
            database.close()
        traces.append(trace)
    assert traces[0] == traces[1]
