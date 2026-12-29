"""Home and creator in the Kanban CLI's detail and list views."""
import argparse
import json
import sqlite3
from contextlib import closing

import pytest

from hermes_cli import kanban as cli, kanban_db as kb
from tests.hermes_cli import test_kanban_card_home_columns as cards


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = cards.rec.isolate(tmp_path, monkeypatch)
    for var in cards.SESSION_ENV:
        monkeypatch.delenv(var, raising=False)
    cards.rec.switch(home, conversations="shadow", card_homes="shadow")
    kb.init_db()
    cid = cards.chat("room-42", "home-session")
    with kb.connect_closing() as conn:
        with kb.mutation_actor(session_ids=["origin-session"], profile="default"):
            moved = cards.card(conn, "home-session")
        with kb.mutation_actor(session_ids=["home-session"], profile="default"):
            own = cards.card(conn, "home-session", title="another card")
    return moved, own, cid


def run(capsys, *argv):
    parser = cli.build_parser(argparse.ArgumentParser().add_subparsers(dest="_top"))
    assert cli.kanban_command(parser.parse_args(["--board", "default", *argv])) == 0
    return capsys.readouterr().out


def test_before_backfill_uses_session_origin_and_creation_event(board, capsys):
    moved, _, _ = board
    with cards.open_persistence(cards.profile_scope()) as store:
        store.sessions.create(cards.NewSession(session_id="home-session", source="telegram",
                                               origin={"platform": "telegram", "chat_id": "55", "thread_id": "7"}))
    with kb.connect_closing() as conn:
        conn.execute("UPDATE tasks SET home_kind=NULL, home_conversation_id=NULL, creator_session_id=NULL, "
                     "creator_class=NULL WHERE id=?", (moved,))
        conn.commit()
    line = next(line for line in run(capsys, "list").splitlines() if moved in line)
    assert "telegram:55/7" not in line and "creator: origin-session" in line
    assert "telegram:55/7" in run(capsys, "show", moved)


@pytest.mark.parametrize("kind,profile", [(None, "other"), ("conversation", "default")])
def test_missing_conversation_uses_owning_profile(board, capsys, kind, profile):
    moved, _, _ = board
    scope = cards.profile_scope(profile)
    scope.profile_dir.mkdir(parents=True, exist_ok=True)
    if profile != "default":
        cards.rec.switch(scope.profile_dir, conversations="shadow")
    with cards.open_persistence(scope) as store:
        store.sessions.create(cards.NewSession(session_id="home-session", source="telegram",
                                               origin={"platform": "telegram", "chat_id": "55"}))
    with kb.connect_closing() as conn:
        conn.execute("UPDATE tasks SET home_kind=?, home_conversation_id=NULL", (kind,))
        conn.commit()
    assert "telegram:55" in run(capsys, "show", moved)
    assert all(row["home_chat"] is None for row in json.loads(run(capsys, "list", "--json")))


@pytest.mark.parametrize("nested", [True, False], ids=["nested-sandbox", "bad-provider"])
def test_legacy_profile_isolation(board, capsys, monkeypatch, nested):
    moved, _, _ = board
    root = kb.kanban_home()
    if nested:
        home = root / "cache" / "drill"
        home.mkdir(parents=True)
        monkeypatch.setattr(kb, "_LIVE_KANBAN_ROOT_MEMO", (root.resolve(),))
        monkeypatch.setenv("HERMES_HOME", str(home))
        assert kb.kanban_home() == home
        kb.init_db()
        with kb.connect_closing() as conn:
            moved = cards.card(conn, "home-session")
    else:
        bad = root / "profiles" / "broken"
        bad.mkdir(parents=True)
        (bad / "state.db").touch()
        (bad / "config.yaml").write_text("persistence:\n  provider: unknown\n")
        home = root / "profiles" / "other"
        home.mkdir()
    with cards.open_persistence(cards.profile_scope(home=home)) as store:
        store.sessions.create(cards.NewSession(session_id="home-session", source="telegram",
                                               origin={"platform": "telegram", "chat_id": "55"}))
    with kb.connect_closing() as conn:
        conn.execute("UPDATE tasks SET home_kind=NULL, home_conversation_id=NULL")
        conn.commit()
    assert json.loads(run(capsys, "show", moved, "--json"))["task"]["home_chat"] == "telegram:55"
    assert "telegram:55" not in run(capsys, "list")


