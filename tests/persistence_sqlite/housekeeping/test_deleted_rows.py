"""A large chat's delete: the chat is gone at once, and its message rows leave in short writes that any process finishes."""
import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.authority.admissions import ActiveReplace
from persistence.conversation.messages import NewMessage, ReplaceMode, RewindTargetUnavailable
from persistence.conversation.sessions import NewSession
from persistence.sqlite.conversation._store import deleted_rows
from persistence.sqlite.conversation._store.messages import message_count
from persistence_assembly import open_persistence, profile_scope
from session_retention import after_sessions_removed, finish_deletes, prune_with_cleanup, session_gone
from tests.fixtures.storage_holder import raw_holder

REPO = Path(__file__).resolve().parents[3]
SPILLED = "/x/cache/spillover/heron_0123456789abcdef.txt"


def _chat(store, session_id, word, messages=12, tail=""):
    store.sessions.create(NewSession(session_id=session_id, source="cli"))
    store.messages.replace_transcript(session_id, [
        NewMessage(role=("user", "assistant")[n % 2], content=f"the {word} number {n} walked past{tail}")
        for n in range(messages)], ReplaceMode.DESTRUCTIVE)


@pytest.fixture
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _chat(store, "kept", "bittern")
        yield store


def _delete(store, home, session_id="gone"):
    """The verb alone: the chat is gone, its rows are still there and nobody outside the store was told."""
    assert store.sessions.delete(session_id, media_root=str(home / "media")) == (session_id,)


def _assert_whole(home, gone="heron"):
    """No row, mark or indexed word of the deleted chat is left, and the file and both indexes agree with the messages."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='gone'").fetchone() == (0,)
        assert conn.execute("SELECT key FROM state_meta WHERE key GLOB 'delete.rows.*'").fetchall() == []
        for index in ("messages_fts", "messages_fts_trigram"):
            conn.execute(f"INSERT INTO {index}({index}, rank) VALUES('integrity-check', 1)")
            assert conn.execute(f"SELECT COUNT(*) FROM {index} WHERE {index} MATCH ?", (gone,)).fetchone() == (0,)


def test_no_write_of_a_large_delete_holds_the_lock_for_long(store, tmp_path, monkeypatch):
    """Measured in CPU seconds, so that a busy machine does not fail it: in one write this delete takes nearly 3."""
    _chat(store, "gone", "heron", messages=1000, tail=" " + " ".join(f"{n * 7919:x}" for n in range(400)))
    holder, held = raw_holder(store), []
    write = holder._execute_write

    def timed(fn, *args, **kwargs):
        def measured(conn):
            began = time.thread_time()
            try:
                return fn(conn)
            finally:
                held.append(time.thread_time() - began)
        return write(measured, *args, **kwargs)
    monkeypatch.setattr(holder, "_execute_write", timed)
    _delete(store, tmp_path)
    while store.maintenance.drop_deleted_rows(budget_s=60) is False:
        pass
    assert max(held) < 0.5
    _assert_whole(tmp_path)


def test_no_read_finds_a_deleted_chat_whose_rows_are_still_there(store, tmp_path):
    _chat(store, "gone", "heron")
    ids = store.messages.active_message_ids("gone")
    _delete(store, tmp_path)
    assert raw_holder(store)._read_one("SELECT COUNT(*) FROM messages WHERE session_id='gone'")[0] == len(ids)
    messages = store.messages
    found = [
        messages.read_transcript("gone"), messages.read_conversation("gone"), messages.read_resume_conversations("gone"),
        messages.read_resume_with_prefix("gone"), messages.read_session_timeline("gone"), messages.read_around("gone", ids[3]),
        messages.read_anchored_view("gone", ids[3]), messages.read_prompt_page("gone", ids[2]),
        messages.read_display_message("gone", ids[2]), messages.latest_dialogue_message("gone"),
        messages.get_messages_by_ids("gone", ids), messages.transcript_segment_page("gone", latest=True, after=None, count=50),
        messages.transcript_handoff_rows(ids, ["gone"]), store.search.search_messages("heron", limit=50),
        store.search.search_messages("ero", limit=50), list(store.maintenance.export_all()),
    ]
    assert "heron" not in repr(found) and "bittern" in repr(found)


def test_every_answer_about_a_deleted_chat_is_the_same_before_and_after_its_rows_go(store, tmp_path):
    _chat(store, "gone", "heron")
    messages, holder = store.messages, raw_holder(store)
    ids = messages.active_message_ids("gone")
    facts = json.dumps({"gateway_input_owner": "o", "flag": True})
    holder._execute_write(lambda conn: conn.execute(
        "UPDATE messages SET platform_message_id='p', display_metadata=? WHERE id=?", (facts, ids[2])))
    reads = {
        "message_count": lambda: message_count(holder, "gone"),
        "active_message_ids": lambda: messages.active_message_ids("gone"),
        "active_watermark": lambda: messages.active_watermark("gone"),
        "display_count": lambda: messages.display_count("gone"),
        "conversation_revision": lambda: messages.conversation_revision("gone", include_lineage=True),
        "transcript_cursor_state": lambda: messages.transcript_cursor_state("gone", ids[5], ["gone"]),
        "assert_resume_safe": lambda: messages.assert_resume_safe("gone", max_messages=100),
        "latest_row_id": lambda: messages.latest_row_id("gone"),
        "message_role": lambda: messages.message_role("gone", ids[2]),
        "resolve_active_row_id": lambda: messages.resolve_active_row_id("gone", ids[2]),
        "message_storage_state": lambda: messages.message_storage_state(ids[2]),
        "plan_user_turn_rewind": lambda: messages.plan_user_turn_rewind("gone", 1),
        "has_platform_message_id": lambda: messages.has_platform_message_id("gone", "p"),
        "knows_platform_message_id": lambda: messages.knows_platform_message_id("p", unless_flag="other"),
        "active_user_row_ids_flagged": lambda: messages.active_user_row_ids_flagged("gone", "p", "flag"),
        "has_gateway_input_owner": lambda: messages.has_gateway_input_owner("gone", "o"),
        "gateway_input_owner_row": lambda: messages.gateway_input_owner_row("gone", "o"),
        "user_message_contains": lambda: messages.user_message_contains(["gone"], "heron"),
    }

    def answers():
        found = {}
        for name, read in reads.items():
            try:
                found[name] = read()
            except RewindTargetUnavailable as exc:
                found[name] = str(exc)
        return found
    live = answers()
    _delete(store, tmp_path)
    pending = answers()
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    gone = answers()
    assert pending == gone
    assert [name for name in reads if live[name] == gone[name]] == []  # each read did find the live chat


def test_the_id_stays_taken_until_the_rows_are_gone(store, tmp_path):
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    peer = {"source": "telegram", "session_key": "k", "chat_id": "c", "chat_type": "dm"}
    store.routing.record_session_peer("gone", **peer)
    assert store.sessions.get("gone") is None
    with pytest.raises(sqlite3.IntegrityError, match="still being removed"):
        raw_holder(store)._execute_write(
            lambda conn: conn.execute("INSERT INTO sessions(id, source, started_at) VALUES('gone', 'cli', 1)"))
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    _assert_whole(tmp_path)


def test_the_gateways_tick_finishes_the_delete_and_keeps_what_the_rows_pointed_at(store, tmp_path):
    _chat(store, "gone", "heron", tail=f" <persisted-output> {SPILLED}")
    _delete(store, tmp_path)
    noted = "gateway.spillover.retired.v1." + SPILLED.rsplit("/", 1)[1]
    with raw_holder(store)._read_ctx() as conn:
        assert conn.execute("SELECT 1 FROM state_meta WHERE key=?", (noted,)).fetchone() is None
    store.maintenance.drop_deleted_rows(budget_s=0)
    assert raw_holder(store).get_meta_committed(noted) is not None
    housekeeping_settled_results()
    assert store.maintenance.drop_deleted_rows(budget_s=0) is None
    assert finish_deletes(store)
    _assert_whole(tmp_path)
    assert b"heron" not in (tmp_path / "state.db").read_bytes().replace(b"heron_0123456789abcdef", b"")


def test_a_prune_and_a_bulk_delete_leave_no_rows(store, tmp_path):
    for n in range(3):
        _chat(store, f"old {n}", "heron")
        store.sessions.end(f"old {n}", "done")
    _chat(store, "gone", "heron")
    removed = store.sessions.delete_many(["gone"], media_root=str(tmp_path / "media")).removed_ids
    after_sessions_removed(store, tmp_path, removed, reason="delete")
    assert prune_with_cleanup(store, tmp_path, None, older_than_days=0, media_root=str(tmp_path / "media")).count == 3
    assert store.maintenance.drop_deleted_rows(budget_s=0) is None
    _assert_whole(tmp_path)


KILLED = """
    import os, signal, sys, time
    import session_retention
    from persistence.sqlite.conversation._store import deleted_rows as rows
    from persistence_assembly import open_persistence, profile_scope
    def die(*_a, **_k): os.kill(os.getpid(), signal.SIGKILL)
    rows.STEP_S, point, step, calls = 0, sys.argv[2], rows._step, [0]
    if point == "after the chat is gone":
        session_retention._tell = die
    def counted(conn, limit_s, run):
        calls[0] += 1
        done = step(conn, limit_s, run)
        if calls[0] == 5 and point == "inside a step":
            die()
        if calls[0] == 6 and point == "between two steps":
            conn.execute("COMMIT")
            die()
        return done
    rows._step = counted
    with open_persistence(profile_scope(home=__import__("pathlib").Path(sys.argv[1]))) as store:
        removed = store.sessions.delete("gone", media_root=sys.argv[1] + "/media")
        session_retention.after_sessions_removed(store, sys.argv[1], removed, reason="delete")
