"""The words of deleted chats leave the search indexes of ``lcm.db`` in one pass a week, and chats that were deleted
without anybody clearing them there go with it (t_96bc3f1e)."""
import json
import sqlite3
import time
from contextlib import closing

import pytest

import session_retention
from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from plugins.context_engine.lcm import index_pass
from plugins.context_engine.lcm.dag import build_nodes_fts_spec
from plugins.context_engine.lcm.store import build_message_fts_spec
from tests.fixtures.storage_holder import raw_holder
from hermes_cli import sessions_cmd

WEEK = index_pass.PASS_EVERY_S


def _in_index(chats, word):
    """The indexes whose stored blocks still spell *word*. No other term here shares its first letters, so FTS5 writes
    it out whole."""
    with closing(sqlite3.connect(f"file:{chats.home / 'lcm.db'}?mode=ro", uri=True)) as conn:
        return {table for table in ("messages_fts", "nodes_fts") if conn.execute(
            f"SELECT 1 FROM {table}_data WHERE instr(block, CAST(? AS BLOB)) LIMIT 1", (word,)).fetchone()}


def _meta(chats, key):
    return chats.engine._store.connection.execute("SELECT value FROM metadata WHERE key = ?", (key,)).fetchone()


def _a_week_later(chats):
    conn = chats.engine._store.connection
    conn.execute("UPDATE metadata SET value = value - ? WHERE key = ?", (WEEK + 1, index_pass._BEGAN_AT))
    conn.commit()
    sweep = json.loads(chats.store.state_meta.get(session_retention.CONTEXT_SWEEP))
    chats.store.state_meta.set(session_retention.CONTEXT_SWEEP, json.dumps({**sweep, "began": sweep["began"] - WEEK - 1}))


def _with_summary(chats, session_id, word, messages=12):
    ids = chats.say(session_id, *(f"the {word} number {n} walked past" for n in range(messages)))
    chats.summarize(session_id, f"all about one {word}", ids)


def _delete_unseen(chats, monkeypatch, *session_ids):
    """What a release that did not clear the context engine's store, or lost its note, leaves behind."""
    with monkeypatch.context() as patch:
        patch.setattr(session_retention, "_forget_in_context_engine", lambda *_a, **_k: True)
        patch.setattr(sessions_cmd, "_clear_search_index", lambda _store: None)
        chats.delete(*session_ids)
    chats.store.maintenance.settle_context_forget(chats.store.maintenance.context_forget_due())


def _sound(chats):
    with closing(sqlite3.connect(chats.home / "lcm.db")) as conn:
        for table in ("messages_fts", "nodes_fts"):
            conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('integrity-check', 1)")


def test_a_tick_takes_a_deleted_chats_words_out_of_both_indexes(chats):
    _with_summary(chats, "kept", "bittern")
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    assert chats.rows("gone") == 0 and _in_index(chats, "heron") == {"messages_fts", "nodes_fts"}
    housekeeping_settled_results()
    assert not _in_index(chats, "heron") and _in_index(chats, "bittern") == {"messages_fts", "nodes_fts"}
    assert len(chats.engine._store.search("bittern", session_id="kept", limit=50)) == 12
    _sound(chats)


def test_there_is_one_pass_a_week(chats):
    _with_summary(chats, "first", "heron")
    _with_summary(chats, "second", "quokka")
    chats.delete("first")
    housekeeping_settled_results()
    chats.delete("second")
    for _ in range(3):
        housekeeping_settled_results()
    assert chats.rows("second") == 0 and _in_index(chats, "quokka") == {"messages_fts", "nodes_fts"}
    _a_week_later(chats)
    housekeeping_settled_results()
    assert not _in_index(chats, "quokka")


def test_nothing_is_written_in_a_week_without_a_delete(chats):
    _with_summary(chats, "kept", "bittern")
    housekeeping_settled_results()
    chats.store.state_meta.set(session_retention.CONTEXT_SWEEP, json.dumps({"began": 0.0}))
    before = chats.engine._store.connection.execute("PRAGMA data_version").fetchone()
    housekeeping_settled_results()
    assert chats.engine._store.connection.execute("PRAGMA data_version").fetchone() == before
    assert _meta(chats, index_pass._BEGAN_AT) is None


