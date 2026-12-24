"""Fork: ``store.fork`` and the fork behaviour of the store's schema and holder.

Carries the fork-added cases of the old ``tests/test_hermes_state_{core,maintenance,search}.py`` and one case per
fork-only verb that moved out of ``hermes_state.SessionDB``.
"""

from __future__ import annotations

import sqlite3
import threading

import pytest

import hermes_state
import hermes_state_ext
from persistence.core.errors import RewindWouldOrphanError
from persistence.sqlite import _holder, _schema
from persistence.sqlite._last_active import _expected_effective_last_active, backfill_effective_last_active
from persistence.sqlite.conversation._store import fork_undo
from persistence.sqlite.conversation._store.sessions import get_session
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.fixture()
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path), eager=True) as handle:
        yield handle


def _tables(store):
    return {row[0] for row in raw_holder(store)._read_all("SELECT name FROM sqlite_master")}


def _search(store, query):
    return store.search.search_messages(query)


# -- the trigram index config gate (session_store.trigram_fts) --------------------------------------


def _open_gated(tmp_path, monkeypatch, enabled):
    monkeypatch.setattr(_schema, "_trigram_fts_config_enabled", lambda: enabled)
    return open_persistence(profile_scope(home=tmp_path), eager=True)


def test_trigram_config_default_is_enabled(store):
    assert "messages_fts_trigram" in _tables(store)
    assert raw_holder(store)._trigram_available is True


def test_trigram_config_disabled_drops_existing_index(tmp_path, monkeypatch):
    with _open_gated(tmp_path, monkeypatch, True) as seeded:
        seed_session(seeded, "s1", "cli")
        seed_messages(seeded, "s1", {"role": "user", "content": "alpha beta gamma"})
        assert "messages_fts_trigram" in _tables(seeded)
    with _open_gated(tmp_path, monkeypatch, False) as reopened:
        assert "messages_fts_trigram" not in _tables(reopened)
        assert raw_holder(reopened)._trigram_available is False
        assert len(_search(reopened, "alpha")) == 1
        seed_messages(reopened, "s1", {"role": "assistant", "content": "delta epsilon"})
        assert len(_search(reopened, "delta")) == 1


def test_trigram_config_disabled_skips_creation(tmp_path, monkeypatch):
    with _open_gated(tmp_path, monkeypatch, False) as store:
        assert raw_holder(store)._fts_enabled is True
        assert "messages_fts" in _tables(store) and "messages_fts_trigram" not in _tables(store)
        seed_session(store, "s1", "cli")
        seed_messages(store, "s1", {"role": "user", "content": "hello gated world"})
        assert len(_search(store, "gated")) == 1
        triggers = raw_holder(store)._read_all("SELECT name FROM sqlite_master WHERE type = 'trigger'")
        assert not any("trigram" in row[0] for row in triggers)


def test_trigram_config_reenabled_rebuilds_and_backfills(tmp_path, monkeypatch):
    with _open_gated(tmp_path, monkeypatch, False) as gated:
        seed_session(gated, "s1", "cli")
        seed_messages(gated, "s1", {"role": "user", "content": "written while gated"})
    with _open_gated(tmp_path, monkeypatch, True) as restored:
        assert raw_holder(restored)._trigram_available is True
        assert raw_holder(restored)._read_one(
            "SELECT COUNT(*) FROM messages_fts_trigram WHERE messages_fts_trigram MATCH '\"while\"'")[0] == 1


def test_trigram_config_disabled_survives_stale_index_recovery(tmp_path, monkeypatch):
    """The stale-index rebuild must not bring back the index the config turned off."""
    with _open_gated(tmp_path, monkeypatch, False) as store:
        seed_session(store, "s1", "cli")
        seed_messages(store, "s1", {"role": "user", "content": "needle"})
        raw_holder(store).set_meta(_schema.FTS_STALE_KEY, "1")
    with _open_gated(tmp_path, monkeypatch, False) as store:
        assert "messages_fts_trigram" not in _tables(store)
        assert raw_holder(store)._trigram_available is False
        assert len(_search(store, "needle")) == 1


def test_trigram_fts_config_enabled_fail_open(monkeypatch):
    def boom():
        raise RuntimeError("config unavailable")
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", boom, raising=False)
    assert hermes_state_ext._trigram_fts_config_enabled() is True


# -- search_sessions_by_title -----------------------------------------------------------------------


