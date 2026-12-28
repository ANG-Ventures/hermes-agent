"""``persistence.provider: sqlite-sessions`` while session files are not built: the same store as ``sqlite``, statement
for statement, whatever ``persistence.sessions.sources`` lists; and a store of the previous release under both names."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections import Counter
from contextlib import closing

import pytest

import persistence_assembly
from persistence.conversation.sessions import SessionQuery, SessionWindow
from persistence.conversation.usage import TokenCounts, UsageDelta
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

PROVIDERS = ("sqlite", "sqlite-sessions")
ADDED_TABLES = ("session_file_pass", "session_file_positions", "session_id_blocks")
SID = "turn-1"
TURN = (
    {"role": "user", "content": "list the files"},
    {"role": "assistant", "content": "", "tool_calls": [
        {"id": "call-1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
    {"role": "tool", "content": "a.txt", "tool_call_id": "call-1", "tool_name": "terminal"},
    {"role": "assistant", "content": "one file: a.txt"},
)


def _home(name: str, provider: str, sources: str = ""):
    home = profile_home(name)
    (home / "config.yaml").write_text(f"persistence:\n  provider: {provider}\n{sources}", encoding="utf-8")
    return home


def _db_files(home) -> list[str]:
    """Every SQLite database under the profile home, sidecars aside: a session file would be one more."""
    return sorted(str(path.relative_to(home)) for path in home.rglob("*.db"))


def _one_turn(store) -> list[str]:
    """A session's first turn as the agent writes it: the row, the prompt, four messages, the usage, then the reads."""
    seed_session(store, SID, "telegram", system_prompt="you are a test")
    seed_messages(store, SID, *TURN)
    store.usage.queue_usage(SID, UsageDelta(tokens=TokenCounts(input_tokens=7, output_tokens=3), api_call_count=1))
    assert store.usage.flush_usage()
    store.sessions.end(SID, "idle")
    return _read(store)


def _read(store) -> list:
    return [row.content for row in store.messages.read_transcript(SID)] + [store.sessions.get(SID).end_reason]


def _shape(sql: str) -> str:
    """A traced statement without its values: text and number literals differ between two runs, the SQL does not."""
    return re.sub(r"\s+", " ", re.sub(r"\b\d+(\.\d+)?\b", "?", re.sub(r"X?'(?:[^']|'')*'", "?", sql))).strip()


def _statements_of_one_turn(monkeypatch, provider: str) -> list[str]:
    """Every statement any connection runs while ``provider``'s store is made, written by one turn, read back by a
    reader and closed."""
    seen: list[str] = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    home = _home(f"turn-{provider}", provider)
    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", traced)
        with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home), eager=True) as store:
            written = _one_turn(store)
        with persistence_assembly.open_persistence_reader(home) as reader:
            assert _read(reader) == written
        persistence_assembly.close_all_stores()
    assert _db_files(home) == ["state.db"]
    return sorted(_shape(sql) for sql in seen)


def test_no_source_listed_runs_the_statements_of_sqlite_and_no_other(monkeypatch):
    plain = _statements_of_one_turn(monkeypatch, "sqlite")
    assert any(sql.startswith("INSERT INTO messages") for sql in plain) and len(plain) > 50
    # Under ``sqlite-sessions`` the open adds the home-file pieces to the new store, once; nothing else differs.
    extra = Counter(_statements_of_one_turn(monkeypatch, "sqlite-sessions"))
    extra.subtract(Counter(plain))
    assert not [sql for sql, count in extra.items() if count < 0]
    added = {sql for sql, count in extra.items() if count > 0}
    pieces = Counter(re.match("ALTER TABLE sessions ADD COLUMN file_state|CREATE TABLE IF NOT EXISTS session_|"
                              "CREATE TRIGGER session_file_guard_|", sql).group()
                     for sql in added if re.match("ALTER|CREATE", sql))
    # The column, the three tables and the triggers that keep a heated session's rows out of the store.
    assert pieces == {"ALTER TABLE sessions ADD COLUMN file_state": 1, "CREATE TABLE IF NOT EXISTS session_": 3,
                      "CREATE TRIGGER session_file_guard_": 11}
    # The rest is the look that they are missing, the one transaction, what ALTER TABLE reads inside SQLite, and the
    # check of a guard trigger, which SQLite traces under the text of the statement it checks: no write is new.
    assert not [sql for sql in added if re.match("(INSERT|UPDATE|DELETE|REPLACE|DROP)", sql) and sql not in plain]