"""


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
@pytest.mark.parametrize("point, left", [("after the chat is gone", 40), ("inside a step", 36), ("between two steps", 34)])
def test_a_killed_delete_is_finished_by_the_next_process(tmp_path, point, left):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _chat(store, "kept", "bittern")
        _chat(store, "gone", "heron", messages=40)
    killed = subprocess.run([sys.executable, "-c", textwrap.dedent(KILLED), str(tmp_path), point], cwd=REPO,
                            env={**os.environ, "HERMES_HOME": str(tmp_path)}, capture_output=True, text=True, timeout=120)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='gone'").fetchone() == (left,)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        assert store.messages.read_transcript("gone") == () and store.search.search_messages("heron", limit=5) == ()
        assert store.maintenance.drop_deleted_rows(budget_s=60)
        assert len(store.messages.read_transcript("kept")) == 12
    _assert_whole(tmp_path)


def test_a_busy_store_or_a_short_budget_leaves_the_rest_to_the_next_call(store, tmp_path, monkeypatch):
    monkeypatch.setattr(deleted_rows, "_PATIENCE_S", 0.05)
    monkeypatch.setattr(deleted_rows, "STEP_S", 0)
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert store.maintenance.drop_deleted_rows(budget_s=1) is False
        other.execute("ROLLBACK")
    assert store.maintenance.drop_deleted_rows(budget_s=0) is False
    assert not finish_deletes(store, rows_budget_s=0)
    assert store.maintenance.drop_deleted_rows(budget_s=60) is True
    _assert_whole(tmp_path)


def test_a_recovered_store_does_not_bring_the_chat_back(store, tmp_path):
    from persistence.sqlite.admin._recovery import recover_session_database
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    store.close()
    (out := tmp_path / "out").mkdir()
    recover_session_database(tmp_path / "state.db", out / "state.db", allow_partial=True)
    with closing(sqlite3.connect(out / "state.db")) as conn:
        assert [row[0] for row in conn.execute("SELECT id FROM sessions")] == ["kept"]
    _assert_whole(out)


@pytest.mark.parametrize("partial", [False, True])
def test_a_store_with_an_unfinished_delete_is_recovered_as_healthy(store, tmp_path, partial):
    from persistence.sqlite.admin._recovery import recover_session_database
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    store.close()
    (out := tmp_path / "out").mkdir()
    verified = recover_session_database(tmp_path / "state.db", out / "state.db", allow_partial=partial)["verification"]
    assert (verified["healthy"], verified["errors"], verified["loss_detected"]) == (True, [], False)
    assert verified["table_counts"]["messages"] == 12
    _assert_whole(out)


# ── what is outside the store ─────────────────────────────────────────────────


@pytest.fixture
def lcm_home(tmp_path, monkeypatch):
    """A profile whose context engine keeps a copy of the chat, and the snapshot of a delegation of it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("context:\n  engine: lcm\n")
    from plugins.context_engine.lcm.config import LCMConfig
    from plugins.context_engine.lcm.engine import LCMEngine
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(tmp_path))
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for session_id, word in (("kept", "bittern"), ("gone", "heron")):
            _chat(store, session_id, word)
            engine._store.append(session_id, {"role": "user", "content": f"the {word} password"}, source="cli")
    engine.shutdown()
    (tmp_path / "spawn-trees/gone").mkdir(parents=True)
    (tmp_path / "spawn-trees/gone/a.json").write_text(json.dumps({"session_id": "gone", "goal": "heron"}))
    return tmp_path