def _discord_thread(store, session_id, display_name):
    seed_session(store, session_id, "discord")
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "UPDATE sessions SET display_name = ? WHERE id = ?", (display_name, session_id)))


def _title_ids(store, query):
    return [hit["id"] for hit in store.fork.search_sessions_by_title(query)]


def test_channel_and_thread_names_match(store):
    _discord_thread(store, "s1", "Daemonarchy / #voice-assitant / Desktop App")
    seed_session(store, "s2", "cli", title="Unrelated work")
    hits = store.fork.search_sessions_by_title("voice")
    assert [h["id"] for h in hits] == ["s1"]
    assert hits[0]["display_name"] == "Daemonarchy / #voice-assitant / Desktop App"
    assert "s1" in _title_ids(store, "desktop app")


def test_empty_query_returns_nothing(store):
    seed_session(store, "s1", "cli", title="Anything")
    assert _title_ids(store, "") == [] and _title_ids(store, "   ") == []


def test_like_wildcards_escaped(store):
    seed_session(store, "s1", "cli", title="100% coverage plan")
    seed_session(store, "s2", "cli", title="1000 things")
    assert _title_ids(store, "100%") == ["s1"]


def test_platform_only_query_matches_platform_sessions(store):
    _discord_thread(store, "dc", "Daemonarchy / #random")
    seed_session(store, "cli1", "cli", title="No platform words here")
    assert _title_ids(store, "discord") == ["dc"]


def test_platform_token_boosts_platform_sessions(store):
    _discord_thread(store, "dc", "Daemonarchy / #general")
    seed_session(store, "tg", "telegram", title="General chatter")
    assert _title_ids(store, "general discord")[:2] == ["dc", "tg"]


def test_ranking_exact_prefix_substring(store):
    seed_session(store, "sub", "cli", title="About deploy stuff")
    seed_session(store, "pre", "cli", title="Deploy pipeline")
    seed_session(store, "exact", "cli", title="Deploy")
    assert _title_ids(store, "deploy") == ["exact", "pre", "sub"]


def test_subagent_children_hidden(store):
    seed_session(store, "parent", "cli", title="Visible needle session")
    seed_session(store, "child", "subagent", parent_session_id="parent", title="Hidden needle child")
    assert _title_ids(store, "needle") == ["parent"]


def test_substring_case_insensitive(store):
    seed_session(store, "s1", "discord", title="DNS Blocking Portal Investigation")
    seed_session(store, "s2", "cli", title="Unrelated work")
    [hit] = store.fork.search_sessions_by_title("blocking portal")
    assert (hit["id"], hit["title"], hit["source"]) == ("s1", "DNS Blocking Portal Investigation", "discord")


def test_title_hits_still_outrank_channel_hits(store):
    _discord_thread(store, "chan", "Daemonarchy / #deploy-notes")
    seed_session(store, "titled", "cli", title="Deploy pipeline")
    assert _title_ids(store, "deploy") == ["titled", "chan"]


def test_untitled_and_nonmatching_excluded(store):
    seed_session(store, "s1", "cli")
    seed_session(store, "s2", "cli", title="Something else entirely")
    assert _title_ids(store, "needle") == []


# -- listings ---------------------------------------------------------------------------------------


def test_count_by_source_matches_the_listing_histogram(store):
    """The old ``session_counts_by_source`` is upstream's ``sessions.count_by_source``."""
    from persistence.conversation.sessions import SessionQuery, SessionWindow
    seed_session(store, "cli-1", "cli")
    seed_session(store, "telegram-1", "telegram")
    seed_session(store, "archived-1", "slack", archived=True)
    seed_session(store, "delegate-child", "tool", parent_session_id="cli-1",
                 model_config={"_delegate_from": "cli-1"})

    def histogram(include_archived):
        counts = {}
        for entry in store.sessions.list_sessions(
                SessionQuery(include_archived=include_archived), SessionWindow(limit=10000)):
            source = entry.as_list_row()["source"] or "cli"
            counts[source] = counts.get(source, 0) + 1
        return counts

    for include_archived in (False, True):
        assert dict(store.sessions.count_by_source(
            include_archived=include_archived, exclude_children=True)) == histogram(include_archived)


def test_pinned_defaults_false_and_roundtrips_through_reopen(tmp_path):
    from persistence.conversation.sessions import SessionQuery
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "s1", "cli")
        assert not store.sessions.get("s1").as_session_row()["pinned"]
        assert store.sessions.set_pinned("s1", True) is True
        assert store.sessions.set_pinned("missing", True) is False
    with open_persistence(profile_scope(home=tmp_path)) as reopened:
        assert reopened.sessions.get("s1").as_session_row()["pinned"]
        assert [bool(e.as_list_row()["pinned"]) for e in reopened.sessions.list_sessions(SessionQuery())] == [True]