@pytest.mark.parametrize("sources", ["", "  sessions: {}\n", "  sessions:\n    sources: []\n",
                                     "  sessions:\n    sources: [telegram, cron]\n"])
def test_the_source_list_changes_nothing_yet(sources):  # the open under this provider adds the three pieces, empty
    home = _home("listed", "sqlite-sessions", sources)
    assert persistence_assembly._provider_for_home(home) == "sqlite-sessions"
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        _one_turn(store)
    assert _db_files(home) == ["state.db"]
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT file_state FROM sessions").fetchall() == [(None,)]
        assert [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ADDED_TABLES] == [0, 0, 0]


def test_a_listed_source_is_said_once_to_have_no_effect_yet(caplog):
    home = _home("noticed", "sqlite-sessions", "  sessions:\n    sources: [telegram]\n")
    quiet = _home("quiet", "sqlite-sessions")
    with caplog.at_level(logging.INFO, logger="hermes_state"):
        for _ in range(3):
            persistence_assembly._provider_for_home(home)
            persistence_assembly._provider_for_home(quiet)
    said = [record.getMessage() for record in caplog.records if "persistence.sessions.sources" in record.getMessage()]
    assert len(said) == 1 and str(home) in said[0] and "not built yet" in said[0]


@pytest.mark.parametrize("sources", ["telegram", "[telegram, 7]", "{telegram: true}", "['']"])
def test_a_source_list_that_is_not_a_list_of_names_is_refused_by_its_key(sources):
    home = _home("refused", "sqlite-sessions", f"  sessions:\n    sources: {sources}\n")
    with pytest.raises(ValueError, match="persistence.sessions.sources"):
        persistence_assembly._provider_for_home(home)
    handle = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    with pytest.raises(ValueError, match="persistence.sessions.sources"):
        handle.ready()
    handle.close()
    assert not (home / "state.db").exists()
    # ``sqlite`` never reads the key: a profile that sets it by mistake keeps working as before.
    assert persistence_assembly._provider_for_home(_home("unread", "sqlite", f"  sessions:\n    sources: {sources}\n")) == "sqlite"


def test_a_turn_on_a_prepared_home_makes_no_session_file_and_opens_none(monkeypatch):
    """Only ``heat`` and ``fold`` touch a session file in this release: a turn under ``sqlite-sessions``, on a home
    that is prepared and holds another session's file, writes ``state.db`` and neither makes nor opens a file."""
    from persistence.sqlite.admin import session_file

    home = _home("prepared", "sqlite-sessions", "  sessions:\n    sources: [telegram]\n")
    scope = persistence_assembly.profile_scope(home=home)
    with persistence_assembly.open_persistence(scope) as store:
        seed_session(store, "hot", "telegram")
        seed_messages(store, "hot", TURN[0])
    admin = persistence_assembly.open_profile_repair(scope, read_only=False)
    assert admin.prepare_session_files() == 257 and admin.heat_session("hot").status == "heated"
    persistence_assembly.close_all_stores()
    hot = session_file.path_for(home, "hot")
    before, opened = hot.read_bytes(), []
    for name in ("create", "_connect"):
        monkeypatch.setattr(session_file, name, lambda *args, _name=name, **kwargs: opened.append(_name))
    with persistence_assembly.open_persistence(scope, eager=True) as store:
        written = _one_turn(store)
    with persistence_assembly.open_persistence_reader(home) as reader:
        assert _read(reader) == written
    persistence_assembly.close_all_stores()
    assert opened == [] and _db_files(home) == [str(hot.relative_to(home)), "state.db"] and hot.read_bytes() == before
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT id, file_state FROM sessions ORDER BY id").fetchall() == [("hot", "file"), (SID, None)]