def _in_the_engine(home):
    with closing(sqlite3.connect(home / "lcm.db")) as conn:
        return {row[0] for row in conn.execute("SELECT session_id FROM messages")}


def _told_outside(home):
    return _in_the_engine(home) == {"kept"} and not (home / "spawn-trees/gone").exists()


def _by_mutation(store, home):
    from persistence.authority import runtime as rt
    epoch = store.runtime.begin_epoch(instance_id="test")
    row = store.sessions.get("gone")
    outcome = store.runtime.mutate(epoch, principal_id="owner", session_id="gone", request_id="r", expected_revision=row.runtime_revision,
                                   expected_generation=row.runtime_generation, command=rt.Delete(), owner=None, media_root=str(home / "media"))
    session_gone(store, outcome.gone, primary="gone")


def _by_id(store, home):
    after_sessions_removed(store, home, store.sessions.delete("gone", media_root=str(home / "media")), reason="delete")


def _in_bulk(store, home):
    removed = store.sessions.delete_many(["gone"], media_root=str(home / "media")).removed_ids
    after_sessions_removed(store, home, removed, reason="delete")


@pytest.mark.parametrize("delete", [_by_id, _in_bulk, _by_mutation])
def test_the_context_engine_forgets_the_chat_before_its_rows_go(lcm_home, monkeypatch, delete):
    from hermes_cli import lifecycle
    seen, at_the_hook = [], []
    monkeypatch.setattr(lifecycle, "invoke_hook", lambda *_a, **_k: at_the_hook.append(_in_the_engine(lcm_home)))
    with open_persistence(profile_scope(home=lcm_home)) as store:
        step = deleted_rows._step

        def first_look(conn, limit_s, run):
            seen.append((_told_outside(lcm_home), conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='gone'").fetchone()[0]))
            return step(conn, limit_s, run)
        monkeypatch.setattr(deleted_rows, "_step", first_look)
        delete(store, lcm_home)
        assert at_the_hook == [{"kept"}]  # loading the plugins for it can take seconds
        assert seen[0] == (True, 12) and store.maintenance.owed_deletes() == ()
    _assert_whole(lcm_home)


STOPPED = """
    import os, signal, sys
    from pathlib import Path
    import session_retention
    from plugins import context_engine
    from persistence_assembly import open_persistence, profile_scope
    from hermes_cli import sessions_cmd
    home, point, how = Path(sys.argv[1]), sys.argv[2], getattr(signal, sys.argv[3])
    def stop(*_a, **_k): os.kill(os.getpid(), how)
    if point == "before the hooks":
        session_retention.emit_session_deleted = stop
    elif point == "inside the hooks":
        context_engine.forget_sessions = stop
    else:
        session_retention._remove_spawn_trees = stop
    with open_persistence(profile_scope(home=home)) as store:
        sessions_cmd._delete(store, "gone")
"""


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
@pytest.mark.parametrize("point, how", [("before the hooks", "SIGKILL"), ("inside the hooks", "SIGKILL"),
                                        ("inside the hooks", "SIGINT"), ("after the engine's", "SIGKILL")])
def test_the_next_tick_of_any_process_runs_the_hooks_a_stopped_delete_did_not(lcm_home, point, how):
    stopped = subprocess.run([sys.executable, "-c", textwrap.dedent(STOPPED), str(lcm_home), point, how], cwd=REPO,
                             env={**os.environ, "HERMES_HOME": str(lcm_home)}, capture_output=True, text=True, timeout=120)
    assert stopped.returncode != 0 and not _told_outside(lcm_home), stopped.stderr
    with open_persistence(profile_scope(home=lcm_home)) as store:
        assert store.sessions.get("gone") is None
        housekeeping_settled_results()
        assert _told_outside(lcm_home) and store.maintenance.owed_deletes() == ()
    _assert_whole(lcm_home)


def test_a_late_hook_leaves_a_chat_that_took_a_pruned_id_again_alone(store, tmp_path, monkeypatch):
    import session_retention
    told = []
    monkeypatch.setattr(session_retention, "emit_session_deleted", lambda _home, ids, **kw: told.append((tuple(ids), kw["reason"])) or True)
    for name in ("old", "older"):
        _chat(store, name, "heron")
        store.sessions.end(name, "done")
    assert len(store.maintenance.prune_sessions(older_than_days=0, media_root=str(tmp_path / "media")).deleted_ids) == 2
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "INSERT INTO sessions(id, source, started_at) VALUES('old', 'api_server', 1)"))
    finish_deletes(store)
    assert [(set(ids), reason) for ids, reason in told if ids] == [({"older"}, "prune")]
    assert store.maintenance.owed_deletes() == ()


@pytest.mark.parametrize("note", ["{half", b"\xff\xfe", "[]", '{"ids": "kept", "reason": "delete", "primary": null}',
                                  '{"ids": ["kept", 7], "reason": "delete", "primary": null}', '{"ids": ["a\\u0000b"], "reason": "delete"}'])
def test_a_note_that_cannot_be_read_holds_up_no_other_delete_and_is_named_once(lcm_home, caplog, note):
    key = deleted_rows.OWED_HOOKS_PREFIX + "0"  # before any other
    with open_persistence(profile_scope(home=lcm_home)) as store:
        raw_holder(store)._execute_write(lambda conn: conn.execute(
            "INSERT INTO state_meta(key, value) VALUES(?, CAST(? AS TEXT))", (key, note)))
        _delete(store, lcm_home)
        for _tick in range(3):
            housekeeping_settled_results()
        assert _told_outside(lcm_home) and store.maintenance.owed_deletes() == ()
        assert store.sessions.get("kept") is not None
        assert len([r for r in caplog.records if r.levelname == "WARNING" and key in r.getMessage()]) == 1
    _assert_whole(lcm_home)


def test_what_the_context_engine_still_holds_goes_before_the_rows_are_all_gone(lcm_home, monkeypatch):
    """The rows of a long chat take many ticks: the engine's copy, which a search returns, does not wait for them."""
    import session_retention
    from plugins import context_engine
    monkeypatch.setattr(deleted_rows, "STEP_S", 0)
    monkeypatch.setattr(session_retention, "CALLER_ROWS_BUDGET_S", 0)

    def busy(*_a, **_k):
        raise OSError("busy")
    with open_persistence(profile_scope(home=lcm_home)) as store:
        with monkeypatch.context() as patched:
            patched.setattr(context_engine, "forget_sessions", busy)
            _by_id(store, lcm_home)
        assert "gone" in _in_the_engine(lcm_home) and store.maintenance.owed_deletes() == ()
        assert finish_deletes(store, rows_budget_s=0) is False
        assert _in_the_engine(lcm_home) == {"kept"} and _rows(store)["gone"] > 0