def test_projected_compression_tip_keeps_root_pin(store):
    from persistence.conversation.sessions import SessionOrder, SessionQuery
    seed_session(store, "root", "cli", end_reason="compression")
    seed_session(store, "tip", "cli", parent_session_id="root")
    seed_messages(store, "tip", {"role": "user", "content": "hello"})
    assert store.sessions.set_pinned("root", True) is True
    [row] = [e.as_list_row() for e in store.sessions.list_sessions(SessionQuery(order=SessionOrder.LAST_ACTIVE))]
    assert (row["id"], row["_lineage_root_id"], bool(row["pinned"])) == ("tip", "root", True)


def test_messages_cursor_query_uses_session_id_index(store):
    plan = "\n".join(str(tuple(row)) for row in raw_holder(store)._read_all(
        "EXPLAIN QUERY PLAN SELECT * FROM messages WHERE session_id = ? AND id > ? ORDER BY id", ("s1", 0)))
    assert "USING INDEX idx_messages_session_id" in plan


# -- effective_last_active --------------------------------------------------------------------------


def _recency(store, session_id):
    return get_session(raw_holder(store), session_id)["effective_last_active"]


@pytest.mark.parametrize("root_exists", [False, True])
def test_import_recomputes_the_compression_roots_recency(store, root_exists):
    root = {"id": "root", "source": "cli", "end_reason": "compression",
            "messages": [{"role": "user", "content": "root", "timestamp": 100.0}]}
    child = {"id": "child", "source": "cli", "parent_session_id": "root",
             "messages": [{"role": "user", "content": "child", "timestamp": 500.0}]}
    if root_exists:
        assert store.maintenance.import_sessions([root]).ok
        assert store.maintenance.import_sessions([child]).ok
    else:
        assert store.maintenance.import_sessions([root, child]).ok
    assert _recency(store, "root") == 500.0


def test_backfill_and_audit_agree_with_the_chain_walk(store):
    holder = raw_holder(store)
    seed_session(store, "root", "cli")
    seed_messages(store, "root", {"role": "user", "content": "a", "timestamp": 100.0})
    store.sessions.end("root", "compression")
    seed_session(store, "tip", "cli", parent_session_id="root")
    seed_messages(store, "tip", {"role": "user", "content": "b", "timestamp": 500.0})
    holder._execute_write(lambda conn: conn.execute("UPDATE sessions SET effective_last_active = 1.0"))
    assert {row["id"] for row in store.fork.audit_effective_last_active()} == {"root", "tip"}
    backfill_effective_last_active(holder)
    assert store.fork.audit_effective_last_active() == []
    with holder._read_ctx() as conn:
        assert _expected_effective_last_active(conn, "root") == _recency(store, "root") == 500.0
    assert _recency(store, "tip") is None  # a continuation is hidden behind its root


def test_the_recency_root_walk_stops_at_a_branch_and_ends_on_a_cycle(store):
    from persistence.sqlite._last_active import _resolve_effective_last_active_root as root_of
    seed_session(store, "a", "cli", end_reason="compression")
    seed_session(store, "b", "cli", parent_session_id="a", end_reason="compression")
    seed_session(store, "c", "cli", parent_session_id="b")
    seed_session(store, "branch", "cli", parent_session_id="b", model_config={"_branched_from": "b"})
    holder = raw_holder(store)
    with holder._read_ctx() as conn:
        assert [root_of(conn, sid) for sid in ("a", "b", "c", "branch", "missing")] == ["a", "a", "a", "branch", None]
    holder._execute_write(lambda conn: conn.execute("UPDATE sessions SET parent_session_id = 'b' WHERE id = 'a'"))
    with holder._read_ctx() as conn:
        assert root_of(conn, "c") == "a"