def test_a_pass_that_ran_out_of_time_goes_on_and_a_delete_meanwhile_waits_for_the_next(chats, monkeypatch):
    from persistence.sqlite.housekeeping import _index_scrub
    _with_summary(chats, "gone", "heron", 400)
    _with_summary(chats, "later", "quokka")
    chats.delete("gone")
    assert not session_retention._owe_missed_chats(chats.store)
    with monkeypatch.context() as patch:
        patch.setattr(_index_scrub, "STEP_PAGES", 1)
        index_pass.clear_index(chats.home / "lcm.db", 0, 1e9)
    assert _meta(chats, index_pass.INDEX_SCRUB_PASS) and _in_index(chats, "heron")
    began = _meta(chats, index_pass._BEGAN_AT)
    chats.delete("later")
    housekeeping_settled_results()
    assert _meta(chats, index_pass.INDEX_SCRUB_PASS) is None and _meta(chats, index_pass._BEGAN_AT) == began
    assert not _in_index(chats, "heron") and _meta(chats, index_pass.INDEX_SCRUB_DUE)
    _a_week_later(chats)
    housekeeping_settled_results()
    assert not _in_index(chats, "quokka") and _meta(chats, index_pass.INDEX_SCRUB_DUE) is None


@pytest.mark.parametrize("spec", [build_message_fts_spec(), build_nodes_fts_spec()], ids=lambda spec: spec.table_name)
def test_no_merge_touches_the_indexes_while_one_is_being_rebuilt(chats, spec):
    from plugins.context_engine.lcm import fts_rebuild
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    conn = chats.engine._store.connection
    fts_rebuild._put(conn, fts_rebuild._stamp_key(spec), time.time())
    conn.commit()
    housekeeping_settled_results()
    assert _in_index(chats, "heron") and _meta(chats, index_pass._BEGAN_AT) is None
    conn.execute("DELETE FROM metadata WHERE key = ?", (fts_rebuild._stamp_key(spec),))
    conn.commit()
    housekeeping_settled_results()
    assert not _in_index(chats, "heron")


@pytest.mark.parametrize("spec", [build_message_fts_spec(), build_nodes_fts_spec()], ids=lambda spec: spec.table_name)
def test_no_merge_touches_the_indexes_while_one_is_damaged(chats, spec):
    from plugins.context_engine.lcm.db_bootstrap import _clear_integrity_failed, _record_integrity_failed
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    conn = chats.engine._store.connection
    _record_integrity_failed(conn, spec, detail="a test")
    conn.commit()
    housekeeping_settled_results()
    assert _in_index(chats, "heron") and _meta(chats, index_pass._BEGAN_AT) is None
    _clear_integrity_failed(conn, spec)
    conn.commit()
    housekeeping_settled_results()
    assert not _in_index(chats, "heron")


def _with_common_word(chats, session_id, word):
    """One word that fills index pages, in rows of two commits, so in two segments at first."""
    for _ in range(2):
        chats.say(session_id, *[f"{word} " * 6000] * 4)


def _commonest(chats):
    return index_pass.longest_word_bytes(chats.engine._store.connection, "messages_fts")


def test_the_commonest_word_is_not_measured_too_small(chats):
    _with_summary(chats, "kept", "bittern", 40)
    before = _commonest(chats)
    _with_common_word(chats, "kept", "heron")
    conn = chats.engine._store.connection
    in_parts = _commonest(chats)
    conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('optimize')")
    conn.commit()
    # 48,000 times the word, a byte each: it is about the same however many segments it is in.
    assert before < 20_000 and 44_000 < _commonest(chats) <= in_parts < 75_000


def test_an_index_with_too_common_a_word_is_left_out_for_a_week(chats, caplog):
    _with_common_word(chats, "kept", "bittern")
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    assert not session_retention._owe_missed_chats(chats.store)
    path = chats.home / "lcm.db"
    for _ in range(3):
        index_pass.clear_index(path, 10, 40_000)
    assert _in_index(chats, "heron") == {"messages_fts"}, "the other index is merged all the same"
    said = [record.getMessage() for record in caplog.records if record.levelname == "WARNING"]
    assert len(said) == 1 and "search index messages_fts" in said[0] and "over the limit of 0.0 MB" in said[0]
    _a_week_later(chats)
    index_pass.clear_index(path, 10, 40_000)
    assert sum("search index messages_fts" in record.getMessage() for record in caplog.records) == 2
    _a_week_later(chats)
    index_pass.clear_index(path, 10, 1e9)
    assert not _in_index(chats, "heron") and _meta(chats, index_pass._LEFT_OUT) is None
    _a_week_later(chats)
    index_pass.clear_index(path, 10, 0)
    assert _meta(chats, index_pass._LEFT_OUT) is None, "nothing is due"
    _sound(chats)