@pytest.mark.parametrize("sessions, expected", [("", (False, 64)), ("    full_flush_each_tick: true\n    open_files_cap: 8\n", (True, 8))])
def test_the_session_file_settings_default_to_no_flush_and_64_files(sessions, expected):
    home = _home("settings", "sqlite-sessions", "  sessions:\n" + sessions if sessions else "")
    found = persistence_assembly.session_file_settings(home)
    assert (found.full_flush_each_tick, found.open_files_cap) == expected


@pytest.mark.parametrize("line, key", [("full_flush_each_tick: 'yes'", "full_flush_each_tick"), ("full_flush_each_tick: 1", "full_flush_each_tick"),
                                       ("open_files_cap: 0", "open_files_cap"), ("open_files_cap: true", "open_files_cap")])
def test_a_session_file_setting_of_the_wrong_kind_is_refused_by_its_key(line, key):
    with pytest.raises(ValueError, match=f"persistence.sessions.{key}"):
        persistence_assembly.session_file_settings(_home("bad-settings", "sqlite-sessions", f"  sessions:\n    {line}\n"))


# ── a store of the previous release ──


def _facts(home):
    """``(has file_state, the added tables there, schema version, session rows, message rows)`` of the store file."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(sessions)")]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
        return ("file_state" in columns, sorted(tables & set(ADDED_TABLES)),
                conn.execute("SELECT version FROM schema_version").fetchone()[0],
                conn.execute("SELECT id, source, message_count, end_reason FROM sessions").fetchall(),
                conn.execute("SELECT id, role, content FROM messages ORDER BY id").fetchall())


def _previous_release_store(provider: str):
    """A profile whose store is as the release before ``sqlite-sessions`` left it, and as the default provider still
    leaves it: no ``sessions.file_state``, no added table, no guard trigger. Under ``sqlite-sessions`` the open added
    them: they are taken out again."""
    home = _home(f"previous-{provider}", provider)
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        _one_turn(store)
    persistence_assembly.close_all_stores()
    assert _facts(home)[:2] == ((False, []) if provider == "sqlite" else (True, list(ADDED_TABLES)))
    if provider == "sqlite-sessions":
        with closing(sqlite3.connect(home / "state.db")) as conn:
            for (name,) in conn.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'session_file_guard%'").fetchall():
                conn.execute(f"DROP TRIGGER {name}")
            conn.execute("ALTER TABLE sessions DROP COLUMN file_state")
            for table in ADDED_TABLES:
                conn.execute(f"DROP TABLE {table}")
            conn.commit()
    return home


def _schema(home) -> list:
    with closing(sqlite3.connect(home / "state.db")) as conn:
        return conn.execute("SELECT type, name, sql FROM sqlite_schema ORDER BY type, name").fetchall()


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_read_only_open_of_a_previous_release_store_reads_it_and_leaves_it_alone(provider):
    home = _previous_release_store(provider)
    before = _facts(home)
    assert before[:2] == (False, [])
    with persistence_assembly.open_persistence_reader(home) as reader:
        assert _read(reader) == [message["content"] for message in TURN] + ["idle"]
        assert reader.sessions.list_row(SID) is not None
    assert _facts(home) == before


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_browse_of_a_previous_release_store_is_served_without_the_pieces(provider):
    """The dashboard's read-only browse (``check_drift``) of a store an older gateway still owns: the pieces no read
    needs are not drift (Prism 4314de36217e)."""
    home = _previous_release_store(provider)
    before = _facts(home)
    with persistence_assembly.open_persistence_reader(home, check_drift=True) as reader:
        reader.ready()
        assert _read(reader) == [message["content"] for message in TURN] + ["idle"]
        # The sidebar's listing: its column list comes from the schema too (Prism 2eb5b4cb6070).
        assert len(reader.sessions.list_sessions(SessionQuery(), SessionWindow(limit=10), compact_rows=True)) == 1
    assert persistence_assembly.open_store_admin(home / "state.db").schema_drift_reason() is None
    assert _facts(home) == before


@pytest.mark.parametrize("provider", PROVIDERS)
def test_every_read_the_dashboard_and_the_cli_make_is_served_from_a_previous_release_store(provider):
    """List, browse, search and export of a store an older gateway still owns, through the read-only door the
    dashboard uses. A column or table this release adds for itself must not be in any of these reads: the next one
    that is fails here (Prism 2eb5b4cb6070, the class of 4314de36217e)."""
    home = _previous_release_store(provider)
    before = _facts(home)
    window = SessionWindow(limit=10)
    with persistence_assembly.open_persistence_reader(home, check_drift=True) as reader:
        reader.ready()
        sessions = reader.sessions
        listed = [sessions.list_sessions(SessionQuery(), window, compact_rows=compact) for compact in (True, False)]
        assert [len(rows) for rows in listed] == [1, 1] and sessions.count_sessions() == 1
        assert sessions.list_row(SID) is not None and sessions.summary(SID, compact_rows=True) is not None
        assert len(sessions.search_sessions(window=window)) == 1 and sessions.previews_for([SID])
        assert sessions.get(SID) is not None and sessions.resolve_id(SID) == SID
        assert _read(reader) == [message["content"] for message in TURN] + ["idle"]
        assert len(sessions.search_by_id(SID)) == 1
        assert reader.search.search_messages(TURN[0]["content"])
        assert len(reader.maintenance.export_session(SID).messages) == len(TURN)
    assert _facts(home) == before


def test_fifty_turns_under_the_default_provider_run_no_statement_for_the_pieces_and_add_none(monkeypatch):
    """Operator ruling on t_6bd54766 (named risk A): a gateway under the default provider gets nothing of session
    files at its open or in a turn. Fifty turns with their reads, an edit and a delete on a store without the pieces:
    its schema is the same object for object, no statement names a piece, and nothing is made under ``sessions/``."""
    home = _previous_release_store("sqlite")
    before, seen, connect = _schema(home), [], sqlite3.connect

    def traced(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(seen.append)
        return conn

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", traced)
        with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home), eager=True) as store:
            for turn in range(50):
                sid = f"default-{turn}"
                seed_session(store, sid, "telegram", system_prompt="you are a test")
                ids = seed_messages(store, sid, *TURN)
                store.usage.queue_usage(sid, UsageDelta(tokens=TokenCounts(input_tokens=7, output_tokens=3), api_call_count=1))
                assert store.usage.flush_usage()
                assert [row.content for row in store.messages.read_transcript(sid)] == [message["content"] for message in TURN]
                assert store.sessions.list_sessions(SessionQuery(), SessionWindow(limit=5), compact_rows=True)
                assert store.sessions.set_title(sid, f"title {turn}")
                store.sessions.end(sid, "idle")
                if turn % 10 == 0:
                    assert store.sessions.delete(sid, media_root=str(home / "media")) == (sid,)
            assert ids and store.sessions.count_sessions() == 1 + 50 - 5
        persistence_assembly.close_all_stores()
    assert len(seen) > 2_000
    assert not [sql for sql in seen if re.search("file_state|session_file_positions|session_id_blocks", sql)]
    assert _schema(home) == before and _facts(home)[:2] == (False, [])
    assert _db_files(home) == ["state.db"] and not list((home / "sessions").glob("[0-9a-f][0-9a-f]"))


def test_a_writable_open_under_sqlite_sessions_adds_the_pieces_and_changes_no_row():
    provider = "sqlite-sessions"
    home = _previous_release_store(provider)
    before = _facts(home)
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        assert _read(store) == [message["content"] for message in TURN] + ["idle"]
        seed_session(store, "turn-2", "cli")
        seed_messages(store, "turn-2", TURN[0])
    persistence_assembly.close_all_stores()
    after = _facts(home)
    # The version is the previous release's own: that release opens the store again and ignores what it does not name.
    assert after[:3] == (True, list(ADDED_TABLES), before[2])
    assert after[3][0] == before[3][0] and after[4][:len(before[4])] == before[4] and len(after[4]) == len(before[4]) + 1
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT DISTINCT file_state FROM sessions").fetchall() == [(None,)]