def test_an_old_store_is_backfilled_on_open(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        seed_session(store, "s1", "cli")
        seed_messages(store, "s1", {"role": "user", "content": "a", "timestamp": 100.0})
        raw_holder(store)._execute_write(lambda conn: (
            conn.execute("UPDATE sessions SET effective_last_active = NULL"),
            conn.execute("DELETE FROM state_meta WHERE key = 'effective_last_active_backfill_version'")))
    with open_persistence(profile_scope(home=tmp_path)) as reopened:
        assert _recency(reopened, "s1") == 100.0


# -- undo and redo ----------------------------------------------------------------------------------


def _deactivate(store, *ids):
    marks = ",".join("?" for _ in ids)
    raw_holder(store)._execute_write(
        lambda conn: conn.execute(f"UPDATE messages SET active = 0 WHERE id IN ({marks})", ids))


def test_restore_ids_reactivates_only_inactive_rows_of_the_session(store):
    seed_session(store, "s1", "cli")
    seed_session(store, "s2", "cli")
    active, inactive = seed_messages(store, "s1", {"role": "user", "content": "a"},
                                     {"role": "assistant", "content": "b"})
    [other] = seed_messages(store, "s2", {"role": "user", "content": "c"})
    _deactivate(store, inactive, other)
    assert store.fork.restore_ids("s1", []) == 0
    assert store.fork.restore_ids("s1", [active, inactive, other, 99999]) == 1
    assert store.messages.active_message_ids("s1") == (active, inactive)
    assert store.messages.active_message_ids("s2") == ()
    assert store.fork.restore_ids("s1", [inactive]) == 0
    store.fork.bump_redo_count("s1")
    store.fork.bump_redo_count("s1")
    assert get_session(raw_holder(store), "s1")["redo_count"] == 2


def test_a_rewind_that_would_orphan_a_tool_row_is_refused(store):
    call = {"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}
    seed_session(store, "s1", "cli")
    result, owner = seed_messages(
        store, "s1", {"role": "tool", "content": "r", "tool_call_id": "c1", "tool_name": "t"},
        {"role": "assistant", "content": "", "tool_calls": [call]})
    with pytest.raises(RewindWouldOrphanError):
        fork_undo._raise_if_rewind_would_orphan_tool(raw_holder(store), "s1", owner)
    fork_undo._raise_if_rewind_would_orphan_tool(raw_holder(store), "s1", result)


# -- the other fork verbs ---------------------------------------------------------------------------


def test_interrupt_close_is_found_only_while_it_is_the_tail(store):
    seed_session(store, "s1", "cli", title="cut off")
    _, tail = seed_messages(store, "s1", {"role": "user", "content": "a"}, {"role": "assistant", "content": "b"})
    assert store.fork.most_recent_interrupt_close_session() is None
    store.fork.update_message_finish_reason("s1", tail, "interrupt_close")
    assert store.fork.most_recent_interrupt_close_session()["id"] == "s1"
    seed_messages(store, "s1", {"role": "user", "content": "go on"})
    assert store.fork.most_recent_interrupt_close_session() is None


def test_skew_histories_round_trip_and_clear(store):
    seed_session(store, "s1", "cli")
    store.fork.record_compression_skew_history("s1", [0.5, 0.6])
    store.fork.record_model_skew_history("openai", "m", [0.7])
    assert store.fork.get_compression_skew_history("s1") == [0.5, 0.6]
    assert store.fork.get_model_skew_history("openai", "m") == [0.7]
    store.fork.clear_compression_skew_history("s1")
    store.fork.clear_model_skew_history("openai", "m")
    assert store.fork.get_compression_skew_history("s1") == store.fork.get_model_skew_history("openai", "m") == []


def test_desktop_resume_breaker_suspends_the_fourth_claim(store):
    seed_session(store, "s1", "desktop")
    for attempt in range(4):
        marker = store.fork.upsert_desktop_resume_marker("s1", reason="restart", created_at=1000.0 + attempt)
        claim = store.fork.claim_desktop_auto_resume(
            "s1", marker_created_at=marker["created_at"], now=1000.0 + attempt)
        assert claim["claimed"] is (attempt < 3), claim
        assert store.fork.get_desktop_resume_marker("s1") is None
    assert claim["reason"] == "breaker_suspended"
    assert store.fork.clear_desktop_auto_resume_breaker("s1") is True


def test_compare_and_set_meta_creates_once_and_swaps_on_a_match(store):
    assert store.fork.get_meta_committed("k") is None
    assert store.fork.compare_and_set_meta("k", None, "1") is True
    assert store.fork.compare_and_set_meta("k", None, "2") is False
    assert store.fork.compare_and_set_meta("k", "0", "2") is False
    assert store.fork.compare_and_set_meta("k", "1", "2") is True
    assert store.fork.get_meta_committed("k") == "2"


def test_the_fork_door_and_the_stand_in_carry_the_same_verbs(store):
    assert hermes_state._FORK_METHODS == {n for n in dir(store.fork) if not n.startswith("_")}
    with pytest.raises(AttributeError):
        store.fork.not_a_verb


def test_the_stand_in_forwards_and_reopens_after_close(tmp_path, monkeypatch):
    monkeypatch.setattr(hermes_state, "_warned", True)
    db = hermes_state.SessionDB(tmp_path / "state.db")
    try:
        assert db.compare_and_set_meta("k", None, "1") is True
        db.close()
        assert db.get_meta_committed("k") == "1"
        with pytest.raises(AttributeError):
            db.not_a_method
    finally:
        db.close()


# -- the holder -------------------------------------------------------------------------------------


def test_a_cross_thread_statement_race_is_retried(store):
    calls = []

    def write(conn):
        calls.append(1)
        if len(calls) == 1:
            raise SystemError("<Connection> returned NULL without setting an exception")
        return "written"
    assert raw_holder(store)._execute_write(write) == "written"
    assert len(calls) == 2


def test_write_timings_cover_wait_callback_and_commit(store):
    timings: dict[str, float] = {}
    raw_holder(store)._execute_write(lambda conn: None, timings=timings)
    assert set(timings) == {"wait_s", "exec_s", "commit_s"}


def test_the_periodic_checkpoint_does_not_hold_the_writer_lock(store, monkeypatch):
    """Registry row 55: a checkpoint that takes long must not queue the process's writers."""
    holder = raw_holder(store)
    if not holder._wal_active:
        pytest.skip("WAL not active on this filesystem")
    entered, release = threading.Event(), threading.Event()
    real = holder._checkpoint_conn_locked

    class SlowConn:
        def execute(self, sql):
            entered.set()
            assert release.wait(10)
            return real().execute(sql)
    monkeypatch.setattr(holder, "_checkpoint_conn_locked", SlowConn)
    monkeypatch.setattr(_holder, "_wal_header_damage", lambda path: None)
    holder._kick_wal_checkpoint()
    try:
        assert entered.wait(10)
        assert holder._lock.acquire(timeout=1), "the running checkpoint holds the writer lock"
        holder._lock.release()
        first = holder._ckpt_thread
        holder._kick_wal_checkpoint()
        assert holder._ckpt_thread is first  # a running checkpoint absorbs the kick
    finally:
        release.set()
        holder._ckpt_thread.join(10)


def test_a_rebuilt_usage_table_keeps_latched_unknown_flags(tmp_path):
    ddl = _schema._SESSION_MODEL_USAGE_HEAL_DDL.replace(", billing_mode, task)", ", billing_mode)")
    conn = sqlite3.connect(tmp_path / "x.db", isolation_level=None)
    conn.executescript(f"CREATE TABLE sessions (id TEXT PRIMARY KEY); INSERT INTO sessions VALUES ('s'); {ddl};")
    conn.execute("INSERT INTO session_model_usage (session_id, model, usage_unknown) VALUES ('s', 'm', 1)")
    _schema._heal_session_model_usage_pk(None, conn.cursor())
    assert conn.execute("SELECT usage_unknown, input_tokens_unknown FROM session_model_usage").fetchall() == [(1, 0)]
    assert "task" in _schema._live_pk_columns(conn.cursor(), "session_model_usage")
    conn.close()


def test_a_kanban_workers_transcript_patience_ends_before_the_reaper(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_x")
    monkeypatch.setattr("hermes_cli.kanban_db_dispatch.TERMINAL_WORKER_REAP_GRACE_SECONDS", 120, raising=False)
    assert _holder._transcript_write_patience_s(180.0) == 90.0
    monkeypatch.delenv("HERMES_KANBAN_TASK")
    assert _holder._transcript_write_patience_s(180.0) == 180.0


def test_transcript_writes_outwait_cli_and_gateway_contention(store):
    holder = raw_holder(store)
    assert holder._TRANSCRIPT_WRITE_PATIENCE_S >= 30
    assert holder._TRANSCRIPT_WRITE_PATIENCE_S >= holder._WRITE_PATIENCE_S > 0


def test_list_rows_do_not_show_the_stored_recency_column(store):
    from persistence.conversation.sessions import SessionQuery
    seed_session(store, "s1", "cli")
    [entry] = store.sessions.list_sessions(SessionQuery())
    assert "effective_last_active" not in entry.as_list_row()
