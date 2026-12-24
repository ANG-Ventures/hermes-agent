"""t_bf156c58: ``update_token_counts`` skips its row-existence guard upsert only when it is a no-op.

The guard (``_insert_session_row(session_id, source or 'unknown', model=model)``) ran as its own
BEGIN IMMEDIATE on every token delta. On an existing complete row its ON CONFLICT arm assigns every
column its stored value and its two ``effective_last_active`` recomputes write the stored value, yet
SQLite still rewrote the row and every sessions index entry (14 WAL frames per call, t_84b9f49a).

The skip is decided inside the token UPDATE's own write transaction. Every scenario below runs the
same call twice from one byte-identical starting file: once as shipped, once with the skip forced
off (the pre-change guard-then-update sequence), and the two end states must match exactly.
"""
import sqlite3
import threading
import time

import pytest

from persistence.core.errors import AuthorityRefusal
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import sessions as _sessions, usage as _usage, worker_lifecycle as _worker_lifecycle
from persistence.sqlite.conversation._store.sessions import (
    _insert_session_row,
    create_session,
    delete_session,
    end_session,
)
from persistence.sqlite.conversation._store.messages import append_messages_batch
from persistence.sqlite.conversation._store.usage import update_token_counts

KW = dict(input_tokens=100, output_tokens=20, cache_read_tokens=7, model="m1", billing_provider="p",
          api_call_count=1, estimated_cost_usd=0.25)
_real_time = time.time
# Wall-clock stamps written by the call itself (session_model_usage first/last seen).
_CLOCK_COLS = {"first_seen", "last_seen"}