# ── the files a deleted chat's messages point at ──────────────────────────────


def _archive(home, name):
    (path := home / "cache/spillover" / name).parent.mkdir(parents=True, exist_ok=True)
    path.write_text("the heron walked past")
    return path


def _points_at(*paths):
    return "".join(f" <persisted-output> {path}" for path in paths)


@pytest.fixture
def slow_rows(monkeypatch):
    """One message a call: the rows of a deleted chat stay for many ticks."""
    import session_retention
    monkeypatch.setattr(deleted_rows, "STEP_S", 0)
    monkeypatch.setattr(session_retention, "CALLER_ROWS_BUDGET_S", 0)


@pytest.mark.parametrize("delete", [_by_id, _in_bulk, _by_mutation])
def test_the_files_of_a_deleted_chat_go_before_its_rows(store, tmp_path, monkeypatch, slow_rows, delete):
    from gateway.session_ingress_media import native_inputs_root
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    own, shared = _archive(tmp_path, "own.txt"), _archive(tmp_path, "shared.txt")
    (image := native_inputs_root() / ("a" * 64) / "heron.png").parent.mkdir(parents=True)
    image.write_bytes(b"x")
    store.messages.append("kept", NewMessage(role="user", content=f"see{_points_at(shared)}"))
    _chat(store, "gone", "heron", tail=f"{_points_at(own, shared)} {image}")
    store.admissions.record_retired_media([{"path": str(image), "sha256": "a" * 64, "size": 1}])  # as a retired admission leaves it
    delete(store, tmp_path)
    assert _rows(store)["gone"] >= 10 and store.maintenance.owed_deletes() == ()
    assert not own.exists() and not image.exists() and shared.exists()
    while store.maintenance.drop_deleted_rows(budget_s=60) is False:
        pass
    assert store.admissions.retired_candidates("spillover") == []  # the rows did not note them again: that costs a scan
    _assert_whole(tmp_path)


def test_the_next_tick_removes_the_files_a_killed_delete_did_not(store, tmp_path, slow_rows):
    own = _archive(tmp_path, "own.txt")
    _chat(store, "gone", "heron", tail=_points_at(own))
    _delete(store, tmp_path)
    assert own.exists() and finish_deletes(store, rows_budget_s=0) is False
    assert not own.exists() and _rows(store)["gone"] >= 10


def test_the_files_of_a_chat_that_took_the_id_again_stay(store, tmp_path):
    own = _archive(tmp_path, "own.txt")
    _chat(store, "gone", "heron")
    removed = store.sessions.delete("gone", media_root=str(tmp_path / "media"))
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    raw_holder(store)._execute_write(lambda conn: conn.execute("INSERT INTO sessions(id, source, started_at) VALUES('gone', 'api_server', 1)"))
    store.messages.append("gone", NewMessage(role="user", content=_points_at(own)))
    assert store.maintenance.retire_archives(removed) is False
    after_sessions_removed(store, tmp_path, removed, reason="delete")
    assert own.exists() and store.admissions.retired_candidates("spillover") == []


@pytest.mark.parametrize("until", [60, -60])
@pytest.mark.parametrize("written, copy_of", [("gone", ""), ("fork", "gone")])
def test_the_files_of_a_chat_that_is_being_written_or_copied_stay(store, tmp_path, written, copy_of, until):
    """Its rows carry a deleted chat's mark, and a claim is on them, which the writer of the chat or its copy can still renew."""
    own = _archive(tmp_path, "own.txt")
    _chat(store, "gone", "heron", tail=_points_at(own))
    _delete(store, tmp_path)
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "INSERT INTO state_meta(key, value) VALUES(?, ?)", (f"create.rows.v1:{written}", f"{time.time() + until} {copy_of}")))
    assert store.maintenance.retire_archives(["gone"])
    assert store.admissions.retired_candidates("spillover") == []
    assert len(list(store.messages.spillover_reference_rows())) == 12 and own.exists()


def test_a_branch_keeps_the_files_of_messages_it_has_yet_to_copy_when_its_parent_is_deleted(store, tmp_path, monkeypatch, slow_rows):
    from persistence.sqlite.conversation import messages as writes
    own, other = _archive(tmp_path, "own.txt"), _archive(tmp_path, "other.txt")
    said = [NewMessage(role="user", content=f"the heron {n}") for n in range(5)] + [NewMessage(role="user", content=_points_at(own))]
    store.sessions.create(NewSession(session_id="gone", source="cli"))
    store.messages.replace_transcript("gone", [*said, NewMessage(role="user", content=_points_at(other))], ReplaceMode.DESTRUCTIVE)
    store.sessions.create(NewSession(session_id="branch", source="cli", parent_session_id="gone"))
    append, chunks = writes._append_chunk, []

    def then_deleted(*args, **kwargs):
        written = append(*args, **kwargs)
        chunks.append(written)
        if len(chunks) == 1:
            _by_id(store, tmp_path)
        return written
    monkeypatch.setattr(writes, "_append_chunk", then_deleted)
    store.messages.append_batch("branch", said, chunk_rows=2)
    assert chunks == [2, 2, 2] and _rows(store)["gone"] == 7 and own.exists()
    while finish_deletes(store) is False:
        pass
    assert own.exists() and not other.exists() and _rows(store) == {"kept": 12, "branch": 6}
    assert raw_holder(store)._read_all("SELECT key FROM state_meta WHERE key GLOB 'create.rows.*'") == []


# ── a chat that goes without being deleted ────────────────────────────────────


def _discard(store, home):
    assert store.sessions.discard_unadmitted("gone", media_root=str(home / "media")) == ("gone",)


def _leave(store, home):
    from persistence_assembly import open_profile_repair
    assert open_profile_repair(store.scope, read_only=False).delete_moved_session("gone")


