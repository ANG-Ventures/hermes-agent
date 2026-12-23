"""Fork: the dashboard search's title lane over the store (moved from TestSearchSessionsByTitle in
tests/test_hermes_state_core.py when upstream deleted SessionDB)."""

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store.sessions import create_session
from persistence.sqlite.conversation._store.title_search import search_session_ids_by_title as search
from persistence.sqlite.conversation._store.titles import set_session_title


@pytest.fixture
def db(tmp_path):
    holder = StoreHolder(tmp_path / "state.db")
    yield holder
    holder.close()


def _titled(db, session_id, title, source="cli", **kw):
    create_session(db, session_id, source, **kw)
    set_session_title(db, session_id, title)


def _discord(db, session_id, display_name):
    create_session(db, session_id, "discord", display_name=display_name)


def test_channel_and_thread_names_match_per_token(db):
    _discord(db, "s1", "Daemonarchy / #voice-assitant / Desktop App")
    _titled(db, "s2", "Unrelated work")
    assert search(db, "voice") == ["s1"]
    assert search(db, "desktop app") == ["s1"]


def test_empty_query_untitled_and_nonmatching_return_nothing(db):
    create_session(db, "untitled", "cli")
    _titled(db, "s2", "Something else entirely")
    assert search(db, "") == search(db, "   ") == search(db, "needle") == []


def test_like_wildcards_are_escaped(db):
    _titled(db, "s1", "100% coverage plan")
    _titled(db, "s2", "1000 things")
    assert search(db, "100%") == ["s1"]


def test_platform_token_matches_and_boosts(db):
    _discord(db, "dc", "Daemonarchy / #general")
    _titled(db, "tg", "General chatter", source="telegram")
    assert search(db, "discord") == ["dc"]
    assert search(db, "general discord") == ["dc", "tg"]


def test_ranking_exact_prefix_substring_then_channel(db):
    _discord(db, "chan", "Daemonarchy / #deploy-notes")
    _titled(db, "sub", "About deploy stuff")
    _titled(db, "pre", "Deploy pipeline")
    _titled(db, "exact", "Deploy")
    assert search(db, "deploy") == ["exact", "pre", "sub", "chan"]
    assert search(db, "DEPLOY", limit=2) == ["exact", "pre"]


def test_subagent_children_are_hidden_and_archived_rows_are_optional(db):
    _titled(db, "parent", "Visible needle session")
    _titled(db, "child", "Hidden needle child", source="subagent", parent_session_id="parent")
    _titled(db, "old", "Old needle session")
    db._conn.execute("UPDATE sessions SET archived = 1 WHERE id = 'old'")
    db._conn.commit()
    assert set(search(db, "needle")) == {"parent", "old"}
    assert search(db, "needle", include_archived=False) == ["parent"]