def test_show_before_schema_upgrade(board, capsys):
    moved, _, _ = board
    cards.rec.switch(cards.profile_scope().profile_dir, card_homes="off")
    with cards.open_persistence(cards.profile_scope()) as store:
        store.sessions.create(cards.NewSession(session_id="home-session", source="telegram",
                                               origin={"platform": "telegram", "chat_id": "55"}))
    with kb.connect_closing() as conn:
        for name in cards.NEW_COLUMNS:
            conn.execute(f"ALTER TABLE tasks DROP COLUMN {name}")
        conn.commit()
    task = json.loads(run(capsys, "show", moved, "--json"))["task"]
    assert task["creator_session_id"] == "origin-session"
    assert task["home_chat"] == "telegram:55"
    assert "telegram:55" in run(capsys, "show", moved)
    with closing(sqlite3.connect(kb.kanban_db_path())) as conn:
        assert "home_kind" not in cards.rec.columns(conn, "tasks")


def test_addressless_record_is_not_a_chat(board, capsys):
    moved, _, cid = board
    cards.conversations.give_up_address(cid)
    assert json.loads(run(capsys, "show", moved, "--json"))["task"]["home_chat"] is None
    assert "[home: discord:" not in run(capsys, "list")


def test_list_batches_distinct_chats_and_tolerates_purge(board, capsys, monkeypatch):
    moved, own, _ = board
    cards.chat("room-43", "second-session")
    with kb.connect_closing() as conn:
        second = cards.card(conn, "second-session")
    original = kb.card_home_fields

    def after_purge(conn, tasks):
        # Simulate a stale task snapshot without deleting its event history.
        from dataclasses import replace
        stale = replace(next(t for t in tasks if t.id == own), id="t_ffffffff")
        tasks.append(stale)
        return original(conn, tasks)

    monkeypatch.setattr(kb, "card_home_fields", after_purge)
    monkeypatch.setattr(cards.conversations, "get", lambda cid: pytest.fail("per-card lookup"))
    rows = {t["id"]: t["home_chat"] for t in json.loads(run(capsys, "list", "--json"))}
    assert rows[moved] == "discord:room-42"
    assert rows[second] == "discord:room-43"
    assert rows["t_ffffffff"] is None


def test_show_home_and_distinct_creator(board, capsys):
    moved, own, _ = board
    out = run(capsys, "show", moved)
    assert "discord:room-42" in out
    assert "creator" in out and "origin-session" in out
    assert "creator:" not in run(capsys, "show", own)


@pytest.mark.parametrize("caller", [None, "home-session", "foreign"])
def test_list_home_and_distinct_creator(board, capsys, monkeypatch, caller):
    moved, own, _ = board
    monkeypatch.setattr(cli, "_caller_session_id", lambda: caller)
    out = run(capsys, "list")
    for tid in (moved, own):
        line = next(line for line in out.splitlines() if tid in line)
        assert "discord:room-42" in line
        assert ("creator" in line) == (tid == moved)
        assert ("origin-session" in line) == (tid == moved)


def test_json_adds_home_without_replacing_session_or_ownership(board, capsys, monkeypatch):
    moved, _, cid = board
    monkeypatch.setattr(cli, "_caller_session_id", lambda: None)
    detail = json.loads(run(capsys, "show", moved, "--json"))
    assert detail["home"] == "other (home-session)"
    listing = json.loads(run(capsys, "list", "--json"))
    for row in (detail["task"], next(t for t in listing if t["id"] == moved)):
        assert row["session_id"] == "home-session"
        assert row["home_conversation_id"] == cid
        assert row["home_chat"] == "discord:room-42"
        assert row["creator_session_id"] == "origin-session"

def test_list_never_searches_profiles_and_show_bounds_a_stalled_reader(board, capsys, monkeypatch):
    from threading import Event
    import persistence_assembly

    moved, _, _ = board
    with cards.open_persistence(cards.profile_scope()) as store:
        store.sessions.create(cards.NewSession(session_id="home-session", source="cli"))
    with kb.connect_closing() as conn:
        conn.execute("UPDATE tasks SET home_kind=NULL, home_conversation_id=NULL")
        conn.commit()
    entered, release, expired = Event(), Event(), Event()

    def stalled(*args, **kwargs):
        entered.set()
        if not release.wait(5):
            expired.set()
        raise OSError("unavailable")

    monkeypatch.setattr(persistence_assembly, "open_persistence_reader", stalled)
    try:
        assert json.loads(run(capsys, "list", "--json"))[0]["home_chat"] is None
        assert not entered.is_set()
        assert json.loads(run(capsys, "show", moved, "--json"))["task"]["home_chat"] is None
        assert entered.is_set() and not expired.is_set()
    finally:
        release.set()
