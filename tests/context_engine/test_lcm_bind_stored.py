"""``hermes lcm bind-stored`` binds, outside a turn, the sessions a resume leaves on text (t_7597abfa).

Each test has a real ``state.db`` with the live list and an ``lcm.db`` whose rows are from before the ids.
"""
import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

import pytest

from persistence.conversation.messages import ConversationRequest, NewMessage
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import bind_stored, cli, host_uid
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.engine import LCMEngine
from session_rules.turns import MESSAGE_UID

TEXT_MATCHERS = ("_reconcile_ingest_cursor_from_store", "_find_reconciled_cursor_for_store_tail",
                 "_tool_call_anchored_replay_cursor", "_compacted_replay_stored_tail_overlap",
                 "_rebind_replay_stored_window_overlap", "_compute_store_id_map_for_messages")


def row(uid, content, role="user", **extra):
    return {"role": role, "content": content, MESSAGE_UID: uid, **extra}


def called(n):
    """A tool call and its result, which anchor the text matcher."""
    call = [{"id": f"c{n}", "type": "function", "function": {"name": "t", "arguments": "{}"}}]
    return [row(f"a{n}", "", "assistant", tool_calls=call), row(f"t{n}", f"result {n}", "tool", tool_call_id=f"c{n}")]


def turns(n):
    return [row(f"u{i}", f"text {i}", "assistant" if i % 2 else "user") for i in range(n)]


class Home:
    def __init__(self, path: Path):
        self.path = path

    def session(self, sid, live, stored=None):
        """A session whose host rows are ``live`` and whose stored rows, ``stored`` or as a resume sent them, have no
        ids."""
        with open_persistence(profile_scope(home=self.path), eager=True) as state:
            state.sessions.create(NewSession(session_id=sid, source="cli"))
            for message in live:
                state.messages.append(sid, NewMessage.from_live(message))
        rows = self.live(sid) if stored is None else stored
        self.resume(sid, [{k: v for k, v in m.items() if k not in (MESSAGE_UID, "_absorbed_message_uids")}
                          for m in rows], "content")

    def live(self, sid):
        with open_persistence(profile_scope(home=self.path)) as state:
            return [m.as_openai_message() for m in state.messages.read_conversation(
                sid, ConversationRequest(repair_alternation=True))]

    def resume(self, sid, messages, mode="uid"):
        engine = LCMEngine(config=LCMConfig(database_path=str(self.path / "lcm.db"), replay_identity=mode),
                           hermes_home=str(self.path))
        engine.update_model(model="m", context_length=200_000)
        engine.on_session_start(sid, platform="cli", context_length=200_000)
        engine.ingest([dict(m) for m in messages])
        engine.shutdown()

    def bind(self, **kwargs):
        config = LCMConfig(database_path=str(self.path / "lcm.db"))
        return {one.session: (one.why, one.rows, one.bound, one.unproven, one.new)
                for one in bind_stored.bind_stored(self.path, config=config, **kwargs)}

    def query(self, sql, *args):
        with sqlite3.connect(self.path / "lcm.db") as conn:
            return conn.execute(sql, args).fetchall()

    def ids(self, sid):
        return self.query("SELECT host_uid, host_absorbed_uids FROM messages WHERE session_id = ? ORDER BY store_id", sid)

    def content(self):
        """A digest of every table's rows."""
        with sqlite3.connect(self.path / "lcm.db") as conn:
            return hashlib.sha256("\n".join(conn.iterdump()).encode()).hexdigest()


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path)


@pytest.fixture
def small_cap(monkeypatch):
    monkeypatch.setattr(host_uid, "_BIND_ROWS", 5)


def no_text(monkeypatch):
    def compared(*_, **__):
        raise AssertionError("text was compared")

    for name in TEXT_MATCHERS:
        monkeypatch.setattr(LCMEngine, name, compared)


def test_a_session_above_the_cap_is_bound_offline_and_its_resume_searches_nothing(home, small_cap, monkeypatch):
    live = turns(12)
    home.session("s", live)
    home.resume("s", live)
    assert home.ids("s") == [(None, None)] * 12, "a resume leaves it out"
    before = home.content()
    assert home.bind() == {"s": ("long", 12, 12, 0, 0)}
    assert home.content() == before, "a dry run writes nothing"
    assert home.bind(apply=True) == {"s": ("long", 12, 12, 0, 0)}
    assert home.ids("s") == [(m[MESSAGE_UID], None) for m in live]
    assert home.bind(apply=True) == {}, "nothing is left to bind"
    no_text(monkeypatch)
    home.resume("s", [*home.live("s"), row("n1", "text 3")])
    assert [uid for uid, _ in home.ids("s")] == [*(m[MESSAGE_UID] for m in live), "n1"]


