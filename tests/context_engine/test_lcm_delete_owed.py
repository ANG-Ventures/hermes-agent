"""A chat delete and ``lcm-archive.db``, and what a delete still owes when a store was busy or its process died (t_5b429613).

A weekly fleet job moves the messages of idle chats from ``lcm.db`` to ``lcm-archive.db``, zlib-compressed."""
import json
import logging
import sqlite3
import zlib
from contextlib import closing
from types import SimpleNamespace

import pytest

import session_retention
from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import moved_rows
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryDAG, SummaryNode
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.externalize import externalize_ingest_payload
from plugins.context_engine.lcm.tools import lcm_expand
from tests.fixtures.storage_holder import raw_holder
from hermes_cli import sessions_cmd
from hermes_constants import get_hermes_home

PACKED = ("content", "search_content", "tool_calls")


class Chats:
    def __init__(self, store, engine):
        self.store, self.engine, self.home = store, engine, get_hermes_home()

    def say(self, session_id, *texts):
        if self.store.sessions.get(session_id) is None:
            self.store.sessions.create(NewSession(session_id=session_id, source="cli"))
        return [self.engine._store.append(session_id, {"role": "user", "content": text}, source="cli") for text in texts]

    def summarize(self, session_id, text, source_ids, source_type="messages"):
        return self.engine._dag.add_node(SummaryNode(
            session_id=session_id, depth=int(source_type == "nodes"), summary=text, source_ids=source_ids,
            source_type=source_type, created_at=1.0))

    def move(self, session_id):
        """What ``lcm-archive-retention.py`` does with an idle chat."""
        with closing(sqlite3.connect(self.home / "lcm.db")) as lcm, \
                closing(sqlite3.connect(self.home / "lcm-archive.db")) as archive:
            columns = [row[1] for row in lcm.execute("PRAGMA table_info(messages)")]
            archive.execute("CREATE TABLE IF NOT EXISTS archived_messages(" + ", ".join(
                name + (" INTEGER PRIMARY KEY" if name == "store_id" else "") for name in columns) + ", zcols TEXT)")
            archive.execute("CREATE INDEX IF NOT EXISTS idx_arc_session ON archived_messages(session_id, store_id)")
            for row in lcm.execute("SELECT * FROM messages WHERE session_id = ?", (session_id,)).fetchall():
                packed = [zlib.compress(value.encode()) if name in PACKED and isinstance(value, str) else value
                          for name, value in zip(columns, row)]
                archive.execute(f"INSERT INTO archived_messages VALUES ({','.join('?' * len(packed))}, ?)",
                                (*packed, ",".join(PACKED)))
            archive.commit()
            lcm.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
            lcm.commit()

    def moved(self):
        """``{session id: what its rows in lcm-archive.db say, unpacked}``"""
        said = {}
        with closing(sqlite3.connect(self.home / "lcm-archive.db")) as archive:
            for session_id, content in archive.execute("SELECT session_id, content FROM archived_messages"):
                said.setdefault(session_id, []).append(zlib.decompress(content).decode())
        return said

    def rows(self, session_id):
        return self.engine._store.connection.execute(
            "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)).fetchone()[0]

    def summaries(self):
        return {row[0] for row in self.engine._store.connection.execute("SELECT summary FROM summary_nodes")}


@pytest.fixture
def chats():
    (get_hermes_home() / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(get_hermes_home()))
    with open_persistence(profile_scope()) as store:
        yield Chats(store, engine)
    engine.shutdown()


def test_a_summary_over_a_living_chats_moved_messages_stays_and_still_expands(chats):
    """``/new`` hands the living chat's summary to a new chat, which summarizes both together and is then deleted."""
    carried = chats.summarize("gone", "of kept", chats.say("kept", "the heron"))
    own = chats.summarize("gone", "of gone", chats.say("gone", "the walrus"))
    both = chats.summarize("gone", "of both", [carried, own], "nodes")
    chats.move("kept")

    assert sessions_cmd._delete(chats.store, "gone")

    assert chats.summaries() == {"of kept", "of both"}
    chats.engine.on_session_start("gone", platform="cli", context_length=200_000)
    answer = lcm_expand({"node_id": both}, engine=chats.engine)
    assert "of kept" in answer and "of gone" not in answer


def test_a_summary_over_a_living_chats_summary_stays(chats):
    """Its messages are nowhere, so only the summary itself says whose it is."""
    of_kept = chats.summarize("kept", "of kept", [987654])
    chats.summarize("gone", "of both", [of_kept, chats.summarize("gone", "of gone", chats.say("gone", "x"))], "nodes")
    assert sessions_cmd._delete(chats.store, "gone")
    assert chats.summaries() == {"of kept", "of both"}


def test_a_shared_summary_written_while_the_delete_waited_for_the_lock_stays(chats, monkeypatch):
    kept, gone = chats.say("kept", "the heron"), chats.say("gone", "the walrus")
    chats.summarize("gone", "of gone", gone)
    stage, staged = SummaryDAG.stage_delete_session_scope, []

    def then_a_summary(conn, session_ids, **how):
        stage(conn, session_ids, **how)
        if not staged:
            chats.summarize("gone", "of both", gone + kept)  # another connection: unseen until this read ends
        staged.append(session_ids)
    monkeypatch.setattr(SummaryDAG, "stage_delete_session_scope", staticmethod(then_a_summary))
    assert sessions_cmd._delete(chats.store, "gone")
    assert chats.summaries() == {"of both"}


def test_a_summary_of_the_deleted_chats_alone_goes_also_when_its_messages_were_moved(chats):
    leaf = chats.summarize("gone", "of gone", chats.say("gone", "the walrus"))
    chats.summarize("gone", "over of gone", [leaf], "nodes")
    chats.move("gone")
    assert sessions_cmd._delete(chats.store, "gone")
    assert chats.summaries() == set()


@pytest.mark.parametrize("missing", ["messages", "nodes"])
def test_a_summary_whose_sources_are_nowhere_stays_and_the_log_says_so(chats, caplog, missing):
    caplog.set_level(logging.INFO, logger="plugins.context_engine.lcm")
    chats.summarize("gone", "the walrus overview", [987654], missing)
    assert sessions_cmd._delete(chats.store, "gone") is False  # no such chat in state.db: nothing is touched
    chats.say("gone", "hello")
    assert sessions_cmd._delete(chats.store, "gone")
    assert chats.summaries() == {"the walrus overview"}
    said = [record.getMessage() for record in caplog.records if "is in neither" in record.getMessage()]
    assert len(said) == 1 and "keeps 1 summary node(s)" in said[0] and "walrus" not in caplog.text


def test_a_delete_takes_the_chats_moved_messages_and_no_others(chats):
    kept = chats.summarize("kept", "of kept", chats.say("kept", "the heron", "a second heron"))
    chats.summarize("gone", "of gone", chats.say("gone", *(f"the walrus {n}" for n in range(60))))
    for session_id in ("kept", "gone"):
        chats.move(session_id)
    chats.say("gone", "the walrus came back")
    assert "walrus" in str(chats.moved())

    assert sessions_cmd._delete(chats.store, "gone")

    assert chats.moved() == {"kept": ["the heron", "a second heron"]} and chats.rows("gone") == 0
    assert chats.summaries() == {"of kept"} and not chats.store.maintenance.context_forget_due()
    chats.engine.on_session_start("kept", platform="cli", context_length=200_000)
    assert "error" not in json.loads(lcm_expand({"node_id": kept}, engine=chats.engine))


@pytest.mark.parametrize("busy", ["lcm.db", "lcm-archive.db"])
def test_a_store_that_was_busy_is_cleared_by_a_later_tick(chats, busy):
    chats.say("gone", "the walrus")
    chats.move("gone")
    chats.say("gone", "the walrus came back")
    with closing(sqlite3.connect(chats.home / busy, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert sessions_cmd._delete(chats.store, "gone")
        for _ in range(3):
            housekeeping_settled_results()
        assert "gone" in chats.moved() and chats.rows("gone") == (1 if busy == "lcm.db" else 0)
        other.execute("ROLLBACK")
    housekeeping_settled_results()
    assert chats.moved() == {} and chats.rows("gone") == 0


@pytest.mark.parametrize("retry", ["the gateway's tick", "another delete"])
def test_a_delete_whose_process_died_is_finished_by_the_next(chats, retry):
    chats.say("gone", "the walrus")
    chats.move("gone")
    chats.say("gone", "the walrus came back")
    chats.say("other", "x")
    assert chats.store.sessions.delete("gone", media_root=str(chats.home / "media"))  # and no cleanup after it
    assert chats.rows("gone") == 1
    if retry == "another delete":
        assert sessions_cmd._delete(chats.store, "other")
    else:
        housekeeping_settled_results()
    assert chats.moved() == {} and chats.rows("gone") == 0


def test_a_very_long_chat_leaves_in_short_writes_and_the_tick_goes_on(chats, monkeypatch):
    chats.say("gone", *(f"the walrus {n}" for n in range(60)))
    chats.move("gone")
    with moved_rows.moved_rows(chats.home / "lcm.db") as moved:
        monkeypatch.setattr(moved_rows, "STEP_S", 0)  # one batch of rows in each write
        assert not moved.forget(["gone"], 0, set)
    assert len(chats.moved()["gone"]) == 60 - moved_rows._STEP_ROWS
    monkeypatch.setattr(session_retention, "CONTEXT_FORGET_BUDGET_S", 0)
    assert sessions_cmd._delete(chats.store, "gone")
    assert len(chats.moved()["gone"]) == 60 - 2 * moved_rows._STEP_ROWS
    assert set(chats.store.maintenance.context_forget_due()) == {"gone"}
    housekeeping_settled_results()
    assert chats.moved() == {} and not chats.store.maintenance.context_forget_due()


def test_a_chat_moved_by_the_weekly_job_and_not_deleted_keeps_everything(chats):
    chats.summarize("kept", "of kept", chats.say("kept", "the heron"))
    chats.say("gone", "x")
    chats.move("kept")
    chats.store.sessions.set_archived("kept", True)
    assert sessions_cmd._delete(chats.store, "gone")
    session_retention.after_sessions_removed(chats.store, chats.home, ["kept"], reason="prune")
    housekeeping_settled_results()
    assert chats.moved() == {"kept": ["the heron"]} and chats.summaries() == {"of kept"}


def _come_back(chats, session_id):
    """A save by an agent still open on the deleted chat can bring its session back."""
    raw_holder(chats.store)._execute_write(lambda conn: conn.execute(
        "INSERT INTO sessions(id, source, started_at) VALUES(?, 'cli', 1)", (session_id,)))


def test_what_a_chat_stores_after_it_came_back_during_the_retry_stays(chats, monkeypatch):
    config = LCMConfig(large_output_externalization_enabled=True, large_output_externalization_threshold_chars=10)
    chats.summarize("gone", "of both", chats.say("back", "the walrus") + chats.say("gone", "the walrus"))
    chats.move("back")
    for session_id in ("back", "gone"):
        chats.store.sessions.delete(session_id, media_root=str(chats.home / "media"))
    begin, pasted = SummaryDAG.begin_delete, []

    def after_it_came_back(conn, session_ids, **how):
        _come_back(chats, "back")
        chats.summarize("back", "of back", chats.say("back", "the new heron"))
        pasted.append(externalize_ingest_payload("the heron paste", session_id="back", config=config,
                                                 hermes_home=str(chats.home))["path"])
        begin(conn, session_ids, **how)
    monkeypatch.setattr(SummaryDAG, "begin_delete", staticmethod(after_it_came_back))
    housekeeping_settled_results()
    assert "the new heron" in [row[0] for row in chats.engine._store.connection.execute("SELECT content FROM messages")]
    assert chats.summaries() == {"of back", "of both"} and pasted[0].exists() and chats.rows("gone") == 0


def test_a_chat_that_comes_back_between_two_archive_writes_keeps_the_rest(chats, monkeypatch):
    chats.say("back", *(f"the walrus {n}" for n in range(60)))
    chats.move("back")
    chats.store.sessions.delete("back", media_root=str(chats.home / "media"))
    monkeypatch.setattr(moved_rows, "STEP_S", 0)  # one batch of rows in each write
    write, writes = moved_rows._delete_for_a_moment, []

    def then_it_comes_back(*how):
        writes.append(write(*how))
        if len(writes) == 1:
            _come_back(chats, "back")
        return writes[-1]
    monkeypatch.setattr(moved_rows, "_delete_for_a_moment", then_it_comes_back)
    housekeeping_settled_results()
    assert len(chats.moved()["back"]) == 60 - moved_rows._STEP_ROWS
    assert not chats.store.maintenance.context_forget_due()


def test_a_delete_is_still_owed_after_the_profile_switched_to_another_engine(chats):
    chats.say("gone", "the walrus")
    chats.store.sessions.delete("gone", media_root=str(chats.home / "media"))
    (chats.home / "config.yaml").write_text("context:\n  engine: compressor\n", encoding="utf-8")
    housekeeping_settled_results()
    assert chats.rows("gone") == 0 and not chats.store.maintenance.context_forget_due()


def test_the_archive_of_another_store_in_the_folder_is_not_touched(chats, monkeypatch):
    """``LCM_DATABASE_PATH`` can name a file beside another profile's ``lcm.db``, which can have a chat of the same id."""
    chats.say("same-id", "the heron")
    chats.move("same-id")
    monkeypatch.setenv("LCM_DATABASE_PATH", str(chats.home / "b.db"))
    own = LCMEngine(config=LCMConfig.from_env(), hermes_home=str(chats.home))
    own._store.append("same-id", {"role": "user", "content": "the walrus"}, source="cli")
    assert sessions_cmd._delete(chats.store, "same-id")
    assert own._store.connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    own.shutdown()
    assert chats.moved() == {"same-id": ["the heron"]}


@pytest.mark.parametrize("typed", ["20261230_gone", "20261230_g"])
def test_the_same_delete_command_again_goes_on_with_a_busy_store(chats, capsys, typed):
    chats.say("20261230_gone", "the walrus")
    chats.move("20261230_gone")
    command = SimpleNamespace(session_id=typed, yes=True)
    with closing(sqlite3.connect(chats.home / "lcm-archive.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert not sessions_cmd._cmd_delete(command, persistence=chats.store)
        assert "still in the context engine's store" in capsys.readouterr().out and chats.moved()
        other.execute("ROLLBACK")
    assert not sessions_cmd._cmd_delete(command, persistence=chats.store)
    assert capsys.readouterr().out == "Session '20261230_gone' is already deleted.\n" and chats.moved() == {}
    assert sessions_cmd._cmd_delete(command, persistence=chats.store) == 1
    assert "No session" in capsys.readouterr().out


def test_the_full_id_of_a_deleted_chat_never_means_a_living_chat_it_is_the_start_of(chats, capsys):
    chats.say("20261230_a", "the walrus")
    chats.say("20261230_ab", "the heron")
    chats.store.sessions.delete("20261230_a", media_root=str(chats.home / "media"))
    assert not sessions_cmd._cmd_delete(SimpleNamespace(session_id="20261230_a", yes=True), persistence=chats.store)
    assert capsys.readouterr().out == "Session '20261230_a' is already deleted.\n"
    assert chats.rows("20261230_a") == 0 and chats.rows("20261230_ab") == 1
    assert chats.store.sessions.get("20261230_ab") is not None


def test_a_failed_look_at_what_is_owed_does_not_stop_the_index_pass(chats, monkeypatch):
    chats.say("gone", "the walrus")
    chats.store.sessions.delete("gone", media_root=str(chats.home / "media"))
    monkeypatch.setattr(type(chats.store.maintenance), "context_forget_due",
                        lambda _self: (_ for _ in ()).throw(RuntimeError("database is locked")))
    assert session_retention.finish_deletes(chats.store)


def test_a_chat_that_exists_again_is_not_cleared_by_the_tick(chats):
    chats.say("back", "the walrus")
    chats.store.sessions.delete("back", media_root=str(chats.home / "media"))
    _come_back(chats, "back")
    housekeeping_settled_results()
    assert chats.rows("back") == 1 and not chats.store.maintenance.context_forget_due()
