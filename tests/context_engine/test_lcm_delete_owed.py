"""A chat delete and ``lcm-archive.db``, and what a delete still owes when a store was busy or its process died (t_5b429613).

A weekly fleet job moves the messages of idle chats from ``lcm.db`` to ``lcm-archive.db``, zlib-compressed."""
import argparse
import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

import session_retention
from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine import lcm
from plugins.context_engine.lcm import cli, dag, homes, moved_rows
from plugins.context_engine.lcm.command import handle_lcm_command
from plugins.context_engine.lcm.config import LCMConfig
from plugins.context_engine.lcm.dag import SummaryDAG
from plugins.context_engine.lcm.engine import LCMEngine
from plugins.context_engine.lcm.externalize import externalize_ingest_payload
from plugins.context_engine.lcm.tools import lcm_expand
from tests.fixtures.storage_holder import raw_holder
from hermes_cli import profiles, sessions_cmd
from hermes_constants import mark_named_profile_deleted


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
    assert chats.summaries() == {"of kept"} and not chats.text_left()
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
    assert chats.moved() == {} and not chats.text_left()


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
    assert not chats.text_left()


def test_a_delete_is_still_owed_after_the_profile_switched_to_another_engine(chats):
    chats.say("gone", "the walrus")
    chats.store.sessions.delete("gone", media_root=str(chats.home / "media"))
    (chats.home / "config.yaml").write_text("context:\n  engine: compressor\n", encoding="utf-8")
    housekeeping_settled_results()
    assert chats.rows("gone") == 0 and not chats.text_left()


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