@pytest.mark.parametrize("remove", [_discard, _leave])
def test_a_discarded_or_moved_chat_goes_in_short_writes_and_its_files_stay(store, tmp_path, monkeypatch, remove):
    """The chat it was copied from, or the profile it is in now, names the same files."""
    own = _archive(tmp_path, "own.txt")
    _chat(store, "gone", "heron", tail=_points_at(own))
    with monkeypatch.context() as patched:
        patched.setattr(deleted_rows, "_steps", lambda *_a: (1, False))
        remove(store, tmp_path)
    rows = _rows(store)
    assert sum(rows.values()) == 24  # none was deleted in the write itself
    assert store.sessions.get("gone") is None and store.messages.count_all() == 12
    assert store.messages.read_transcript("gone") == () and store.search.search_messages("heron", limit=5) == ()
    if remove is _discard:  # the first prompt creates it again, and copies the whole seed
        _chat(store, "gone", "heron", tail=_points_at(own))
        assert store.maintenance.drop_deleted_rows(budget_s=60) and _rows(store) == {"kept": 12, "gone": 12}
        remove(store, tmp_path)
    finish_deletes(store)
    assert _rows(store) == {"kept": 12} and own.exists() and store.admissions.retired_candidates("spillover") == []
    _assert_whole(tmp_path)


@pytest.mark.parametrize("remove", [_discard, _leave])
def test_a_discarded_or_moved_chat_is_out_of_the_store_when_the_call_returns(store, tmp_path, remove):
    _chat(store, "gone", "heron")
    remove(store, tmp_path)
    assert _rows(store) == {"kept": 12}
    _assert_whole(tmp_path)


# ── what stops a step ─────────────────────────────────────────────────────────


def _rows(store):
    return dict(tuple(row) for row in raw_holder(store)._read_all("SELECT session_id, COUNT(*) FROM messages GROUP BY 1"))


def test_a_chat_whose_rows_cannot_be_deleted_holds_up_no_other_and_is_named_once(store, tmp_path, caplog):
    _chat(store, "stuck", "heron", messages=3)
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "CREATE TRIGGER no_delete BEFORE DELETE ON messages WHEN old.session_id='stuck' BEGIN SELECT RAISE(ABORT, 'forced'); END"))
    for name in ("gone", "another"):
        _chat(store, name, "heron")
    for name in ("stuck", "gone", "another"):
        _delete(store, tmp_path, name)

    def lines():
        return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "Messages of deleted" in r.getMessage()]
    housekeeping_settled_results()
    assert _rows(store) == {"kept": 12, "stuck": 3}
    assert raw_holder(store).get_meta_committed("fts.scrub.due.v1") is None  # the index pass ran
    for _tick in range(3):
        housekeeping_settled_results()
    assert lines() == []
    for _tick in range(6):
        housekeeping_settled_results()
    line, = lines()
    assert str(tmp_path / "state.db") in line and "forced" in line and "5 tries" in line and "heron" not in line
    raw_holder(store)._execute_write(lambda conn: conn.execute("DROP TRIGGER no_delete"))
    assert finish_deletes(store) and _rows(store) == {"kept": 12}


def test_optimize_stops_while_messages_of_a_deleted_chat_are_left(store, tmp_path, monkeypatch, capsys):
    from session_retention import finish_hooks
    from hermes_cli.sessions_cmd import _finish_rows
    monkeypatch.setattr(deleted_rows, "_PATIENCE_S", 0.05)
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    finish_hooks(store)
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert not _finish_rows(store) and "Nothing was optimized" in capsys.readouterr().out
        other.execute("ROLLBACK")
    assert _finish_rows(store) and capsys.readouterr().out == "" and _rows(store) == {"kept": 12}


def test_the_smallest_chat_goes_first(store, tmp_path, monkeypatch):
    for name, messages in (("a", 30), ("b", 4), ("c", 9)):
        _chat(store, name, "heron", messages=messages)
    store.sessions.delete_many(["a", "b", "c"], media_root=str(tmp_path / "media"))
    monkeypatch.setattr(deleted_rows, "STEP_S", 0)
    left = []
    while store.maintenance.drop_deleted_rows(budget_s=0) is False:
        left.append(tuple(_rows(store).get(name, 0) for name in "bca"))
    assert left == sorted(left, reverse=True) and (0, 9, 30) in left and (0, 0, 30) in left


def test_no_step_runs_while_a_reader_keeps_a_long_log_from_being_emptied(store, tmp_path, monkeypatch):
    from persistence.sqlite.housekeeping import _index_scrub
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    for module in (_index_scrub, deleted_rows):
        monkeypatch.setattr(module, "WAL_BYTES_MAX", 0)
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM messages").fetchone()
        store.messages.append("kept", NewMessage(role="user", content="a later line"))
        assert store.maintenance.drop_deleted_rows(budget_s=60) is False
        assert _rows(store)["gone"] == 12
    assert store.maintenance.drop_deleted_rows(budget_s=60) is True


def test_no_step_runs_on_a_disk_that_is_nearly_full_but_the_first_ones(store, tmp_path, monkeypatch):
    from persistence.sqlite.housekeeping import _index_scrub
    monkeypatch.setattr(deleted_rows, "STEP_S", 0)
    _chat(store, "gone", "heron", messages=2 * deleted_rows.CHECKPOINT_STEPS)
    _chat(store, "small", "heron", messages=3)
    for name in ("gone", "small"):
        _delete(store, tmp_path, name)
    with monkeypatch.context() as full:
        full.setattr(_index_scrub.shutil, "disk_usage", lambda _path: SimpleNamespace(free=_index_scrub.FREE_BYTES_MIN - 1))
        assert store.maintenance.drop_deleted_rows(budget_s=60) is False
        assert "small" not in _rows(store) and _rows(store)["gone"] > deleted_rows.CHECKPOINT_STEPS
    assert store.maintenance.drop_deleted_rows(budget_s=60) is True
    _assert_whole(tmp_path)


def test_a_moved_profile_home_leaves_the_text_of_a_deleted_chat_as_it_was_indexed(store, tmp_path):
    """The rows leave the search indexes by their text: rewritten in between, they would leave other words than they took in."""
    _chat(store, "gone", "heron", tail=" /homes/oldname/notes.txt")
    store.messages.append("kept", NewMessage(role="user", content="see /homes/oldname/notes.txt"))
    _delete(store, tmp_path)
    assert store.profile_identity.rehome_paths({"/homes/oldname": "/homes/newname"}) == 1
    assert "newname" in store.messages.read_transcript("kept")[-1].content
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    _assert_whole(tmp_path)
    _assert_whole(tmp_path, gone="oldname")


def test_a_pass_that_ran_before_the_rows_went_is_due_again_after_them(store, tmp_path):
    """The words of a row leave the index file only in a merge after its delete, and its text the log in a later checkpoint."""
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    while not store.maintenance.scrub_index(budget_s=60):
        pass
    assert store.maintenance.scrub_wal() and not store.maintenance.scrub_due()
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    assert store.maintenance.scrub_due() and raw_holder(store).get_meta_committed("fts.scrub.due.v1") is not None