def test_the_forget_half_goes_on_when_no_index_may_be_merged(chats, monkeypatch):
    _with_summary(chats, "gone", "heron")
    _delete_unseen(chats, monkeypatch, "gone")
    monkeypatch.setattr(index_pass, "longest_word_bytes", lambda *_a: int(1e12))
    for _ in range(3):
        housekeeping_settled_results()
    assert chats.rows("gone") == 0 and not chats.summaries()
    assert _in_index(chats, "heron") == {"messages_fts", "nodes_fts"} and _meta(chats, index_pass.INDEX_SCRUB_PASS) is None


@pytest.mark.parametrize("setting, rows_left", [("weekly_cleanup: false", 12), ("weekly_cleanup_max_word_mb: 0", 0)])
def test_the_weekly_work_can_be_switched_off(chats, monkeypatch, setting, rows_left):
    from plugins.context_engine.lcm.config import LCMConfig
    _with_summary(chats, "gone", "heron")
    _with_summary(chats, "gone now", "quokka")
    _delete_unseen(chats, monkeypatch, "gone")
    config = chats.home / "config.yaml"
    as_it_was = config.read_text(encoding="utf-8")
    config.write_text(f"{as_it_was}lcm:\n  {setting}\n", encoding="utf-8")
    assert LCMConfig.from_env().ignored_config_yaml_lcm_keys == []
    chats.delete("gone now")
    assert chats.rows("gone now") == 0 and _meta(chats, index_pass.INDEX_SCRUB_DUE)
    for _ in range(3):
        housekeeping_settled_results()
    assert chats.rows("gone") == rows_left
    assert _in_index(chats, "heron") == _in_index(chats, "quokka") == {"messages_fts", "nodes_fts"}
    assert _meta(chats, index_pass._BEGAN_AT) is None


def test_the_limit_is_read_from_the_config(chats, monkeypatch):
    chats.say("kept", "the bittern")  # the gateway looks at the stores that are open
    limits = []
    monkeypatch.setattr(index_pass, "clear_index", lambda _path, _budget, most: limits.append(most))
    config = chats.home / "config.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "lcm:\n  weekly_cleanup_max_word_mb: 7\n", encoding="utf-8")
    housekeeping_settled_results()
    assert limits == [7e6]


def test_no_pass_begins_while_the_rows_of_a_delete_are_still_going(chats):
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    due = chats.store.maintenance.context_forget_due()
    clean = chats.store.state_meta.get(session_retention.CONTEXT_FORGET_PROGRESS)
    chats.store.state_meta.set(session_retention.CONTEXT_FORGET_PROGRESS,
                               json.dumps(dict.fromkeys(due.values(), session_retention._A_LOT)))
    session_retention.weekly_context_cleanup(chats.store)
    assert _meta(chats, index_pass._BEGAN_AT) is None and _in_index(chats, "heron")
    chats.store.state_meta.set(session_retention.CONTEXT_FORGET_PROGRESS, clean)
    session_retention.weekly_context_cleanup(chats.store)
    assert not _in_index(chats, "heron")


@pytest.mark.parametrize("what", ["messages", "a summary"])
def test_messages_and_summaries_each_make_a_pass_due(chats, what):
    chats.say("gone", *["the heron"] * (what == "messages"))
    if what == "a summary":
        chats.summarize("gone", "the heron", [])
    assert _meta(chats, index_pass.INDEX_SCRUB_DUE) is None
    chats.delete("gone")
    assert _meta(chats, index_pass.INDEX_SCRUB_DUE)


def test_a_step_neither_checkpoints_in_its_commit_nor_waits_long_and_a_failed_one_leaves_nothing(chats, monkeypatch):
    from persistence.sqlite.housekeeping import _side_index_scrub, maintenance
    from sqlite_support import is_sqlite_wal_reset_vulnerable
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    seen = {}

    def fails(conn, *_args):
        seen.update({name: conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("wal_autocheckpoint", "busy_timeout")})
        seen["conn"] = conn
        conn.execute("DELETE FROM metadata")
        with closing(sqlite3.connect(chats.home / "lcm.db", timeout=0)) as other, pytest.raises(sqlite3.OperationalError):
            other.execute("BEGIN IMMEDIATE")
        raise sqlite3.DatabaseError("a test")

    closed = _side_index_scrub._SideFile.close

    def close(self):
        seen["open"] = self._conn.in_transaction
        closed(self)

    with monkeypatch.context() as patch:
        patch.setattr(_side_index_scrub, "scrub_index_step", fails)
        patch.setattr(_side_index_scrub._SideFile, "close", close)
        with pytest.raises(sqlite3.DatabaseError, match="a test"):
            index_pass.clear_index(chats.home / "lcm.db", 10, 1e9)
    assert seen["busy_timeout"] == maintenance._INDEX_SCRUB_PATIENCE_S * 1000 and seen["open"] is False
    assert seen["wal_autocheckpoint"] == 0 or is_sqlite_wal_reset_vulnerable()
    assert _meta(chats, index_pass.INDEX_SCRUB_DUE) and _meta(chats, index_pass._BEGAN_AT) is None