def test_the_same_delete_command_again_goes_on_with_a_busy_store(chats, capsys):
    chats.say("20261230_gone", "the walrus")
    chats.move("20261230_gone")
    with closing(sqlite3.connect(chats.home / "lcm-archive.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert not _type_delete(chats, "20261230_gone")
        assert "still in the context engine's store: lcm-archive.db is busy" in capsys.readouterr().out and chats.moved()
        other.execute("ROLLBACK")
    assert not _type_delete(chats, "20261230_gone")
    assert capsys.readouterr().out == "Session '20261230_gone' is already deleted.\n" and chats.moved() == {}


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
    assert chats.rows("back") == 1 and not chats.text_left()


def _type_delete(chats, typed, **more):
    return sessions_cmd._cmd_delete(SimpleNamespace(session_id=typed, yes=True, **more), persistence=chats.store)


def _settle(chats, monkeypatch):
    monkeypatch.setattr(session_retention, "CONTEXT_FORGET_CONFIRM_S", 0)
    housekeeping_settled_results()
    assert not chats.store.maintenance.context_forget_due()


def test_the_full_id_of_a_deleted_chat_stays_its_own_after_the_cleanup(chats, capsys, monkeypatch):
    chats.say("proj", "the walrus")
    chats.say("proj-2", "the heron")
    with closing(sqlite3.connect(chats.home / "lcm.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert not _type_delete(chats, "proj")
        assert "lcm.db is busy" in capsys.readouterr().out
        other.execute("ROLLBACK")
    housekeeping_settled_results()
    _settle(chats, monkeypatch)
    assert not _type_delete(chats, "proj")
    assert capsys.readouterr().out == "Session 'proj' is already deleted.\n"
    assert chats.store.sessions.get("proj-2") is not None and chats.rows("proj-2") == 1


def _export_and_delete(chats, typed, tmp_path):
    return sessions_cmd._cmd_export(SimpleNamespace(
        session_id=typed, yes=True, delete_after_verified=True, format="md", output=str(tmp_path / "out"), only=None,
        redact=False, dry_run=False, force=False, lineage="single"), persistence=chats.store)


def test_an_export_that_deletes_does_not_take_a_deleted_chats_full_id_for_a_living_one(chats, capsys, tmp_path):
    chats.say("proj", "the walrus")
    chats.say("proj-2", "the heron")
    chats.delete("proj")
    assert _export_and_delete(chats, "proj", tmp_path) == 1
    assert "No session 'proj'" in capsys.readouterr().out and chats.store.sessions.get("proj-2") is not None


def test_a_prefix_of_a_living_and_a_just_deleted_chat_deletes_neither(chats, capsys):
    chats.say("20261230_a", "the walrus")
    chats.say("20261230_b", "the heron")
    chats.store.sessions.delete("20261230_a", media_root=str(chats.home / "media"))
    assert _type_delete(chats, "20261230") == 1
    said = capsys.readouterr().out
    assert "not the full id" in said and "was deleted: '20261230_a'." in said and "It fits: '20261230_b'." in said
    assert chats.store.sessions.get("20261230_b") is not None and chats.rows("20261230_b") == 1


def test_a_prefix_of_nothing_but_a_deleted_chat_is_refused_too(chats, capsys):
    chats.say("20261230_a", "the walrus")
    chats.store.sessions.delete("20261230_a", media_root=str(chats.home / "media"))
    assert _type_delete(chats, "20261230") == 1
    said = capsys.readouterr().out
    assert "It fits a session that was deleted: '20261230_a'." in said and "type the full id" in said
    assert not _type_delete(chats, "20261230_a") and "already deleted" in capsys.readouterr().out


def test_rows_the_weekly_job_commits_after_the_delete_go_on_a_later_tick(chats, monkeypatch):
    chats.say("gone", *(f"the walrus {n}" for n in range(50)))
    chats.move("gone", then=lambda: chats.delete("gone"))
    assert len(chats.moved()["gone"]) == 50 and chats.rows("gone") == 0
    housekeeping_settled_results()
    assert chats.moved() == {} and set(chats.store.maintenance.context_forget_due()) == {"gone"}
    _settle(chats, monkeypatch)


@pytest.mark.parametrize("order", ["ab", "ba", "abc", "bca", "cba"])
@pytest.mark.parametrize("moved", ["", "ab"])
def test_a_summary_goes_with_the_last_chat_it_covers(chats, monkeypatch, order, moved):
    own = chats.summarize("a", "of a", chats.say("a", "the walrus"))
    others = [message for chat in sorted(order)[1:] for message in chats.say(chat, "the heron")]
    chats.summarize("a", "of all", [own, chats.summarize("a", "of the others", others)], "nodes")
    chats.say("living", "x")
    for chat in moved:
        chats.move(chat)
    for chat in order[:-1]:
        chats.delete(chat)
        _settle(chats, monkeypatch)
        assert "of all" in chats.summaries()
        assert ("of a" in chats.summaries()) == ("a" not in order[:order.index(chat) + 1])
    chats.delete(order[-1])
    assert chats.summaries() == set()
    assert chats.engine._store.connection.execute("SELECT COUNT(*) FROM lcm_deleted_chats").fetchone()[0] == 0


@pytest.mark.parametrize("order", [("old", "new"), ("new", "old")])
def test_a_summary_that_new_carried_over_goes_with_the_last_chat_it_covers(chats, monkeypatch, order):
    chats.engine.on_session_start("old", platform="cli", context_length=200_000)
    leaf = chats.summarize("old", "low", chats.say("old", "the walrus"))
    middle = chats.summarize("old", "middle", [leaf], "nodes")
    chats.summarize("old", "high", [middle], "nodes", depth=2)
    chats.engine.on_session_reset()
    chats.engine.on_session_start("new", platform="cli", context_length=200_000)
    assert chats.engine.carry_over_new_session_context("old", "new") == 1
    chats.say("new", "x")
    assert chats.summaries() == {"high"}
    chats.delete(order[0])
    _settle(chats, monkeypatch)
    assert chats.summaries() == {"high"}
    chats.delete(order[1])
    assert chats.summaries() == set()


def test_a_deleted_chat_that_came_back_keeps_the_summary_it_left(chats, monkeypatch):
    """It stayed for ``b``; when that goes, the chat it is in is a living one again."""
    chats.summarize("a", "of both", chats.say("a", "the walrus") + chats.say("b", "the heron"))
    chats.delete("a")
    _settle(chats, monkeypatch)
    _come_back(chats, "a")
    chats.delete("b")
    assert chats.summaries() == {"of both"}


@pytest.mark.parametrize("sound", [0, 4096])  # 4096: the file opens, and the rows cannot be read
def test_a_damaged_archive_does_not_keep_the_chat_in_lcm_db(chats, capsys, monkeypatch, sound):
    chats.summarize("gone", "of both", chats.say("kept", "the heron") + chats.say("gone", "the walrus"))
    chats.summarize("gone", "of gone", chats.say("gone", "the walrus again"))
    for chat in ("kept", "gone"):
        chats.move(chat)
    chats.say("gone", "the walrus came back")
    archive = chats.home / "lcm-archive.db"
    whole = archive.read_bytes()
    archive.write_bytes(whole[:sound] + b"not a database, " * ((len(whole) - sound) // 16))
    assert not _type_delete(chats, "gone")
    assert chats.rows("gone") == 0 and "of both" in chats.summaries()
    said = capsys.readouterr().out
    assert "lcm-archive.db could not be read" in said and "busy" not in said
    archive.write_bytes(whole)
    housekeeping_settled_results()
    assert chats.moved() == {"kept": ["the heron"]} and chats.summaries() == {"of both"} and not chats.text_left()
    _settle(chats, monkeypatch)
    chats.delete("kept")
    assert chats.summaries() == set()


def test_a_tick_clears_another_profiles_store_and_not_its_own(chats):
    chats.say("same-id", "the heron")
    home = chats.home / "profiles" / "other"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("context:\n  engine: lcm\n", encoding="utf-8")
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(home))
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="same-id", source="cli"))
        engine._store.append("same-id", {"role": "user", "content": "the walrus"}, source="cli")
        store.sessions.delete("same-id", media_root=str(home / "media"))
        session_retention.finish_deletes(store)
    assert engine._store.connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    engine.shutdown()
    assert chats.rows("same-id") == 1


def test_the_archive_is_locked_while_it_asks_if_the_chat_is_still_deleted(chats):
    chats.say("gone", "the walrus")
    chats.move("gone")
    asked = []

    def still_deleted(session_ids):
        with closing(sqlite3.connect(chats.home / "lcm-archive.db", timeout=0, isolation_level=None)) as job:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                job.execute("BEGIN IMMEDIATE")
        asked.append(set(session_ids))
        return set(session_ids)
    with moved_rows.moved_rows(chats.home / "lcm.db") as moved:
        assert moved.forget(["gone"], 10, still_deleted)
    assert asked == [{"gone"}] and chats.moved() == {}


def test_the_archive_is_free_between_two_writes_for_as_long_as_it_was_locked(chats, monkeypatch):
    chats.say("gone", *(f"the walrus {n}" for n in range(60)))
    chats.move("gone")
    now, paused = [0.0], []

    def monotonic():
        now[0] += 0.05
        return now[0]
    monkeypatch.setattr(moved_rows, "time", SimpleNamespace(monotonic=monotonic, sleep=paused.append))
    monkeypatch.setattr(moved_rows, "STEP_S", 0)
    write, held = moved_rows._delete_for_a_moment, []

    def noting(*how):
        rows, seconds = write(*how)
        held.append(seconds)
        return rows, seconds
    monkeypatch.setattr(moved_rows, "_delete_for_a_moment", noting)
    with moved_rows.moved_rows(chats.home / "lcm.db") as moved:
        assert moved.forget(["gone"], 1000, set)
    assert len(held) == 60 / moved_rows._STEP_ROWS and paused == held and min(held) > 0


def test_a_summary_over_a_summary_of_a_living_chat_stays_though_all_messages_are_the_deleted_chats(chats):
    carried = chats.summarize("kept", "carried", chats.say("gone", "the walrus"))
    chats.say("kept", "x")
    chats.summarize("gone", "over it", [carried], "nodes")
    chats.delete("gone")
    assert chats.summaries() == {"carried", "over it"}
    chats.delete("kept")
    assert chats.summaries() == set()


@pytest.mark.parametrize("verb", ["delete", "delete_many"])
def test_no_commit_shows_a_chat_as_owed_while_its_session_is_there(chats, monkeypatch, verb):
    """A look at what is owed drops the note of a chat that has a session, and nothing would clear the stores then."""
    for session_id in ("one", "two"):
        chats.say(session_id, "the walrus")
    holder = raw_holder(chats.store)
    write, noted = type(holder)._execute_write, []

    def then_look(self, *args, **kwargs):
        result = write(self, *args, **kwargs)
        with closing(sqlite3.connect(chats.home / "state.db")) as reader:
            noted.append({key.rpartition(".")[2] for (key,) in reader.execute(
                "SELECT key FROM state_meta WHERE key LIKE 'context.forget.due.v1.%'")})
            assert not noted[-1] & {row[0] for row in reader.execute("SELECT id FROM sessions")}
        return result
    monkeypatch.setattr(type(holder), "_execute_write", then_look)
    if verb == "delete":
        chats.delete("one", "two")
    else:
        chats.store.sessions.delete_many(["one", "two"], media_root=str(chats.home / "media"))
    assert set().union(*noted) == {"one", "two"}


def test_a_damaged_archive_at_the_last_delete_does_not_lose_track_of_the_summary(chats, monkeypatch):
    chats.summarize("first", "of both", chats.say("first", "the walrus") + chats.say("last", "the heron"))
    chats.move("last")
    chats.delete("first")
    _settle(chats, monkeypatch)
    archive = chats.home / "lcm-archive.db"
    whole = archive.read_bytes()
    archive.write_bytes(b"not a database, " * 1024)
    chats.delete("last")
    assert chats.summaries() == {"of both"}
    archive.write_bytes(whole)
    housekeeping_settled_results()
    assert chats.summaries() == set() and chats.moved() == {} and not chats.text_left()


# -- leftovers of #2453 (t_ffcb14a9)

@pytest.mark.parametrize("verb", ["delete", "export"])
@pytest.mark.parametrize("typed, living", [("proj", ["proj-2"]), ("PROJ", ["proj-2"]), ("PROJ-2", ["proj-2"]),
                                           ("proj", ["proj-2", "proj-3"])])
def test_without_a_question_only_the_full_id_of_a_living_chat_deletes(chats, capsys, tmp_path, verb, typed, living):
    """``proj`` can be the id of a chat a prune removed: after a week nothing says it existed."""
    for session_id in living:
        chats.say(session_id, "the heron")
    assert (_type_delete(chats, typed) if verb == "delete" else _export_and_delete(chats, typed, tmp_path)) == 1
    said = capsys.readouterr().out
    assert "Nothing was deleted" in said and all(repr(session_id) in said for session_id in living)
    assert all(chats.store.sessions.get(session_id) and chats.rows(session_id) == 1 for session_id in living)
    assert not (tmp_path / "out").exists()


def test_an_export_deletes_no_other_chat_when_its_own_goes_meanwhile(chats, capsys, monkeypatch, tmp_path):
    chats.say("proj", "the walrus")
    chats.say("proj-2", "the heron")
    export = sessions_cmd._export_markdown

    def after_another_process_deleted_it(*args):
        chats.store.sessions.delete("proj", media_root=str(chats.home / "media"))
        return export(*args)
    monkeypatch.setattr(sessions_cmd, "_export_markdown", after_another_process_deleted_it)
    assert _export_and_delete(chats, "proj", tmp_path) == 1
    assert "'proj' disappeared during export" in capsys.readouterr().out
    assert chats.store.sessions.get("proj-2") is not None and chats.rows("proj-2") == 1


def _with_chat(home, *session_ids):
    home.mkdir(exist_ok=True)
    with open_persistence(profile_scope(home=home)) as store:
        for session_id in session_ids:
            store.sessions.create(NewSession(session_id=session_id, source="cli"))


@pytest.fixture
def other_home(chats, monkeypatch, tmp_path):
    """Opens an engine of a second home, which has a chat ``a`` too, on the ``lcm.db`` the first one uses."""
    engines = []

    def start(path=None):
        home = tmp_path / "other"
        _with_chat(home, "a")
        engines.append(LCMEngine(config=LCMConfig(database_path=str(path or chats.home / "lcm.db")), hermes_home=str(home)))
        return lambda *texts: [engines[-1]._store.append("a", {"role": "user", "content": text}, source="cli") for text in texts]
    yield start
    for engine in engines:
        engine.shutdown()


@pytest.mark.parametrize("settled", [True, False])
@pytest.mark.parametrize("elsewhere", [True, False])  # LCM_DATABASE_PATH in both homes, or the first one's own lcm.db
def test_a_delete_leaves_the_chat_another_home_has_and_takes_its_own(
        chats, capsys, monkeypatch, tmp_path, other_home, settled, elsewhere):
    path = tmp_path / "shared.db" if elsewhere else chats.home / "lcm.db"
    if elsewhere:
        monkeypatch.setenv("LCM_DATABASE_PATH", str(path))
        chats.engine.shutdown()
        chats.engine = LCMEngine(config=LCMConfig.from_env(), hermes_home=str(chats.home))
    chats.summarize("a", "of both", chats.say("a", "the walrus") + chats.say("living", "x"))
    chats.say("q", "y")
    chats.delete("a")
    assert chats.rows("a") == 0
    if settled:
        _settle(chats, monkeypatch)
    other_home(path)("the heron", "a second heron", "a third heron")

    assert not _type_delete(chats, "q")

    assert chats.rows("a") == 3 and chats.rows("q") == 0
    assert (f"{path} is also used by {tmp_path / 'other'}" in capsys.readouterr().out) != settled  # "a" is still owed then
    if elsewhere:
        chats.engine.shutdown()


def test_a_home_that_starts_to_use_the_store_during_a_delete_keeps_its_messages(chats, monkeypatch, other_home):
    chats.say("a", "the walrus")
    steps = dag.delete_messages_in_steps

    def after_the_other_started(*how):
        other_home()("the heron")
        return steps(*how)
    monkeypatch.setattr(dag, "delete_messages_in_steps", after_the_other_started)
    chats.delete("a")
    assert chats.rows("a") == 2 and "is also used by" in chats.text_left()


def test_all_of_a_chat_that_two_homes_have_stays_until_the_other_deletes_it_too(chats, tmp_path, other_home):
    """In no write of the delete: not in the steps, not in the last one, not in lcm-archive.db."""
    chats.say("a", "moved")
    chats.move("a")
    chats.summarize("a", "of a", chats.say("a", "the walrus"))
    other_home()("the heron")
    chats.say("own", "x")
    chats.delete("a", "own")
    assert chats.rows("a") == 2 and chats.summaries() == {"of a"} and chats.moved() == {"a": ["moved"]}
    assert chats.rows("own") == 0 and "(a)" in chats.text_left()
    with open_persistence(profile_scope(home=tmp_path / "other")) as store:
        store.sessions.delete("a", media_root=str(tmp_path / "media"))
    housekeeping_settled_results()
    assert chats.rows("a") == 0 and chats.summaries() == set() and chats.moved() == {} and chats.text_left() is None


@pytest.mark.parametrize("asked", [3, 4])  # by the last write of lcm.db, before the lock and under it; the messages are out
def test_a_home_that_gets_the_chat_late_keeps_what_is_left_of_it(chats, monkeypatch, tmp_path, other_home, asked):
    chats.say("a", "moved")
    chats.move("a")
    chats.summarize("a", "of a", chats.say("a", "the walrus"))
    other_home()
    calls, chats_of = [], session_retention._chats_of

    def late(home, session_ids):
        calls.append(home)
        return chats_of(home, session_ids) if len(calls) >= asked else set()
    monkeypatch.setattr(session_retention, "_chats_of", late)
    chats.delete("a")
    assert len(calls) > asked - 1 and chats.moved() == {"a": ["moved"]}


def test_a_chat_stays_while_the_other_homes_chats_cannot_be_read(chats, tmp_path, other_home):
    chats.say("a", "the walrus")
    other_home()
    for file in (tmp_path / "other").glob("state.db*"):
        file.unlink()
    (tmp_path / "other/state.db").write_bytes(b"no database" * 1000)
    chats.delete("a")
    assert chats.rows("a") == 1 and f"the chats of {tmp_path / 'other'}" in chats.text_left()


def _embedded(engine, store_ids):
    from plugins.context_engine.lcm.vector_store import VectorStore
    conn = engine._store.connection
    VectorStore(engine._store.db_path).ensure_chunk_schema()
    conn.executemany("INSERT INTO lcm_chunk_meta(chunk_id, identity_hash, store_id, chunk_index, char_start, char_end, token_estimate, "
                     "embedded_at, archived) VALUES(?, 'x', ?, 0, 0, 1, 1, 1.0, 0)", [(f"c{i}", i) for i in store_ids])
    conn.commit()


def test_the_search_chunks_of_a_deleted_chat_are_retired(chats, monkeypatch):
    monkeypatch.setenv("LCM_EMBEDDINGS_ENABLED", "true")
    gone, kept = chats.say("gone", "the walrus", "again"), chats.say("kept", "the heron")
    _embedded(chats.engine, gone + kept)
    chats.delete("gone")
    assert dict(chats.engine._store.connection.execute("SELECT store_id, archived FROM lcm_chunk_meta")) == {
        **dict.fromkeys(gone, 1), **dict.fromkeys(kept, 0)}


def test_the_store_of_a_copied_home_is_the_copys_own(chats, tmp_path):
    chats.say("a", "the walrus")
    chats.engine._store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    copy = tmp_path / "copy"
    copy.mkdir()
    (copy / "lcm.db").write_bytes((chats.home / "lcm.db").read_bytes())
    assert lcm.forget_sessions({"a"}, str(copy), 10, lambda ids, home=None: set(ids))
    with closing(sqlite3.connect(copy / "lcm.db")) as copied:
        assert copied.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    assert chats.rows("a") == 1


def test_a_very_long_chat_leaves_lcm_db_in_short_writes_and_the_tick_goes_on(chats, monkeypatch):
    own = chats.say("gone", *(f"the walrus {n}" for n in range(60)))
    chats.summarize("gone", "of gone", own)
    chats.summarize("gone", "of both", own[:1] + chats.say("kept", "the heron"))
    monkeypatch.setattr(moved_rows, "STEP_S", 0)  # one batch of rows in each write
    monkeypatch.setattr(session_retention, "CONTEXT_FORGET_BUDGET_S", 0)
    chats.delete("gone")
    assert chats.rows("gone") == 60 - moved_rows._STEP_ROWS and "a lot of it" in chats.text_left()
    housekeeping_settled_results()
    assert chats.rows("gone") == 0 and chats.summaries() == {"of both"} and not chats.text_left()


def test_a_chat_that_comes_back_between_two_writes_to_lcm_db_keeps_the_rest(chats, monkeypatch):
    chats.say("back", *(f"the walrus {n}" for n in range(60)))
    monkeypatch.setattr(moved_rows, "STEP_S", 0)
    write, writes = moved_rows._delete_for_a_moment, []

    def then_it_comes_back(*how):
        writes.append(write(*how))
        if len(writes) == 1:
            _come_back(chats, "back")
        return writes[-1]
    monkeypatch.setattr(moved_rows, "_delete_for_a_moment", then_it_comes_back)
    chats.delete("back")
    assert chats.rows("back") == 60 - moved_rows._STEP_ROWS


def test_a_chat_that_comes_back_just_before_the_lock_keeps_its_summary(chats, monkeypatch):
    chats.summarize("back", "of back", chats.say("back", "the walrus"))
    stage, staged = SummaryDAG.stage_delete_session_scope, []

    def then_it_comes_back(conn, session_ids, **how):
        stage(conn, session_ids, **how)
        if not staged:
            _come_back(chats, "back")
        staged.append(set(session_ids))
    monkeypatch.setattr(SummaryDAG, "stage_delete_session_scope", staticmethod(then_it_comes_back))
    chats.delete("back")
    assert staged == [{"back"}, set()] and chats.summaries() == {"of back"}


def test_a_chat_whose_summary_can_never_go_is_not_looked_at_again(chats):
    chats.summarize("gone", "of an unknown chat", [987654])
    chats.say("gone", "the walrus")
    chats.delete("gone")
    assert chats.summaries() == {"of an unknown chat"}
    assert not chats.engine._store.connection.execute("SELECT * FROM lcm_deleted_chats").fetchall()


def test_a_look_that_failed_starts_the_wait_for_the_second_look_again(chats, monkeypatch):
    chats.say("gone", "the walrus")
    chats.move("gone")
    now = [1000.0]
    monkeypatch.setattr(session_retention, "time", SimpleNamespace(time=lambda: now[0]))
    chats.delete("gone")
    now[0] += 60
    with closing(sqlite3.connect(chats.home / "lcm.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        housekeeping_settled_results()
        other.execute("ROLLBACK")
    for later, owed in ((61, {"gone"}), (119, {"gone"}), (1, set())):
        now[0] += later
        housekeeping_settled_results()
        assert set(chats.store.maintenance.context_forget_due()) == owed


@pytest.fixture
def ids(chats, monkeypatch):
    monkeypatch.setattr(dag, "_TRIM_FROM_IDS", 0)
    monkeypatch.setattr(dag, "_TRIM_AFTER_S", 0)
    monkeypatch.setattr(dag, "_TRIM_STEP_IDS", 2)
    return lambda: {row[0] for row in chats.engine._store.connection.execute("SELECT store_id FROM lcm_deleted_messages")}


def test_ids_of_deleted_messages_go_when_no_summary_names_them(chats, monkeypatch, ids):
    named = chats.say("a", "the walrus")
    chats.summarize("a", "of both", named + chats.say("b", "the heron"))
    chats.say("a", *(f"the walrus {n}" for n in range(9)))
    chats.delete("a")
    assert ids() == set(named)
    chats.delete("b")
    assert chats.summaries() == set()


def test_ids_of_deleted_messages_stay_while_the_delete_is_fresh(chats, monkeypatch, ids):
    monkeypatch.setattr(dag, "_TRIM_AFTER_S", 120)
    gone = chats.say("a", "the walrus", "again")
    chats.delete("a")
    assert ids() == set(gone)


def test_a_summary_written_while_the_ids_are_trimmed_keeps_its_ids(chats, ids):
    named = chats.say("b", *(f"the walrus {n}" for n in range(6)))
    conn = chats.engine._store.connection
    SummaryDAG.note_deleted_messages(conn, named)
    conn.commit()
    begun = []

    class ThenASummary:
        commit, rollback = staticmethod(conn.commit), staticmethod(conn.rollback)

        def execute(self, sql, *args):
            if sql == "BEGIN IMMEDIATE" and not begun:
                begun.append(chats.summarize("b", "late", named[-1:]))
            return conn.execute(sql, *args)
    assert SummaryDAG.trim_deleted_messages(ThenASummary()) == 5
    assert ids() == {named[-1]}


def test_ids_that_only_a_summary_removed_by_new_names_stay(chats, ids):
    """``/new`` keeps the deep summary and notes the sources of those it removed: the way from it to its messages."""
    chats.engine.on_session_start("old", platform="cli", context_length=200_000)
    named = chats.say("old", "the walrus")
    middle = chats.summarize("old", "middle", [chats.summarize("old", "low", named)], "nodes")
    chats.summarize("old", "high", [middle], "nodes", depth=2)
    chats.engine.on_session_reset()
    chats.engine.on_session_start("new", platform="cli", context_length=200_000)
    assert chats.engine.carry_over_new_session_context("old", "new") == 1
    chats.say("new", "x")
    chats.delete("old")
    assert ids() == set(named) and chats.summaries() == {"high"}
    chats.delete("new")
    assert chats.summaries() == set()


def test_an_engine_of_a_script_that_names_no_home_does_not_stop_deletes(chats):
    LCMEngine(config=LCMConfig(database_path=str(chats.home / "lcm.db"))).shutdown()
    chats.say("a", "the walrus")
    chats.delete("a")
    assert chats.rows("a") == 0


def test_an_engine_handed_to_another_home_names_that_home_too(chats, tmp_path):
    engine = LCMEngine(config=LCMConfig(database_path=str(chats.home / "lcm.db")), hermes_home=str(chats.home))
    engine.on_session_start("a", platform="cli", context_length=200_000, hermes_home=str(tmp_path))
    engine.shutdown()
    assert SummaryDAG.other_homes(chats.engine._dag.connection, str(chats.home)) == [str(tmp_path)]


def _as_before_homes_were_noted(home):
    """The file as an older release left it."""
    with closing(sqlite3.connect(home)) as conn:
        conn.execute("DROP TABLE lcm_homes")
        conn.commit()


def _external(path, *homes):
    """A file outside every home, which *homes* used one after the other for their own chat ``a``."""
    for home in homes:
        engine = LCMEngine(config=LCMConfig(database_path=str(path)), hermes_home=str(home))
        engine._store.append("a", {"role": "user", "content": f"of {home.name}"}, source="cli")
        engine._store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        engine.shutdown()


def _messages(path, table="messages"):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.mark.parametrize("setup", ["an external file of an older release", "a link to another disk",
                                   "a renamed home with a link at the old name", "a second home without the chat"])
def test_a_home_that_alone_has_the_chat_clears_it_wherever_its_file_is(chats, tmp_path, monkeypatch, setup):
    chats.engine.shutdown()
    path, other = tmp_path / "disk" / "lcm.db", tmp_path / "other"
    path.parent.mkdir()
    if setup == "a link to another disk":
        for file in chats.home.glob("lcm.db*"):
            file.unlink()
        (chats.home / "lcm.db").symlink_to(path)
    else:
        monkeypatch.setenv("LCM_DATABASE_PATH", str(path))
    if setup.startswith("a renamed home"):
        _external(path, other)
        other.symlink_to(chats.home)
    elif "second home" in setup:
        _with_chat(other, "b")
        _external(path, other, chats.home)
    else:
        _external(path, chats.home)
        _as_before_homes_were_noted(path)
    chats.store.sessions.create(NewSession(session_id="a", source="cli"))
    chats.delete("a")
    assert _messages(path) == 0 and chats.text_left() is None


@pytest.mark.parametrize("both", [True, False])
def test_a_shared_file_is_still_shared_where_it_was_moved_to(chats, tmp_path, monkeypatch, both):
    shared, moved, other = tmp_path / "shared.db", tmp_path / "moved.db", tmp_path / "other"
    _external(shared, chats.home, other)
    _with_chat(other, "a" if both else "b")
    shared.rename(moved)
    monkeypatch.setenv("LCM_DATABASE_PATH", str(moved))
    chats.store.sessions.create(NewSession(session_id="a", source="cli"))
    chats.delete("a")
    assert _messages(moved) == (2 if both else 0) and (chats.text_left() is not None) == both


def test_a_home_that_only_deletes_does_not_count_as_a_user_of_the_file(chats, tmp_path):
    chats.say("a", "the walrus")
    _with_chat(tmp_path / "other", "a")
    (tmp_path / "other/lcm.db").symlink_to(chats.home / "lcm.db")
    lcm.forget_sessions(["q"], str(tmp_path / "other"), 2.0, lambda ids, home=None: set(ids))
    chats.delete("a")
    assert chats.rows("a") == 0


def test_a_home_whose_note_failed_is_noted_at_the_next_start(chats, tmp_path, monkeypatch):
    engine = LCMEngine(config=LCMConfig(database_path=str(chats.home / "lcm.db")), hermes_home=str(chats.home))
    with monkeypatch.context() as patched:
        patched.setattr(SummaryDAG, "note_home", lambda *_a: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
        with pytest.raises(sqlite3.OperationalError):
            engine._rebind_storage_for_home(str(tmp_path))
    assert engine._rebind_storage_for_home(str(tmp_path))
    engine.shutdown()
    assert SummaryDAG.other_homes(chats.engine._dag.connection, str(chats.home)) == [str(tmp_path)]


# -- who else uses the file (t_6d18b34f): a home leaves the list only when a command says so

@pytest.fixture
def two(chats, tmp_path, monkeypatch):
    """This home and a second one, ``b``, each with a chat ``a``, and a file outside both that they use."""
    chats.engine.shutdown()
    root = chats.home / "profiles"
    root.mkdir()
    two = SimpleNamespace(chats=chats, file=tmp_path / "shared.db", b=root / "b", c=root / "c", away=tmp_path / "away")

    def use(path):
        two.file = path
        monkeypatch.setenv("LCM_DATABASE_PATH", str(path))
    two.use = use
    use(two.file)
    _with_chat(two.b, "a")
    chats.store.sessions.create(NewSession(session_id="a", source="cli"))
    return two


def _same_store_id(two):
    with open_persistence(profile_scope(home=two.b)) as store:
        store.state_meta.set("store_instance_id", two.chats.store.state_meta.get("store_instance_id"))


def _env(home, path):
    (home / ".env").write_text(f"LCM_DATABASE_PATH={path}\n", encoding="utf-8")


def _set_but_never_ran(two):
    _external(two.file, two.chats.home)
    _env(two.b, two.file)


def _set_between_two_deletes(two):
    _external(two.file, two.chats.home)
    two.chats.store.sessions.create(NewSession(session_id="first", source="cli"))
    two.chats.delete("first")
    _env(two.b, two.file)


def _linked_and_env_names_another(two):
    _external(two.file, two.chats.home)
    (two.b / "lcm.db").symlink_to(two.file)
    _env(two.b, two.away)


def _linked_and_settings_fail(two, monkeypatch):
    _external(two.file, two.chats.home)
    (two.b / "lcm.db").symlink_to(two.file)
    monkeypatch.setattr(homes, "named_store", lambda _home: (_ for _ in ()).throw(PermissionError("no")))


def _settings_cannot_be_read(two, monkeypatch):
    _external(two.file, two.chats.home)
    _env(two.b, two.file)
    access = homes.os.access
    monkeypatch.setattr(homes.os, "access", lambda at, how: at != two.b / ".env" and access(at, how))
    monkeypatch.setattr(homes, "named_store", lambda _home: None)  # what the reader makes of such a file


def _file_moved(two):
    _external(two.file, two.b)
    two.file.rename(two.away)
    two.use(two.away)


def _file_moved_and_a_new_one_at_the_old_place(two):
    old = two.file
    _file_moved(two)
    _external(old, two.b)
    _external(two.file, two.chats.home)


def _file_moved_twice_then_folder_gone(two):
    _file_moved(two)
    _external(two.file, two.chats.home)
    two.file.rename(two.away.with_name("third.db"))
    two.use(two.away.with_name("third.db"))
    two.b.rename(two.away)


def _folder_gone(two):
    _external(two.file, two.b, two.chats.home)
    two.b.rename(two.away)


def _folder_gone_an_empty_one_there(two):
    _folder_gone(two)
    two.b.mkdir()


def _folder_gone_and_the_same_store_id(two):
    """A copy of this home. It is on the list first, so this home comes with an id that is known there."""
    _same_store_id(two)
    _external(two.file, two.b)
    two.b.rename(two.away)
    _external(two.file, two.chats.home)


def _on_the_list_while_a_slow_start_was_writing(two):
    """The start of this home read ``b`` when it had no store. Before it writes that down, ``b`` gets one and starts."""
    _external(two.file, two.chats.home)
    two.b.rename(two.away)
    two.b.mkdir()
    _env(two.b, two.file)

    def b_starts():
        (two.b / ".env").unlink()
        two.b.rmdir()
        two.away.rename(two.b)
        _external(two.file, two.b)

    with closing(sqlite3.connect(two.file)) as conn:
        homes._LOOKED.clear()
        homes.note(SimpleNamespace(execute=conn.execute, commit=conn.commit,
                                   executemany=lambda *args: (b_starts(), conn.executemany(*args))), two.file, str(two.chats.home))
    two.b.rename(two.away)


def _an_empty_profile_replaced_by_the_renamed_one(two):
    _external(two.file, two.b, two.chats.home)
    two.c.mkdir()
    _env(two.c, two.file)
    _external(two.file, two.c)
    (two.c / ".env").unlink()
    two.c.rmdir()
    two.b.rename(two.c)


def _renamed_by_command_and_not_started_since(two):
    """The file is named only in the shell of ``b``, so the command does not find it."""
    _external(two.file, two.b, two.chats.home)
    profiles.rename_profile("b", "c")


def _renamed_by_command_with_the_file_in_its_settings(two):
    _env(two.b, two.file)
    _external(two.file, two.b, two.chats.home)
    profiles.rename_profile("b", "c")
    assert homes_of(two.file) == {two.chats.home, two.c}


def _its_delete_did_not_finish(two):
    _env(two.b, two.file)
    _external(two.file, two.b, two.chats.home)
    mark_named_profile_deleted(two.b, incomplete=True)
    two.b.rename(two.away)


def homes_of(path):
    with closing(sqlite3.connect(path)) as conn:
        return {Path(home) for (home,) in conn.execute("SELECT home FROM lcm_homes")}


@pytest.fixture
def profile_commands(monkeypatch):
    """``hermes profile delete`` and ``rename`` without the services of the machine that runs the test."""
    for name in ("_cleanup_gateway_service", "_maybe_unregister_gateway_service", "_stop_gateway_process", "_stop_bot_desktop",
                 "_stop_profile_backends", "_notify_multiplexer", "_maybe_register_gateway_service", "remove_wrapper_script"):
        monkeypatch.setattr(profiles, name, lambda *_a, **_k: None)
    monkeypatch.setattr(profiles, "check_alias_collision", lambda _name: "skip")
    monkeypatch.setattr(profiles, "_purge_identity", lambda _name: True)
    monkeypatch.setattr(profiles, "_live_default_multiplexer", lambda: False)


@pytest.mark.parametrize("started", [True, False])  # an engine of this home before the delete, or the delete alone
@pytest.mark.parametrize("case", [
    _set_but_never_ran, _set_between_two_deletes, _linked_and_env_names_another, _linked_and_settings_fail,
    _settings_cannot_be_read, _file_moved, _file_moved_and_a_new_one_at_the_old_place, _file_moved_twice_then_folder_gone,
    _folder_gone, _folder_gone_an_empty_one_there, _folder_gone_and_the_same_store_id,
    _on_the_list_while_a_slow_start_was_writing, _an_empty_profile_replaced_by_the_renamed_one,
    _renamed_by_command_and_not_started_since, _renamed_by_command_with_the_file_in_its_settings, _its_delete_did_not_finish,
], ids=lambda case: case.__name__.strip("_"))
def test_a_delete_takes_nothing_of_a_chat_that_another_home_could_have(two, monkeypatch, profile_commands, case, started):
    case(two, *([monkeypatch] if "monkeypatch" in case.__code__.co_varnames[:case.__code__.co_argcount] else []))
    if started:
        homes._LOOKED.clear()
        LCMEngine(config=LCMConfig.from_env(), hermes_home=str(two.chats.home)).shutdown()
    before = _messages(two.file)
    assert before
    two.chats.delete("a")
    assert _messages(two.file) == before and str(two.b.parent) in two.chats.text_left()


def _homes(*args):
    parser = argparse.ArgumentParser()
    cli.register_cli(parser)
    return cli.lcm_command(parser.parse_args(["homes", *args]))


@pytest.mark.parametrize("gone", ["renamed by hand", "removed by hand"])
def test_the_command_names_the_home_and_takes_it_off_and_then_the_chat_goes(two, capsys, gone):
    _external(two.file, two.b, two.chats.home)
    two.b.rename(two.away)
    assert not _type_delete(two.chats, "a")
    assert f"hermes lcm homes --remove {two.b}" in capsys.readouterr().out and _messages(two.file) == 2
    assert _homes() == 0
    assert capsys.readouterr().out == f"{two.chats.home}\tthis home\n{two.b}\tcannot be found\n"
    assert _homes("--remove", str(two.c)) == 1 and homes_of(two.file) == {two.chats.home, two.b}
    assert _homes("--remove", str(two.b)) == 0 and homes_of(two.file) == {two.chats.home}
    housekeeping_settled_results()
    assert _messages(two.file) == 0 and two.chats.text_left() is None


def test_a_home_renamed_by_hand_is_two_on_the_list_until_the_command(two, tmp_path):
    """Nothing tells it from a copy of this home whose disk is not mounted."""
    _external(two.file, tmp_path / "old-name")
    two.chats.delete("a")
    assert _messages(two.file) == 1 and "old-name" in two.chats.text_left()
    assert _homes("--remove", str(tmp_path / "old-name")) == 0
    housekeeping_settled_results()
    assert _messages(two.file) == 0 and two.chats.text_left() is None


def test_a_profile_deleted_by_command_leaves_the_list_of_every_file_a_profile_uses(two, profile_commands):
    """Also of a copy of its file: ``hermes profile create --clone-all`` makes one."""
    _env(two.b, two.file)
    _external(two.file, two.b, two.chats.home)
    two.c.mkdir()
    _external(two.c / "lcm.db", two.b, two.c)
    profiles.delete_profile("b", yes=True)
    assert homes_of(two.file) == {two.chats.home} and homes_of(two.c / "lcm.db") == {two.c}
    two.chats.delete("a")
    assert _messages(two.file) == 0 and two.chats.text_left() is None


def test_a_profile_whose_delete_failed_stays_on_the_list(two, monkeypatch, profile_commands):
    _env(two.b, two.file)
    _external(two.file, two.b, two.chats.home)
    monkeypatch.setattr(profiles, "_rmtree_with_retry", lambda *_a: (_ for _ in ()).throw(OSError("busy")))
    with pytest.raises(Exception, match="busy"):
        profiles.delete_profile("b", yes=True)
    assert homes_of(two.file) == {two.chats.home, two.b}


def test_a_profile_with_its_own_file_can_be_renamed_and_still_delete(two, monkeypatch, profile_commands):
    monkeypatch.delenv("LCM_DATABASE_PATH")
    _external(two.b / "lcm.db", two.b)
    profiles.rename_profile("b", "c")
    assert homes_of(two.c / "lcm.db") == {two.c}


def test_a_profile_with_a_file_of_its_own_is_no_user_of_this_one(two):
    _external(two.file, two.chats.home)
    _env(two.b, two.away)
    two.chats.delete("a")
    assert _messages(two.file) == 0 and two.chats.text_left() is None


def test_doctor_clean_apply_takes_nothing_from_a_file_that_another_home_uses(two, monkeypatch):
    monkeypatch.setenv("LCM_DOCTOR_CLEAN_APPLY_ENABLED", "true")
    monkeypatch.setenv("LCM_IGNORE_SESSION_PATTERNS", "a")
    _external(two.file, two.b, two.chats.home)
    engine = LCMEngine(config=LCMConfig.from_env(), hermes_home=str(two.chats.home))
    try:
        assert f"also used by {two.b}" in handle_lcm_command("doctor clean apply", engine) and _messages(two.file) == 2
        assert _homes("--remove", str(two.b)) == 0
        _env(two.b, two.file)
        assert f"also used by {two.b}" in handle_lcm_command("doctor clean apply", engine) and _messages(two.file) == 2
        (two.b / ".env").unlink()
        assert _homes("--remove", str(two.b)) == 0
        assert "messages_deleted: 2" in handle_lcm_command("doctor clean apply", engine) and _messages(two.file) == 0
    finally:
        engine.shutdown()