def test_a_session_that_begins_with_a_merged_row_is_bound_offline(home, monkeypatch):
    """The host joins the two user rows on every load. The stored copy gets both ids."""
    home.session("s", [row("a", "one"), row("b", "two"), row("c", "answer", "assistant")])
    live = home.live("s")
    assert [host_uid.uids_of(m) for m in live] == [("a", "b"), ("c",)]
    home.resume("s", live)
    assert home.ids("s") == [(None, None), ("c", None)]
    assert home.bind(apply=True) == {"s": ("merged", 2, 1, 0, 0)}
    assert home.ids("s") == [("a", '["b"]'), ("c", None)]
    no_text(monkeypatch)
    home.resume("s", [*live, row("n1", "new")])
    assert [uid for uid, _ in home.ids("s")] == ["a", "c", "n1"]


def test_the_undo_takes_the_merged_ids_too(home):
    home.session("s", [row("a", "one"), row("b", "two"), row("c", "answer", "assistant")])
    home.bind(apply=True)
    with sqlite3.connect(home.path / "lcm.db") as conn:
        conn.executescript(host_uid.bind.__doc__.split("undone:")[1])
    assert home.ids("s") == [(None, None)] * 2


def test_a_row_with_two_possible_answers_is_reported_and_stays_unbound(home, small_cap):
    """The store holds "ok" twice and the host once: either could be the row."""
    live = [row("q", "question"), *called(1), row("ok", "ok"), *called(2)]
    home.session("s", live, [*live[:4], *live[3:]])
    assert home.bind(apply=True) == {"s": ("long", 7, 5, 1, 0)}
    assert [uid for uid, _ in home.ids("s")] == ["q", "a1", "t1", None, None, "a2", "t2"]


def test_a_live_row_the_store_does_not_have_is_new(home, small_cap):
    live = [*turns(8), row("n1", "not stored")]
    home.session("s", live, live[:8])
    assert home.bind() == {"s": ("long", 8, 8, 0, 1)}


def test_a_new_row_is_counted_when_the_ids_alone_decide(home):
    """The unbound row is older than the last known one, so the resume compares no text. It still stores the new row."""
    live = [row("b", "answer", "assistant"), row("c", "not stored")]
    home.session("s", live, [row("x", "old"), live[0]])
    with sqlite3.connect(home.path / "lcm.db") as conn:
        conn.execute("UPDATE messages SET host_uid = 'b' WHERE content = 'answer'")
    assert home.bind(every=True) == {"s": ("resume", 2, 0, 0, 1)}
    home.resume("s", home.live("s"))
    assert home.ids("s") == [(None, None), ("b", None), ("c", None)]


@pytest.mark.parametrize("merged", ['["b"]', '["x"]'])
def test_a_stored_row_that_has_only_merged_ids_is_unproven_and_left_alone(home, merged):
    """Its ids may contradict the live row's, and the undo would clear them."""
    home.session("s", [row("a", "one"), row("b", "two"), row("c", "answer", "assistant")])
    with sqlite3.connect(home.path / "lcm.db") as conn:
        conn.execute("UPDATE messages SET host_absorbed_uids = ? WHERE role = 'user'", (merged,))
    assert home.bind() == home.bind(apply=True) == {"s": ("merged", 2, 1, 1, 0)}
    assert home.ids("s") == [(None, merged), ("c", None)]


def test_a_session_a_resume_binds_is_left_to_it_unless_it_is_named(home):
    home.session("s", turns(4))
    home.session("other", turns(4))
    assert home.bind(apply=True) == {}
    assert home.bind(session_id="s", apply=True) == {"s": ("resume", 4, 4, 0, 0)}
    assert home.ids("other") == [(None, None)] * 4
    assert home.bind(every=True, apply=True) == {"other": ("resume", 4, 4, 0, 0)}


def test_the_command(home, monkeypatch, capsys):
    """``hermes lcm`` exists where ``context.engine`` names the engine."""
    from hermes_cli import main
    home.session("s", turns(4))
    (home.path / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home.path))
    monkeypatch.setattr(sys, "argv", ["hermes", "lcm", "bind-stored", "--session", "s", "--apply"])
    parser, _ = main._build_cli_parser()
    args = parser.parse_args(sys.argv[1:])
    assert args.func(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == ["session\twhy\trows\tbound\tunproven\tnew", "s\tresume\t4\t4\t0\t0", "1 sessions\t\t4\t4\t0\t0"]
    assert [uid for uid, _ in home.ids("s")] == ["u0", "u1", "u2", "u3"]


def test_an_empty_session_id_is_refused(capsys):
    """``--session "$UNSET" --apply`` must not write to every session."""
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    with pytest.raises(SystemExit):
        parser.parse_args(["bind-stored", "--session", "", "--apply"])
    assert "the session id is empty" in capsys.readouterr().err


def test_an_engine_whose_cli_fails_leaves_the_other_commands(home, monkeypatch):
    from plugins import context_engine
    (home.path / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home.path))
    assert [one["name"] for one in context_engine.discover_engine_cli_commands()] == ["lcm"]
    monkeypatch.setitem(sys.modules, "plugins.context_engine.lcm.cli", None)
    assert context_engine.discover_engine_cli_commands() == []