def test_a_busy_store_loses_no_week(chats):
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    with closing(sqlite3.connect(chats.home / "lcm.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        housekeeping_settled_results()
        other.execute("ROLLBACK")
    assert _meta(chats, index_pass._BEGAN_AT) is None and _in_index(chats, "heron")
    housekeeping_settled_results()
    assert not _in_index(chats, "heron")


def test_chats_deleted_without_a_note_go_and_no_others(chats, monkeypatch):
    for session_id in ("in lcm.db", "moved", "back", "kept", "pruned"):
        _with_summary(chats, session_id, "heron" if session_id in ("in lcm.db", "moved") else "bittern")
    chats.move("moved")
    chats.store.sessions.end("pruned", "done")
    assert chats.store.maintenance.prune_sessions(older_than_days=0, media_root=str(chats.home / "media")).deleted_ids
    _delete_unseen(chats, monkeypatch, "in lcm.db", "moved", "back")
    raw_holder(chats.store)._execute_write(
        lambda conn: conn.execute("INSERT INTO sessions(id, source, started_at) VALUES('back', 'cli', 1)"))
    assert not chats.store.maintenance.context_forget_due()

    for _ in range(4):
        housekeeping_settled_results()

    assert chats.moved() == {} and {sid: chats.rows(sid) for sid in ("in lcm.db", "back", "kept", "pruned")} == {
        "in lcm.db": 0, "back": 12, "kept": 12, "pruned": 12}
    assert chats.summaries() == {"all about one bittern"} and not _in_index(chats, "heron")
    noted = chats.engine._store.connection.execute("SELECT COUNT(*) FROM lcm_deleted_messages").fetchone()[0]
    assert noted == 24, "whose each removed message was is on record, as after any delete"


def test_a_chat_pruned_after_it_came_back_keeps_its_history(chats):
    _with_summary(chats, "back", "heron")
    chats.delete("back")
    chats.store.maintenance.settle_context_forget(chats.store.maintenance.context_forget_due())
    raw_holder(chats.store)._execute_write(
        lambda conn: conn.execute("INSERT INTO sessions(id, source, started_at) VALUES('back', 'cli', 1)"))
    _with_summary(chats, "back", "bittern")
    chats.store.sessions.end("back", "done")
    assert chats.store.maintenance.prune_sessions(older_than_days=0, media_root=str(chats.home / "media")).deleted_ids
    for _ in range(3):
        housekeeping_settled_results()
    assert chats.rows("back") == 12 and chats.summaries() == {"all about one bittern"}
    raw_holder(chats.store)._execute_write(
        lambda conn: conn.execute("INSERT INTO sessions(id, source, started_at) VALUES('back', 'cli', 1)"))
    chats.delete("back")
    assert chats.store.maintenance.deleted_chats() == ("back",) and chats.rows("back") == 0


def _comes_back(chats, session_id, source="cli"):
    raw_holder(chats.store)._execute_write(
        lambda conn: conn.execute("INSERT INTO sessions(id, source, started_at) VALUES(?, ?, 1)", (session_id, source)))


def _prune(chats, session_id):
    chats.store.sessions.end(session_id, "done")
    assert chats.store.maintenance.prune_sessions(older_than_days=0, media_root=str(chats.home / "media")).deleted_ids


@pytest.mark.parametrize("source", ["cli", "bot_room"])  # the fence of a pruned bot_room id never ages out
def test_another_chats_cleanup_leaves_a_chat_that_came_back_and_was_pruned(chats, monkeypatch, source):
    """Its deleted text left a summary shared with a living chat, so every later delete looks at it again."""
    shared = chats.say("back", "the heron") + chats.say("kept", "the bittern")
    chats.summarize("back", "of both", shared)
    chats.delete("back")
    chats.store.maintenance.settle_context_forget(chats.store.maintenance.context_forget_due())
    assert chats.engine._store.connection.execute("SELECT session_id FROM lcm_deleted_chats").fetchall() == [("back",)]
    _comes_back(chats, "back", source)
    _with_summary(chats, "back", "bittern")
    _prune(chats, "back")
    _with_summary(chats, "gone", "heron")
    _delete_unseen(chats, monkeypatch, "gone")
    for _ in range(3):
        housekeeping_settled_results()
    assert chats.rows("gone") == 0 and chats.rows("back") == 12
    assert chats.summaries() == {"of both", "all about one bittern"}


def test_a_chat_that_comes_back_and_is_pruned_during_the_weekly_look_keeps_its_history(chats, monkeypatch):
    _with_summary(chats, "back", "heron")
    _delete_unseen(chats, monkeypatch, "back")
    found = chats.store.maintenance.deleted_chats()
    _comes_back(chats, "back")
    _with_summary(chats, "back", "bittern")
    _prune(chats, "back")
    chats.store.maintenance.owe_context_forget(found)
    for _ in range(3):
        housekeeping_settled_results()
    assert chats.rows("back") == 24 and "all about one bittern" in chats.summaries()


def test_a_copied_homes_deletes_do_not_reach_the_active_homes_store(chats, tmp_path):
    copy = tmp_path / "copy"
    copy.mkdir()
    _with_summary(chats, "a", "bittern")
    with open_persistence(profile_scope(home=copy)) as store:
        store.sessions.create(NewSession(session_id="a", source="cli"))
        assert store.sessions.delete("a", media_root=str(copy / "media"))
        store.maintenance.settle_deletes(["a"])
        store.maintenance.settle_context_forget(store.maintenance.context_forget_due())
        assert store.maintenance.deleted_chats() == ("a",)
        for _ in range(3):
            housekeeping_settled_results()
    assert chats.rows("a") == 12 and chats.summaries() == {"all about one bittern"}


@pytest.mark.parametrize("both_linked", [True, False])
@pytest.mark.parametrize("also_here", [True, False])
def test_nothing_goes_from_an_archive_that_may_be_another_profiles(chats, tmp_path, monkeypatch, also_here, both_linked):
    _with_summary(chats, "a", "bittern")
    chats.move("a")
    theirs = tmp_path / "lcm-archive.db"
    (chats.home / "lcm-archive.db").rename(theirs)
    (chats.home / "lcm-archive.db").symlink_to(theirs)
    if also_here:
        chats.say("a", "the heron")
    if both_linked:
        chats.engine.shutdown()
        (chats.home / "lcm.db").rename(tmp_path / "lcm.db")
        (chats.home / "lcm.db").symlink_to(tmp_path / "lcm.db")
    _delete_unseen(chats, monkeypatch, "a")
    for _ in range(3):
        housekeeping_settled_results()
    assert len(chats.moved()["a"]) == 12


def test_a_relative_store_path_is_cleared_too(chats, monkeypatch):
    _with_summary(chats, "gone", "heron")
    monkeypatch.chdir(chats.home)
    monkeypatch.setenv("LCM_DATABASE_PATH", "lcm.db")
    chats.delete("gone")
    housekeeping_settled_results()
    assert not _in_index(chats, "heron")


def test_the_look_for_missed_chats_takes_one_at_a_time_and_ends(chats, monkeypatch):
    """A summary whose sources are nowhere stays, so its chat is found by every look: once in each."""
    names = [f"chat{n}" for n in range(3)]
    for name in names:
        chats.say(name, "the heron")
        chats.summarize(name, f"of {name}", [987654])
    _delete_unseen(chats, monkeypatch, *names)
    left = []
    for _ in range(5):
        housekeeping_settled_results()
        left.append(sum(chats.rows(name) for name in names))
    assert left == [3, 2, 1, 0, 0] and "after" not in json.loads(chats.store.state_meta.get(session_retention.CONTEXT_SWEEP))
    assert chats.summaries() == {f"of {name}" for name in names} and not _in_index(chats, "heron") - {"nodes_fts"}


def test_words_of_a_chat_that_an_older_release_deleted_go_in_the_first_pass(chats, monkeypatch):
    _with_summary(chats, "gone", "heron")
    chats.delete("gone")
    conn = chats.engine._store.connection
    conn.execute("DELETE FROM metadata WHERE key = ?", (index_pass.INDEX_SCRUB_DUE,))
    conn.commit()
    chats.store.maintenance.settle_context_forget(chats.store.maintenance.context_forget_due())
    assert _in_index(chats, "heron")
    housekeeping_settled_results()
    assert not _in_index(chats, "heron")
