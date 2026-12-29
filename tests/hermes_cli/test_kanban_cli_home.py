"""Home and creator in the Kanban CLI's detail and list views."""
import argparse
import json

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
    assert "telegram:55/7" in line and "creator: origin-session" in line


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
