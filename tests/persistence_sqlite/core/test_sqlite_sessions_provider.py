"""``persistence.provider: sqlite-sessions`` while session files are not built: the same store as ``sqlite``, statement
for statement, whatever ``persistence.sessions.sources`` lists; and a store of the previous release under both names."""

from __future__ import annotations

import logging
import re
import sqlite3
from contextlib import closing

import pytest

import persistence_assembly
from persistence.conversation.usage import TokenCounts, UsageDelta
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

PROVIDERS = ("sqlite", "sqlite-sessions")
ADDED_TABLES = ("session_file_positions", "session_id_blocks")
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
    assert _statements_of_one_turn(monkeypatch, "sqlite-sessions") == plain


@pytest.mark.parametrize("sources", ["", "  sessions: {}\n", "  sessions:\n    sources: []\n",
                                     "  sessions:\n    sources: [telegram, cron]\n"])
def test_the_source_list_changes_nothing_yet(sources):
    home = _home("listed", "sqlite-sessions", sources)
    assert persistence_assembly._provider_for_home(home) == "sqlite-sessions"
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        _one_turn(store)
    assert _db_files(home) == ["state.db"]
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT file_state FROM sessions").fetchall() == [(None,)]
        assert [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in ADDED_TABLES] == [0, 0]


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


# ── a store of the previous release ──


def _previous_release_store(provider: str):
    """A profile whose store is as the release before ``sqlite-sessions`` left it: no ``sessions.file_state``, neither
    table, the same schema version (that release and this one stamp the same number)."""
    home = _home(f"previous-{provider}", provider)
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        _one_turn(store)
    persistence_assembly.close_all_stores()
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("ALTER TABLE sessions DROP COLUMN file_state")
        for table in ADDED_TABLES:
            conn.execute(f"DROP TABLE {table}")
        conn.commit()
    return home


def _facts(home):
    """``(has file_state, the added tables there, schema version, session rows, message rows)`` of the store file."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(sessions)")]
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
        return ("file_state" in columns, sorted(tables & set(ADDED_TABLES)),
                conn.execute("SELECT version FROM schema_version").fetchone()[0],
                conn.execute("SELECT id, source, message_count, end_reason FROM sessions").fetchall(),
                conn.execute("SELECT id, role, content FROM messages ORDER BY id").fetchall())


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
def test_a_writable_open_of_a_previous_release_store_adds_the_pieces_and_changes_no_row(provider):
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