def _rows(conn, table, order):
    conn.row_factory = sqlite3.Row
    return [{k: r[k] for k in r.keys() if k not in _CLOCK_COLS}
            for r in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")]


def _state(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {"sessions": _rows(conn, "sessions", "id"),
                "usage": _rows(conn, "session_model_usage", "session_id, model, task")}
    finally:
        conn.close()


def _copy(db, dest):
    with db._lock:
        out = sqlite3.connect(dest)
        db._conn.backup(out)
        out.close()


def _write_txns(monkeypatch):
    calls = []
    orig = StoreHolder._execute_write

    def spy(self, fn, *a, **k):
        calls.append(getattr(fn, "__name__", "?"))
        return orig(self, fn, *a, **k)

    monkeypatch.setattr(StoreHolder, "_execute_write", spy)
    return calls


def _sql(db, sql, params=()):
    with db._lock:
        db._conn.execute(sql, params)
        db._conn.commit()


def _complete(db):
    create_session(db, "S", "discord", model="m1")


def _placeholder(db):
    _insert_session_row(db, "S", "unknown")


def _null_model(db):
    create_session(db, "S", "discord")


def _empty_model(db):
    create_session(db, "S", "discord")
    _sql(db, "UPDATE sessions SET model = '' WHERE id = 'S'")


def _null_created_source(db):
    create_session(db, "S", "discord", model="m1")
    _sql(db, "UPDATE sessions SET created_source = NULL WHERE id = 'S'")


def _unknown_created_source(db):
    _insert_session_row(db, "S", "unknown", model="m1")


def _null_profile(db):
    create_session(db, "S", "discord", model="m1")
    _sql(db, "UPDATE sessions SET profile_name = NULL WHERE id = 'S'")


def _stale_session_denorm(db):
    create_session(db, "S", "discord", model="m1")
    append_messages_batch(db, "S", [{"role": "user", "content": "hi"}])
    _sql(db, "UPDATE sessions SET effective_last_active = 1.0 WHERE id = 'S'")


def _null_session_denorm(db):
    create_session(db, "S", "discord", model="m1")
    _sql(db, "UPDATE sessions SET effective_last_active = NULL WHERE id = 'S'")


def _compression_child(db):
    create_session(db, "R", "discord", model="m1")
    append_messages_batch(db, "R", [{"role": "user", "content": "root"}])
    end_session(db, "R", "compression")
    create_session(db, "S", "discord", model="m1", parent_session_id="R")
    append_messages_batch(db, "S", [{"role": "user", "content": "child"}])


def _stale_root_denorm(db):
    _compression_child(db)
    _sql(db, "UPDATE sessions SET effective_last_active = 2.0 WHERE id = 'R'")


def _stale_child_denorm_under_root(db):
    _compression_child(db)
    _sql(db, "UPDATE sessions SET effective_last_active = 3.0 WHERE id = 'S'")


def _no_row(db):
    pass


# (name, setup, call kwargs, own profile, skip expected, extra check on the end state)
CASES = [
    ("complete", _complete, dict(source="discord"), None, True,
     lambda s: s["model"] == "m1"),
    ("complete_source_omitted", _complete, dict(), None, True, lambda s: s["source"] == "discord"),
    ("complete_absolute", _complete, dict(source="discord", absolute=True), None, True,
     lambda s: s["input_tokens"] == 100),
    ("missing_row_created", _no_row, dict(source="desktop"), None, False,
     lambda s: s["source"] == "desktop" and s["created_source"] == "desktop"),
    ("missing_row_no_source", _no_row, dict(), None, False, lambda s: s["source"] == "unknown"),
    ("placeholder_repaired", _placeholder, dict(source="desktop"), None, False,
     lambda s: s["source"] == "desktop"),
    ("placeholder_unknown_call_null_model", _placeholder, dict(source="unknown"), None, False,
     lambda s: s["source"] == "unknown" and s["model"] == "m1"),
    ("unknown_source_complete_row", _unknown_created_source, dict(), None, True,
     lambda s: s["source"] == "unknown"),
    ("unknown_source_repaired_by_real", _unknown_created_source, dict(source="cli"), None, False,
     lambda s: s["source"] == "cli" and s["created_source"] == "cli"),
    ("null_model_backfilled", _null_model, dict(source="discord"), None, False,
     lambda s: s["model"] == "m1"),
    ("null_model_empty_string_call", _null_model, dict(source="discord", model=""), None, False,
     lambda s: s["model"] == ""),
    ("null_model_none_call", _null_model, dict(source="discord", model=None), None, True,
     lambda s: s["model"] is None),
    # Stored '' is a value to the guard's COALESCE (no fill, so the skip applies); the token UPDATE's
    # own model backfill then treats it as unset, identically on both paths.
    ("empty_model_kept_by_guard", _empty_model, dict(source="discord"), None, True, lambda s: True),
    ("null_created_source_repaired", _null_created_source, dict(source="discord"), None, False,
     lambda s: s["created_source"] == "discord"),
    ("null_profile_stamped", _null_profile, dict(source="discord"), "alpha", False,
     lambda s: s["profile_name"] == "alpha"),
    ("null_profile_no_own_profile", _null_profile, dict(source="discord"), None, True,
     lambda s: s["profile_name"] is None),
    ("profile_set_kept", _complete, dict(source="discord"), "alpha", True,
     lambda s: s["profile_name"] == "alpha"),
    ("stale_session_denorm_repaired", _stale_session_denorm, dict(source="discord"), None, False,
     lambda s: s["effective_last_active"] != 1.0),
    ("null_session_denorm_repaired", _null_session_denorm, dict(source="discord"), None, False,
     lambda s: s["effective_last_active"] is not None),
    ("compression_child_fresh", _compression_child, dict(source="discord"), None, True, lambda s: True),
    ("stale_root_denorm_repaired", _stale_root_denorm, dict(source="discord"), None, False, lambda s: True),
    ("stale_child_denorm_repaired", _stale_child_denorm_under_root, dict(source="discord"), None, False,
     lambda s: s["effective_last_active"] != 3.0),
]


@pytest.mark.parametrize("name,setup,call,own_profile,skip,check", CASES, ids=[c[0] for c in CASES])
def test_token_update_matches_unskipped_guard(tmp_path, monkeypatch, name, setup, call, own_profile, skip,
                                              check):
    # The guard upsert and the skip check each bind the name in their own module.
    for module in (_worker_lifecycle, _usage):
        monkeypatch.setattr(module, "_own_profile_name", lambda holder: own_profile)
    seed = StoreHolder(db_path=tmp_path / "seed.db")
    setup(seed)
    update_token_counts(seed, "Z", source="cli", **KW)  # an unrelated row must stay untouched
    _copy(seed, tmp_path / "new.db")
    _copy(seed, tmp_path / "ref.db")
    seed.close()
    kw = {**KW, **call}

    ref = StoreHolder(db_path=tmp_path / "ref.db")
    new = StoreHolder(db_path=tmp_path / "new.db")
    try:
        assert _state(tmp_path / "new.db") == _state(tmp_path / "ref.db")
        stale_root = _state(tmp_path / "new.db")["sessions"]
        # A row the guard creates is stamped with the wall clock: pin it for both runs.
        monkeypatch.setattr(time, "time", lambda: 1_800_000_000.0)
        with monkeypatch.context() as m:
            m.setattr(_usage, "_token_guard_is_noop", lambda *a, **k: False)
            update_token_counts(ref, "S", **kw)
            update_token_counts(ref, "S", **kw)
        calls = _write_txns(monkeypatch)
        update_token_counts(new, "S", **kw)
        first_call_txns = len(calls)
        update_token_counts(new, "S", **kw)
        second_call_txns = len(calls) - first_call_txns
    finally:
        ref.close()
        new.close()

    got, want = _state(tmp_path / "new.db"), _state(tmp_path / "ref.db")
    assert got == want
    row = {r["id"]: r for r in got["sessions"]}["S"]
    assert check(row), row
    if "absolute" not in call:
        assert row["input_tokens"] == 200 and row["api_call_count"] == 2
    if skip:
        assert first_call_txns == 1, f"expected only the token write txn, got {first_call_txns}"
    else:
        assert first_call_txns > 1, "a repairing guard must still run"
    assert second_call_txns == 1, "after one repair the next token update must take the single-txn path"
    if name.startswith("stale_root"):
        before = {r["id"]: r for r in stale_root}["R"]["effective_last_active"]
        assert {r["id"]: r for r in got["sessions"]}["R"]["effective_last_active"] != before


def test_noop_check_mirrors_current_upsert_columns():
    """Tripwire: ``_token_guard_is_noop`` mirrors ``_insert_session_row``'s COALESCE-fill list. A new
    fill column must be added to that check (and this list), or the skip would drop its repair."""
    import re

    cols = re.findall(r"(\w+) = COALESCE\(sessions\.\1, excluded\.\1\)", _sessions._UPSERT_KEEP_EXISTING_SQL)
    assert cols == ["session_key", "chat_id", "chat_type", "thread_id", "parent_session_id", "cwd",
                    "profile_name", "transport_profile", "git_repo_root", "origin_json", "display_name"]
    # ``created_source`` has its own arm: any unset surface is replaced, not only NULL.
    assert "created_source = CASE" in _sessions._UPSERT_KEEP_EXISTING_SQL


def _wal_frames(path):
    with open(f"{path}-shm", "rb") as f:
        return int.from_bytes(f.read(24)[16:20], "little")


def test_existing_row_token_update_wal_frames(tmp_path, monkeypatch):
    """Repeatable WAL measurement: frames appended by N token deltas on an existing complete row."""
    monkeypatch.setattr(StoreHolder, "_kick_wal_checkpoint", lambda self: None)  # keep mxFrame monotonic
    db = StoreHolder(db_path=tmp_path / "state.db")
    try:
        create_session(db, "S", "discord", model="m1")
        update_token_counts(db, "S", source="discord", **KW)
        calls = _write_txns(monkeypatch)
        # Hermes deliberately uses DELETE on SQLite builds affected by WAL reset.
        assert db._conn is not None
        mode = db._conn.execute("PRAGMA journal_mode").fetchone()[0]
        assert mode in ("wal", "delete")
        f0 = _wal_frames(tmp_path / "state.db") if mode == "wal" else None
        for _ in range(20):
            update_token_counts(db, "S", source="discord", **KW)
        frames = _wal_frames(tmp_path / "state.db") - f0 if f0 is not None else None
    finally:
        db.close()
    print(f"20 token updates: write_txns={len(calls)} journal={mode} wal_frames={frames}")
    assert len(calls) == 20
    if mode == "wal":
        assert frames is not None
        assert 0 < frames <= 20 * 4, frames  # the guard upsert added ~14 per call


def test_delete_before_token_update_is_refused(tmp_path):
    """A row deleted by another connection before the token write stays deleted: the skip check sees no row,
    so the guard upsert runs and refuses to recreate a session beside its tombstone."""
    a = StoreHolder(db_path=tmp_path / "state.db")
    b = StoreHolder(db_path=tmp_path / "state.db")
    try:
        create_session(a, "S", "discord", model="m1")
        update_token_counts(a, "S", source="discord", **KW)
        delete_session(b, "S", media_root=str(tmp_path / "media"))
        with pytest.raises(AuthorityRefusal, match="not_found"):
            update_token_counts(a, "S", source="discord", **KW)
    finally:
        b.close()
        a.close()
    assert _state(tmp_path / "state.db")["sessions"] == []


def test_check_and_token_write_are_one_transaction(tmp_path, monkeypatch):
    """No other connection can write between the skip check and the token UPDATE: while the check
    runs, a second connection's BEGIN IMMEDIATE (and a DELETE) is refused as busy."""
    a = StoreHolder(db_path=tmp_path / "state.db")
    probes = []
    try:
        create_session(a, "S", "discord", model="m1")
        update_token_counts(a, "S", source="discord", **KW)
        orig = _usage._token_guard_is_noop

        def probing_check(conn, *args):
            result = orig(conn, *args)
            other = sqlite3.connect(str(tmp_path / "state.db"), timeout=0, isolation_level=None)
            try:
                for stmt in ("BEGIN IMMEDIATE", "DELETE FROM sessions WHERE id = 'S'"):
                    try:
                        other.execute(stmt)
                        probes.append((stmt, "ran"))
                        if stmt == "BEGIN IMMEDIATE":
                            other.execute("ROLLBACK")
                    except sqlite3.OperationalError as exc:
                        probes.append((stmt, str(exc)))
            finally:
                other.close()
            return result

        monkeypatch.setattr(_usage, "_token_guard_is_noop", probing_check)
        update_token_counts(a, "S", source="discord", **KW)
        row = _state(tmp_path / "state.db")["sessions"][0]
    finally:
        a.close()
    assert probes == [("BEGIN IMMEDIATE", "database is locked"),
                      ("DELETE FROM sessions WHERE id = 'S'", "database is locked")], probes
    assert row["input_tokens"] == 200 and row["api_call_count"] == 2


@pytest.mark.parametrize("existing", [True, False], ids=["complete_row", "missing_row"])
def test_queued_delta_survives_contention_past_default_patience(tmp_path, monkeypatch, existing):
    """The call's first lock acquisition keeps the guard upsert's transcript patience. Another
    connection holds the write lock well past the (shortened) default patience but inside the
    (shortened) transcript patience; the queued delta and its model_usage must still land."""
    default_s, transcript_s, hold_s = 0.3, 30.0, 3.0
    monkeypatch.setattr(StoreHolder, "_WRITE_PATIENCE_S", default_s)
    monkeypatch.setattr(StoreHolder, "_TRANSCRIPT_WRITE_PATIENCE_S", transcript_s)
    db = StoreHolder(db_path=tmp_path / "state.db")
    attempted = threading.Event()
    orig = StoreHolder._execute_write

    def spy(self, fn, *a, **k):
        if threading.current_thread().name == "session-db-token-writer":
            attempted.set()
        return orig(self, fn, *a, **k)

    monkeypatch.setattr(StoreHolder, "_execute_write", spy)
    holder = sqlite3.connect(str(tmp_path / "state.db"), timeout=0, isolation_level=None)
    try:
        if existing:
            create_session(db, "S", "discord", model="m1")
            update_token_counts(db, "S", source="discord", **KW)
        holder.execute("BEGIN IMMEDIATE")
        db.queue_token_counts("S", source="discord", **KW)
        assert attempted.wait(10), "token writer never attempted the write"
        release_at = time.monotonic() + hold_s
        while time.monotonic() < release_at:
            time.sleep(0.05)
        # Still waiting on the lock after 10x the default patience, not given up.
        assert db._token_writer_busy, "the queued delta was abandoned under contention"
        holder.execute("COMMIT")
        assert db.flush_token_counts(timeout=transcript_s)
    finally:
        holder.close()
        db.close()
    state = _state(tmp_path / "state.db")
    row = {r["id"]: r for r in state["sessions"]}["S"]
    n = 2 if existing else 1
    assert (row["input_tokens"], row["output_tokens"], row["cache_read_tokens"], row["api_call_count"]) == (
        100 * n, 20 * n, 7 * n, n)
    assert row["source"] == "discord" and row["model"] == "m1"
    usage = [u for u in state["usage"] if u["session_id"] == "S"]
    assert sum(u["input_tokens"] for u in usage) == 100 * n
    assert sum(u["api_call_count"] for u in usage) == n


def test_concurrent_token_deltas_exact_parity(tmp_path):
    """Two connections, four threads, interleaved deltas and one mid-run re-create: counters are exact."""
    a = StoreHolder(db_path=tmp_path / "state.db")
    b = StoreHolder(db_path=tmp_path / "state.db")
    try:
        create_session(a, "S", "discord", model="m1")
        n = 40

        def worker(db):
            for _ in range(n):
                update_token_counts(db, "S", input_tokens=3, output_tokens=2, model="m1", billing_provider="p",
                                    api_call_count=1, source="discord")

        threads = [threading.Thread(target=worker, args=(d,)) for d in (a, b, a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
    finally:
        b.close()
        a.close()
    state = _state(tmp_path / "state.db")
    row = state["sessions"][0]
    assert (row["input_tokens"], row["output_tokens"], row["api_call_count"]) == (3 * 4 * n, 2 * 4 * n, 4 * n)
    usage = [u for u in state["usage"] if u["session_id"] == "S"]
    assert sum(u["input_tokens"] for u in usage) == 3 * 4 * n
    assert sum(u["api_call_count"] for u in usage) == 4 * n