def test_a_delete_is_refused_while_another_table_names_the_chat(store, tmp_path):
    _chat(store, "gone", "heron")

    def named(conn):
        conn.execute("CREATE TABLE names_it(sid TEXT REFERENCES sessions(id))")
        conn.execute("INSERT INTO names_it VALUES('gone')")
    raw_holder(store)._execute_write(named)
    with pytest.raises(Exception, match="names_it.sid names a deleted session"):
        store.sessions.delete("gone", media_root=str(tmp_path / "media"))
    assert store.sessions.get("gone") is not None and len(store.messages.read_transcript("gone")) == 12
    assert store.maintenance.owed_deletes() == () and store.maintenance.drop_deleted_rows(budget_s=0) is None


def test_counts_lineages_and_group_members_do_not_see_the_rows_that_are_left(store, tmp_path):
    from persistence import TransientStoreError
    from persistence.sqlite._state.dbfile import collect_state_db_stats
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    assert store.messages.count_all() == 12 and collect_state_db_stats(tmp_path / "state.db")["messages"] == 12
    shown = store.messages.display_generations("kept", ["gone", "kept"])
    assert "bittern" in repr(shown) and "heron" not in repr(shown)
    with pytest.raises(TransientStoreError, match="try again"):
        store.hosted_rooms.ensure_room_member_session(session_id="gone", title="Group: alpha")


# ── an id that is used again ──────────────────────────────────────────────────


def _use_again(store, home):
    """A new chat with the id of a deleted one, with its file, its snapshot and what the context engine keeps of it."""
    from plugins.context_engine.lcm.config import LCMConfig
    from plugins.context_engine.lcm.engine import LCMEngine
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "INSERT INTO sessions(id, source, started_at) VALUES('gone', 'api_server', 1)"))
    (home / "sessions/gone.jsonl").write_text("the new chat")
    (home / "spawn-trees/gone").mkdir(parents=True, exist_ok=True)
    (home / "spawn-trees/gone/new.json").write_text(json.dumps({"session_id": "gone", "goal": "new"}))
    engine = LCMEngine(config=LCMConfig(), hermes_home=str(home))
    engine._store.append("gone", {"role": "user", "content": "the new chat"}, source="cli")
    engine.shutdown()


@pytest.mark.parametrize("late", ["the caller", "a second tick"])
def test_late_hooks_leave_the_files_of_a_chat_that_took_the_id_again(lcm_home, monkeypatch, late):
    """Another process has done all the work, so nothing holds the id any more, and the slow one goes on after that."""
    import session_retention
    (lcm_home / "sessions").mkdir(exist_ok=True)
    with open_persistence(profile_scope(home=lcm_home)) as store, open_persistence(profile_scope(home=lcm_home)) as other:
        emit, first = session_retention.emit_session_deleted, [True]

        def slow(*args, **kwargs):
            if first:
                first.clear()
                assert finish_deletes(other)
                _use_again(other, lcm_home)
            return emit(*args, **kwargs)
        monkeypatch.setattr(session_retention, "emit_session_deleted", slow)
        removed = store.sessions.delete("gone", media_root=str(lcm_home / "media"))
        if late == "the caller":
            after_sessions_removed(store, lcm_home, removed, reason="delete", sessions_dir=lcm_home / "sessions")
        else:
            finish_deletes(store)
        assert store.sessions.get("gone") is not None
    assert (lcm_home / "sessions/gone.jsonl").read_text() == "the new chat"
    assert (lcm_home / "spawn-trees/gone/new.json").exists() and "gone" in _in_the_engine(lcm_home)


def test_no_chat_can_take_the_id_while_its_files_go(store, tmp_path, monkeypatch):
    import session_retention
    _chat(store, "gone", "heron")
    refused = []

    def removing(*_a):
        with closing(sqlite3.connect(tmp_path / "state.db", timeout=0, isolation_level=None)) as other:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("INSERT INTO sessions(id, source, started_at) VALUES('gone', 'cli', 1)")
        refused.append(True)
    monkeypatch.setattr(session_retention, "remove_session_files", removing)
    _by_id(store, tmp_path)
    assert refused == [True]


def test_other_writers_get_in_while_the_snapshots_of_a_chat_are_read_and_removed(lcm_home, monkeypatch):
    import session_retention
    folder, writes = lcm_home / "spawn-trees/gone", []
    for n in range(250):
        (folder / f"{n}.json").write_text(json.dumps({"session_id": "gone"}))
    (folder / "z.json").write_text(json.dumps({"session_id": "kept"}))
    with open_persistence(profile_scope(home=lcm_home)) as store, \
            closing(sqlite3.connect(lcm_home / "state.db", timeout=0, isolation_level=None)) as other:
        def read(text):
            other.execute("BEGIN IMMEDIATE")  # raises when the delete holds the lock
            other.execute("ROLLBACK")
            return json.loads(text)
        removing = session_retention._unlink_snapshots
        with monkeypatch.context() as patched:
            patched.setattr(session_retention, "json", SimpleNamespace(loads=read, dumps=json.dumps))
            patched.setattr(session_retention, "_unlink_snapshots",
                            lambda folder, files, gone: writes.append(len(files)) or removing(folder, files, gone))
            _by_id(store, lcm_home)
        assert store.maintenance.owed_deletes() == ()
    assert sum(writes) == 252 and max(writes) <= 50 and [file.name for file in folder.iterdir()] == ["z.json"]


def test_a_snapshot_stays_when_the_id_is_used_again_after_it_was_read(lcm_home, monkeypatch):
    import session_retention
    unread = [True]
    with open_persistence(profile_scope(home=lcm_home)) as store:
        ids = store.sessions.delete("gone", media_root=str(lcm_home / "media"))
        store.maintenance.drop_deleted_rows(budget_s=10)

        def read(text):
            if unread:
                unread.clear()
                _use_again(store, lcm_home)
            return json.loads(text)
        monkeypatch.setattr(session_retention, "json", SimpleNamespace(loads=read, dumps=json.dumps))
        session_retention._remove_spawn_trees(store, lcm_home, ids)
    assert (lcm_home / "spawn-trees/gone/new.json").exists() and (lcm_home / "spawn-trees/gone/a.json").exists()


