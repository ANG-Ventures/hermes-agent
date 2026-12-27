"""``persistence.provider: sqlite-sessions`` while session files are not built: the same store as ``sqlite``, statement
for statement and with the same schema, whatever ``persistence.sessions.sources`` lists."""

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


def _made(name: str, provider: str):
    """A profile home whose store ``provider`` made and one turn wrote."""
    home = _home(name, provider)
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        _one_turn(store)
    persistence_assembly.close_all_stores()
    return home


def _schema(home) -> list:
    """Every object of the store file as SQLite keeps it: type, name, table and the SQL text that made it."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        return conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()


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
    persistence_assembly.close_all_stores()
    assert _db_files(home) == ["state.db"]
    assert _schema(home) == _schema(_made("plain", "sqlite"))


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