def test_files_that_could_not_go_keep_the_delete_owed(lcm_home, monkeypatch):
    import session_retention
    with open_persistence(profile_scope(home=lcm_home)) as store:
        with monkeypatch.context() as patched:
            patched.setattr(session_retention, "remove_session_files", lambda *_a: 1 / 0)
            _by_id(store, lcm_home)
        assert (lcm_home / "spawn-trees/gone").exists() and len(store.maintenance.owed_deletes()) == 1
        finish_deletes(store)
        assert _told_outside(lcm_home) and store.maintenance.owed_deletes() == ()


# ── the note of each verb ─────────────────────────────────────────────────────


def _mutated(store, home):
    from persistence.authority import runtime as rt
    epoch, row = store.runtime.begin_epoch(instance_id="test"), store.sessions.get("gone")
    store.runtime.mutate(epoch, principal_id="owner", session_id="gone", request_id="r", expected_revision=row.runtime_revision,
                         expected_generation=row.runtime_generation, command=rt.Delete(), owner=None, media_root=str(home / "media"))


@pytest.mark.parametrize("verb", [
    _delete, _mutated, lambda store, home: store.sessions.delete_many(["gone"], media_root=str(home / "media"))])
def test_every_delete_verb_leaves_a_note_for_a_process_that_dies_after_it(lcm_home, verb):
    with open_persistence(profile_scope(home=lcm_home)) as store:
        verb(store, lcm_home)
        owed, = store.maintenance.owed_deletes()
        assert (owed.session_ids, owed.reason, owed.primary) == (("gone",), "delete", "gone")
        finish_deletes(store)
        assert _told_outside(lcm_home)


def test_settling_a_delete_leaves_the_note_of_another(store, tmp_path):
    for name in ("one", "two", "three"):
        _chat(store, name, "heron", messages=1)
    _delete(store, tmp_path, "one")
    store.sessions.delete_many(["two", "three"], media_root=str(tmp_path / "media"))
    store.maintenance.settle_deletes(["one", "two"])
    assert [set(owed.session_ids) for owed in store.maintenance.owed_deletes()] == [{"two", "three"}]


def _optimize(store):
    from types import SimpleNamespace
    from hermes_cli.sessions_cmd import _cmd_optimize
    return _cmd_optimize(SimpleNamespace(), persistence=store)


def test_optimize_runs_the_hooks_a_killed_delete_did_not(lcm_home, capsys):
    with open_persistence(profile_scope(home=lcm_home)) as store:
        _delete(store, lcm_home)
        assert not _optimize(store) and "Optimized" in capsys.readouterr().out
        assert _told_outside(lcm_home) and store.maintenance.owed_deletes() == ()


def test_optimize_does_not_run_on_a_busy_store(store, tmp_path, monkeypatch, capsys):
    from session_retention import finish_hooks
    monkeypatch.setattr(deleted_rows, "_PATIENCE_S", 0.05)
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    finish_hooks(store)
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert _optimize(store) == 1
        other.execute("ROLLBACK")
    assert "Nothing was optimized" in (out := capsys.readouterr().out) and "failed" not in out  # VACUUM was not tried


def test_optimize_goes_on_past_a_chat_whose_rows_are_stuck(store, tmp_path, capsys):
    _chat(store, "gone", "heron", messages=3)
    raw_holder(store)._execute_write(lambda conn: conn.execute(
        "CREATE TRIGGER no_delete BEFORE DELETE ON messages BEGIN SELECT RAISE(ABORT, 'forced'); END"))
    _delete(store, tmp_path)
    assert not _optimize(store)
    assert "forced" in (out := capsys.readouterr().out) and "Optimized" in out


# ── marks that cannot be read, and a reader that does not end ─────────────────


def _damage(path, *tables):
    """Overwrite the root page of each table."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode=DELETE")
        size = conn.execute("PRAGMA page_size").fetchone()[0]
        roots = [conn.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (table,)).fetchone()[0] for table in tables]
    with open(path, "r+b") as file:
        for root in roots:
            file.seek((root - 1) * size)
            file.write(b"\xff" * size)


def _recovered(home):
    from persistence.sqlite.admin._recovery import recover_session_database
    (out := home / "out").mkdir()
    verified = recover_session_database(home / "state.db", out / "state.db", allow_partial=True)["verification"]
    with closing(sqlite3.connect(out / "state.db")) as conn:
        return verified, dict(conn.execute("SELECT id, (SELECT COUNT(*) FROM messages m WHERE m.session_id=s.id) FROM sessions s"))


def _warned(verified):
    return any("may be one you deleted" in warning for warning in verified["warnings"])


ASIDE = "delete.aside.v1:"


@pytest.mark.parametrize("damaged", [("sessions",), ("sessions", "state_meta"), ("state_meta",), ()])
def test_a_session_named_like_rows_set_aside_is_recovered_whole(store, tmp_path, damaged):
    names = (ASIDE + "project", ASIDE + "0" * 32)  # the second has the very form of a generated id
    for name in names:
        _chat(store, name, "heron")
    store.close()
    _damage(tmp_path / "state.db", *damaged)
    verified, sessions = _recovered(tmp_path)
    assert sessions == {"kept": 12, **dict.fromkeys(names, 12)}
    assert _warned(verified) == (len(damaged) == 2)


def test_rows_set_aside_and_deleted_chats_stay_gone_when_only_the_sessions_are_damaged(store, tmp_path):
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    tenth = store.messages.active_message_ids("kept")[9]
    raw_holder(store)._execute_write(lambda conn: deleted_rows.set_rows_aside(conn, "kept", from_id=tenth), foreign_keys=False)
    store.close()
    _damage(tmp_path / "state.db", "sessions")
    assert _recovered(tmp_path)[1] == {"kept": 9}


def _unreadable_definition(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA writable_schema=ON")
        conn.execute("UPDATE sqlite_master SET sql='CREATE TABLE state_meta (' WHERE type='table' AND name='state_meta'")
        conn.commit()


@pytest.mark.parametrize("damage", [lambda path: _damage(path, "state_meta"), _unreadable_definition])
@pytest.mark.parametrize("deleted", [True, False])
def test_messages_without_a_session_are_kept_and_named_when_the_marks_cannot_be_read(store, tmp_path, damage, deleted):
    """A chat whose own row was lost looks the same as a deleted one then, and its messages are the only copy."""
    _chat(store, "gone", "heron")
    if deleted:
        _delete(store, tmp_path)
    store.close()
    if not deleted:
        with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
            conn.execute("DELETE FROM sessions WHERE id='gone'")
            conn.commit()
    damage(tmp_path / "state.db")
    verified, sessions = _recovered(tmp_path)
    assert sessions == {"kept": 12, "gone": 12} and verified["loss_detected"] and _warned(verified)


READER = """
    import sqlite3, sys
    conn = sqlite3.connect(sys.argv[1], isolation_level=None)
    conn.execute("BEGIN")
    conn.execute("SELECT COUNT(*) FROM messages").fetchone()
    print("reading", flush=True)
    sys.stdin.read()
"""


def test_a_reader_that_does_not_end_is_named_and_again_every_hour(store, tmp_path, monkeypatch, caplog):
    from persistence.sqlite.housekeeping import _index_scrub
    _chat(store, "gone", "heron")
    _delete(store, tmp_path)
    for module in (_index_scrub, deleted_rows):
        monkeypatch.setattr(module, "WAL_BYTES_MAX", 0)
    reader = subprocess.Popen([sys.executable, "-c", textwrap.dedent(READER), str(tmp_path / "state.db")],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert reader.stdout.readline() == "reading\n"
        store.messages.append("kept", NewMessage(role="user", content="a later line"))

        def lines(calls):
            caplog.clear()
            for _call in range(calls):
                assert store.maintenance.drop_deleted_rows(budget_s=0) is False
            return [r.getMessage() for r in caplog.records if "Messages of deleted" in r.getMessage()]
        line, = lines(8)
        assert "a read that does not end" in line
        assert (str(reader.pid) in line) == sys.platform.startswith("linux")
        now = time.monotonic()
        monkeypatch.setattr(deleted_rows.time, "monotonic", lambda: now + 3500)
        assert lines(2) == []
        monkeypatch.setattr(deleted_rows.time, "monotonic", lambda: now + 3700)
        assert len(lines(2)) == 1
    finally:
        reader.communicate("")


# ── a chat that lives on and loses rows ───────────────────────────────────────


def _retry(store, messages):
    store.messages.replace_transcript("gone", messages, ReplaceMode.PRESERVE_EXISTING_ARCHIVE)


def _retry_in_admission(store, messages):
    epoch = store.runtime.begin_epoch(instance_id="test")
    store.admissions.admit(epoch=epoch, principal_id="p", session_id="gone", request_id="r", payload={"text": "again"}, rewrite=ActiveReplace(
        "gone", messages=tuple({"role": m.role, "content": m.content} for m in messages),
        expected_active_ids=tuple(store.messages.active_message_ids("gone"))))


def _clear(store, _messages):
    store.messages.clear_transcript("gone")


def _replace(store, messages):
    store.messages.replace_transcript("gone", messages, ReplaceMode.DESTRUCTIVE)


@pytest.mark.parametrize("verb, keep", [(_retry, 2), (_retry_in_admission, 2), (_clear, 0), (_replace, 2)])
def test_rows_a_living_chat_loses_go_in_short_writes_and_no_read_finds_them(store, tmp_path, monkeypatch, verb, keep):
    _chat(store, "gone", "heron")
    ids = store.messages.active_message_ids("gone")
    messages = [NewMessage(role=row.role, content=row.content) for row in store.messages.read_transcript("gone")][:keep]
    with monkeypatch.context() as patched:
        patched.setattr(deleted_rows, "_step", lambda *_a, **_k: False)
        patched.setattr(deleted_rows, "_ASIDE_BUDGET_S", 0)
        verb(store, messages)
    rows = raw_holder(store)._read_one("SELECT COUNT(*) FROM messages WHERE session_id<>'kept'")[0]
    assert rows >= 12  # none was deleted in the write itself
    assert [m.content for m in store.messages.read_transcript("gone")] == [m.content for m in messages]
    assert store.messages.count_all() == 12 + keep
    assert not store.messages.transcript_handoff_rows(ids[keep:], ["gone"])
    found = store.search.search_messages("heron", limit=50)
    assert len(found) == keep
    assert store.maintenance.drop_deleted_rows(budget_s=60)
    assert _rows(store) == {"kept": 12, **({"gone": keep} if keep else {})}
    assert (raw_holder(store).get_meta_committed("fts.scrub.due.v1") is not None) == (verb is _clear)
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        for index in ("messages_fts", "messages_fts_trigram"):
            conn.execute(f"INSERT INTO {index}({index}, rank) VALUES('integrity-check', 1)")


@pytest.mark.parametrize("verb", [_retry, _retry_in_admission])
def test_a_retry_leaves_the_rows_it_repeats_in_place(store, verb):
    _chat(store, "gone", "heron")
    ids = store.messages.active_message_ids("gone")
    verb(store, [NewMessage(role=row.role, content=row.content) for row in store.messages.read_transcript("gone")][:-2])
    assert store.messages.active_message_ids("gone") == ids[:-2]


@pytest.mark.parametrize("said, stored", [(0, 0), (None, 12)])
def test_a_retry_writes_a_zero_it_says_and_keeps_what_it_leaves_out(store, said, stored):
    _chat(store, "gone", "heron", messages=1)
    first, = store.messages.active_message_ids("gone")
    raw_holder(store)._execute_write(lambda conn: conn.execute("UPDATE messages SET token_count=12 WHERE id=?", (first,)))
    row, = store.messages.read_transcript("gone")
    _retry(store, [NewMessage(role=row.role, content=row.content, token_count=said)])
    assert raw_holder(store)._read_one("SELECT token_count FROM messages WHERE session_id='gone'")[0] == stored


def test_the_rows_a_living_chat_loses_are_gone_when_the_verb_returns(store):
    _chat(store, "gone", "heron")
    _clear(store, ())
    assert _rows(store) == {"kept": 12}


@pytest.mark.parametrize("mode", list(ReplaceMode))
def test_a_transcript_of_a_chat_that_is_not_there_is_refused(store, mode):
    from persistence.core.errors import SessionRowMissing
    with pytest.raises(SessionRowMissing):
        store.messages.replace_transcript("never", [NewMessage(role="user", content="x")], mode)
    assert _rows(store) == {"kept": 12}


def test_a_copy_that_stays_takes_the_display_order_it_had_after_a_plain_delete(store):
    """A compaction keeps an archived copy of a live row, in the display slot of the first of the two."""
    _chat(store, "gone", "heron", messages=3)
    holder = raw_holder(store)
    first, second, third = store.messages.active_message_ids("gone")
    holder._execute_write(lambda conn: conn.execute(
        "UPDATE messages SET display_identity=(SELECT display_identity FROM messages WHERE id=?1), display_order=?1, active=0, "
        "compacted=1 WHERE id=?2", (first, third)))
    _retry(store, [])
    assert [tuple(row) for row in holder._read_all("SELECT id, display_order FROM messages WHERE session_id='gone'")] == [(third, third)]
