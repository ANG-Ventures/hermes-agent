"""Every way to branch a chat copies it in short writes, and the branch is there whole or not at all."""
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import closing

import pytest

from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession, SessionQuery
from persistence.core.errors import AuthorityRefusal
from persistence.authority.runtime import Branch
from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import stepped_create
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.chat_branches import ENTRIES, branch, branch_and_history, seed_source
from tests.fixtures.storage_holder import raw_holder
from tests.persistence_sqlite.conversation.test_create_with_transcript import (
    REPO, _assert_sound, _pause, _rows, _said)

#: What the copies of an entry carry of their source rows. The runtime clones them whole.
_TEXT = ("role", "content", "reasoning", "codex_reasoning_items")
_CARRIED = {"cli": (*_TEXT, "tool_name", "tool_calls", "tool_call_id", "timestamp", "api_content", "message_uid", "tool_call_uids", "tool_call_uid"),
            "gateway": (*_TEXT, "tool_name", "tool_calls", "tool_call_id", "timestamp", "api_content"), "tui": _TEXT, "seed": _TEXT}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def between(monkeypatch):
    """One message a step; the returned list's callables run between two steps, off the write lock."""
    calls = []
    monkeypatch.setattr(stepped_create, "STEP_S", 0)
    monkeypatch.setattr(stepped_create, "_CLONED_AT_ONCE", 1)
    _pause(monkeypatch, lambda _seconds: [call() for call in calls])
    return calls


def _children(home, source):
    with open_persistence(profile_scope(home=home)) as store:
        return [str(entry.session.session_id) for entry in store.sessions.list_sessions(SessionQuery(include_children=True))
                if str(entry.session.session_id) != source]


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_branch_equals_its_source_row_for_row(home, between, entry):
    steps = []
    between.append(lambda: steps.append(1))
    source = seed_source(home, entry, _said(24))
    steps.clear()
    child = branch(home, entry, source)
    expected, copied = _rows(home, source), _rows(home, child)
    if entry == "gateway":
        assert copied.pop()["display_kind"] == "branch_notice"
    if entry in ("tui", "seed"):  # what the client shows: no tool rows and no empty ones
        expected = [row for row in expected if row["role"] != "tool" and row["content"]]
    if entry in _CARRIED:
        expected, copied = ([{key: row[key] for key in _CARRIED[entry]} for row in rows] for rows in (expected, copied))
    assert copied == expected
    assert len(steps) == len(_rows(home, child)) - 1
    assert _children(home, source) == [child]
    with open_persistence(profile_scope(home=home)) as store:
        assert store.sessions.get(child).message_count == len(_rows(home, child))
    _assert_sound(home, source, child)


@pytest.mark.parametrize("entry", ENTRIES)
def test_no_write_of_a_branch_is_long_and_another_writer_gets_in_after_each_step(home, monkeypatch, entry):
    """Measured in CPU seconds, so that a busy machine does not fail it: in one write these messages take over one."""
    source = seed_source(home, entry, _said(1000, " " + " ".join(f"{n * 7919:x}" for n in range(400))))
    write, held, got_in = StoreHolder._execute_write, [], []

    def timed(self, fn, *args, **kwargs):
        def measured(conn):
            began = time.thread_time()
            try:
                return fn(conn)
            finally:
                held.append(time.thread_time() - began)
        return write(self, measured, *args, **kwargs)
    monkeypatch.setattr(StoreHolder, "_execute_write", timed)
    with closing(sqlite3.connect(home / "state.db", isolation_level=None, check_same_thread=False)) as other:
        def write_now(_seconds):
            other.execute("INSERT INTO state_meta(key, value) VALUES(?, '1')", (f"other.{len(got_in)}",))
            got_in.append(1)
        _pause(monkeypatch, write_now)
        child = branch(home, entry, source)
    assert max(held) < 0.3
    assert len(got_in) >= (len(_rows(home, child)) - 1) // stepped_create._STEP_ROWS >= 1


@pytest.mark.parametrize("entry", ENTRIES)
def test_one_claim_keeps_the_parents_files_from_the_first_step_to_the_last(home, monkeypatch, between, entry):
    """And a branch whose parent is deleted meanwhile still has the file that a message not yet copied named."""
    from persistence.sqlite.conversation import messages as repository
    from session_retention import after_sessions_removed, finish_deletes
    monkeypatch.setattr(repository, "parent_files_kept", lambda *_a: pytest.fail("a second claim, by append_batch"))
    (archive := home / "cache/spillover/own.txt").parent.mkdir(parents=True)
    archive.write_text("the heron walked past")
    source = seed_source(home, entry, [*_said(8), NewMessage(role="user", content=f"see <persisted-output> {archive}")])

    def claims():
        with closing(sqlite3.connect(home / "state.db")) as conn:
            return [(key.partition(":")[2], value.split(" ", 1)[1]) for key, value in conn.execute(
                "SELECT key, value FROM state_meta WHERE key GLOB 'create.rows.v1:*'")]

    def delete_the_parent():
        with open_persistence(profile_scope(home=home)) as store:
            after_sessions_removed(store, home, store.sessions.delete(source, media_root=str(home / "media")), reason="delete")
    seen = []
    between.append(lambda: seen.append(claims()))
    between.append(lambda: entry != "runtime" and len(seen) == 1 and delete_the_parent())
    child = branch(home, entry, source)
    assert seen == [[(child, source)]] * (len(_rows(home, child)) - 1)
    assert claims() == []
    with open_persistence(profile_scope(home=home)) as store:
        assert (store.sessions.get(source) is None) == (entry != "runtime")
        while finish_deletes(store) is False:
            pass
    assert archive.exists() and any(str(archive) in row["content"] for row in _rows(home, child))


@pytest.mark.parametrize("steps", ["one write", "many"])
@pytest.mark.parametrize("entry", [entry for entry in ENTRIES if entry != "runtime"])  # which reads and claims in one write
def test_a_copy_whose_parent_was_deleted_first_names_no_file_that_is_gone(home, monkeypatch, request, entry, steps):
    """Deleted after its messages were read and before the copy's first write. A file that another chat names stays."""
    from gateway.session_ingress_media import native_inputs_root
    from persistence.sqlite.conversation.sessions import SQLiteSessionRepository
    from session_retention import after_sessions_removed
    from session_rules.media import FILE_GONE
    if steps == "many":
        request.getfixturevalue("between")
    own, pruned, shared = (home / "cache" / name for name in ("spillover/own.txt", "pruned/own.json", "spillover/shared.txt"))
    image = native_inputs_root() / ("a" * 64) / "heron.png"
    for file in (own, pruned, shared, image):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("the heron walked past")
    text = "see <persisted-output> {} and {}, {}.\n[Image attached at: {}]"
    source = seed_source(home, entry, [*_said(4), NewMessage(role="user", content=text.format(own, pruned, shared, image),
                                                            api_content=f"sent: {own}")])
    create = SQLiteSessionRepository.create_with_transcript

    def deleted_first(self, spec, *args, **kwargs):
        if spec.parent_session_id == source:
            with open_persistence(profile_scope(home=home)) as store:
                store.sessions.create(NewSession(session_id="other", source="cli"))
                store.messages.append("other", NewMessage(role="user", content=str(shared)))
                store.admissions.record_retired_media([{"path": str(image), "sha256": "a" * 64, "size": 1}])
                after_sessions_removed(store, home, store.sessions.delete(source, media_root=str(home / "media")), reason="delete")
            assert [file.exists() for file in (own, pruned, shared, image)] == [False, False, True, False]
        return create(self, spec, *args, **kwargs)
    monkeypatch.setattr(SQLiteSessionRepository, "create_with_transcript", deleted_first)
    child, live = branch_and_history(home, entry, source)
    left = text.format(FILE_GONE, FILE_GONE, shared, FILE_GONE)
    assert left in [row["content"] for row in _rows(home, child)]
    assert str(own) not in str(_rows(home, child)) + str(live)  # nor does the chat that goes on from what the client holds
    assert not live or left in [message["content"] for message in live]


@pytest.mark.parametrize("chunk_rows", [2, 50])
@pytest.mark.parametrize("deleted", ["before", "meanwhile"])
def test_a_seed_appended_to_a_chat_names_no_file_that_is_gone(home, monkeypatch, chunk_rows, deleted):
    """The chat has its row already. Its parent goes before the append, or before its last write: then the files stay."""
    from persistence.sqlite.conversation import messages as repository
    from session_retention import after_sessions_removed, finish_deletes
    from session_rules.media import FILE_GONE
    from tui_gateway import server
    (own := home / "cache/spillover/own.txt").parent.mkdir(parents=True)
    own.write_text("the heron walked past")
    source = seed_source(home, "seed", said := [*_said(4), NewMessage(role="user", content=f"see {own}")])
    append, writes = repository._append_chunk, []
    with open_persistence(profile_scope(home=home)) as store:
        assert server._ensure_session_db_row(_seeded(home, []))  # the row a title or a queued prompt gives it before the seed

        def delete():
            after_sessions_removed(store, home, store.sessions.delete(source, media_root=str(home / "media")), reason="delete")

        def then(*args, **kwargs):
            writes.append(1)
            if deleted == "meanwhile" and len(writes) == -(-5 // chunk_rows):
                delete()
            return append(*args, **kwargs)
        monkeypatch.setattr(repository, "_append_chunk", then)
        if deleted == "before":
            delete()
        store.messages.append_batch("child", said, chunk_rows=chunk_rows)
        while finish_deletes(store) is False:
            pass
    assert own.exists() == (deleted == "meanwhile")
    assert _rows(home, "child")[-1]["content"] == f"see {own if own.exists() else FILE_GONE}"
    _assert_sound(home, "child")


def test_the_claim_of_a_long_append_is_renewed(home, monkeypatch):
    """139,000 messages took 197 s to append, and a claim holds 120."""
    from types import SimpleNamespace
    from persistence.sqlite.conversation import messages as repository
    source = seed_source(home, "seed", _said(1))
    now, append, left = [time.time()], repository._append_chunk, []
    monkeypatch.setattr(stepped_create, "time", SimpleNamespace(time=lambda: now[0], monotonic=time.monotonic, sleep=time.sleep))

    def slow(*args, **kwargs):
        with closing(sqlite3.connect(home / "state.db")) as conn:
            (value,), = conn.execute("SELECT value FROM state_meta WHERE key='create.rows.v1:child'").fetchall()
        left.append(float(value.split()[0]) - now[0])
        now[0] += 40
        return append(*args, **kwargs)
    monkeypatch.setattr(repository, "_append_chunk", slow)
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="child", source="desktop", parent_session_id=source))
        store.messages.append_batch("child", _said(10), chunk_rows=1)
    assert len(left) == 10 and min(left) >= 60
    _assert_sound(home, source, "child")


def _seeded(home, history):
    import threading
    return {"session_key": "child", "parent_session_id": "source", "seeded": True, "history": history, "source": "desktop",
            "history_lock": threading.Lock(), "profile_home": str(home), "cwd": str(home)}


def _count(home, session_id):
    return len(_rows(home, session_id))


def test_a_seed_whose_copy_failed_part_way_is_copied_at_the_first_prompt(home, monkeypatch, between):
    """With no cleanup in between: the rows of the failed copy, however many, do not keep the id taken."""
    from tui_gateway import server
    monkeypatch.setattr(stepped_create, "drop_rows_set_aside", lambda _holder: None)
    monkeypatch.setattr(stepped_create, "_STEP_ROWS", 3)
    seed_source(home, "seed", _said(1))
    history = [{"role": "assistant" if n % 2 else "user", "content": f"m{n}"} for n in range(8)]
    session = _seeded(home, history)

    def fail():
        if _count(home, "child") == 7:
            between.clear()
            raise sqlite3.OperationalError("disk I/O error")
    between.append(fail)
    server._seed_branch_row(session, "child", "source", history, "desktop", str(home))
    assert not between and _count(home, "child") == 0
    assert server._persist_session_row_for_submit(1, session, "") is None
    assert [row["content"] for row in _rows(home, "child")] == [f"m{n}" for n in range(8)]
    with open_persistence(profile_scope(home=home)) as store:
        while store.maintenance.drop_deleted_rows(budget_s=60) is False:
            pass
    _assert_sound(home, "source", "child")


@pytest.mark.parametrize("write", ["set_auto_title", "patch_model_config"])
def test_a_seed_that_is_in_when_the_disk_fills_up_is_not_copied_again(home, monkeypatch, write):
    from tui_gateway import server
    seed_source(home, "seed", _said(1))
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    session = _seeded(home, history)
    with open_persistence(profile_scope(home=home)) as store:
        sessions = type(store.sessions)
    with monkeypatch.context() as patched:
        def full(*_args, **_kwargs):
            raise sqlite3.OperationalError("database or disk is full")
        patched.setattr(sessions, write, full)
        server._seed_branch_row(session, "child", "source", history, "desktop", str(home))
    assert server._persist_session_row_for_submit(1, session, "") is None
    assert [row["content"] for row in _rows(home, "child")] == ["hello", "hi"]
    with open_persistence(profile_scope(home=home)) as store:
        assert store.sessions.get("child").fork_after_row_id == history[-1]["_row_id"]


def test_only_the_path_of_a_file_that_is_gone_is_taken_out(home):
    """Not a neighbour's, and not one whose name another chat gave to the same bytes."""
    from persistence.sqlite.conversation._store.media import drop_gone_files
    from session_rules.media import FILE_GONE
    spill, inputs = home / "cache/spillover", home / "cache/documents/native-inputs" / ("a" * 64)
    for file in (spill / "kept.txt", inputs / "b.png", inputs / "my photo.png", inputs / "report", inputs / "v1. final.pdf"):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x")
    kept, gone = spill / "kept.txt", spill / "gone.txt"
    note = "[The user sent a document: 'x'. It is saved at: "
    steer = ("[The user attached an image with this message. It is saved at: {0}. Its content is not inlined here: look at it "
             "yourself with vision_analyze using image_url: {0} instead of asking the user to describe it.]")
    for text, left in ((f"see {kept},{gone}", f"see {kept},{FILE_GONE}"), (f"see {gone},{kept}", f"see {FILE_GONE},{kept}"),
                       (f"at: {inputs}/a.png]", f"at: {FILE_GONE}]"), (f"at: {inputs}/b.png.", f"at: {inputs}/b.png."),
                       (f"at: {inputs}/b.png,{gone}", f"at: {inputs}/b.png,{FILE_GONE}"),
                       (f"at: {inputs}/my photo.png]", f"at: {inputs}/my photo.png]"),
                       # 77c2a91b9840: another folder, whose name only ends like ours
                       (f"see /tmp/backup-native-inputs/{'a' * 64}/x.pdf",) * 2, ("see /tmp/old_spillover/gone.txt",) * 2,
                       ("see /tmp/my-cache/pruned/gone.json",) * 2,
                       # 6f33252fffcb: a longer name that begins with a kept one
                       (f"{note}{inputs}/report final.pdf. Its text", f"{note}{FILE_GONE}. Its text"),
                       (f"{note}{inputs}/report. Its content",) * 2, (f"[Image attached at: {inputs}/v1. final.pdf]",) * 2,
                       (f"compare {inputs}/report and notes.txt",) * 2, (f'"{inputs}/b.png: PNG image data"',) * 2,
                       # cc232aba3a64: the note's next words or the closing quote end the name, not a full stop or an extension
                       (f"{note}{inputs}/report. final.pdf. Its text", f"{note}{FILE_GONE}. Its text"),
                       (f"[Image attached at: {inputs}/v1. gone.pdf]", f"[Image attached at: {FILE_GONE}]"),
                       (f"\n[Shared attachment] file: {inputs}/report final\n", f"\n[Shared attachment] file: {FILE_GONE}\n"),
                       (steer.format(f"{inputs}/my photo.png"),) * 2,
                       (steer.format(f"{inputs}/report. b.png"), steer.format(FILE_GONE)),
                       (f'open "{inputs}/report final" now', f'open "{FILE_GONE}" now'),
                       (f'open "{inputs}/report final.pdf" now', f'open "{FILE_GONE}" now'),
                       (f'open "{inputs}/report" now',) * 2, (f"[see file: {inputs}/report. Then call Bob]",) * 2,
                       ("https://example.org/cache/spillover/report.txt",) * 2):
        message = {"content": text}
        drop_gone_files(message, home)
        assert message["content"] == left


def test_a_seed_whose_child_was_taken_back_is_not_marked_as_stored(home, monkeypatch):
    from tui_gateway import server
    seed_source(home, "seed", _said(1))
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    session = _seeded(home, history)
    with open_persistence(profile_scope(home=home)) as store:
        sessions = type(store.sessions)
    with monkeypatch.context() as patched:
        def fail(*_args, **_kwargs):
            raise ValueError("no title")
        patched.setattr(sessions, "set_auto_title", fail)
        server._seed_branch_row(session, "child", "source", history, "desktop", str(home))
    assert _rows(home, "child") == [] and not any("_row_id" in message for message in history)
    assert server._persist_session_row_for_submit(1, session, "") is None
    assert [row["content"] for row in _rows(home, "child")] == ["hello", "hi"]


KILLED = """
    import os, signal, sys, time
    from pathlib import Path
    from types import SimpleNamespace
    from persistence.sqlite.conversation._store import stepped_create
    from tests.fixtures.chat_branches import branch
    sleeps = []
    def slept(_seconds):
        sleeps.append(1)
        if len(sleeps) == 5:
            os.kill(os.getpid(), signal.SIGKILL)
    stepped_create.STEP_S, stepped_create.CLAIM_S, stepped_create._CLONED_AT_ONCE = 0, 0, 1
    stepped_create.time = SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=slept)
    branch(Path(sys.argv[1]), *sys.argv[2:])
"""


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="needs SIGKILL")
@pytest.mark.parametrize("entry", ENTRIES)
def test_a_branch_killed_between_two_steps_is_no_chat(home, entry):
    source = seed_source(home, entry, _said(24))
    killed = subprocess.run([sys.executable, "-c", textwrap.dedent(KILLED), str(home), entry, source], cwd=REPO,
                            env={**os.environ, "PYTHONPATH": str(REPO)}, capture_output=True, text=True, timeout=120)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE session_id<>?", (source,)).fetchone() == (5,)
    assert _children(home, source) == []
    with open_persistence(profile_scope(home=home)) as store:
        assert store.sessions.get(source).ended_at is None
        assert store.maintenance.drop_deleted_rows(budget_s=60) is True
    _assert_sound(home, source)
    child = branch(home, entry, source)
    assert _children(home, source) == [child]


# What only the runtime's branch has: fences, a receipt, and a parent that other writes change while it copies.

@pytest.fixture
def runtime(home):
    source = seed_source(home, "runtime", _said(8))
    with open_persistence(profile_scope(home=home)) as store:
        epoch = store.runtime.begin_epoch(instance_id="owner")
        row = store.sessions.get(source)

        def mutate(request_id="branch"):
            return store.runtime.mutate(
                epoch, principal_id="human", session_id=source, request_id=request_id, expected_revision=row.runtime_revision,
                expected_generation=row.runtime_generation, command=Branch(), owner=None).result
        yield store, source, mutate


def _once(between, call):
    def run():
        between.clear()
        call()
    between.append(run)


def test_a_turn_during_the_copy_neither_refuses_the_branch_nor_gets_into_it(home, runtime, between):
    store, source, mutate = runtime

    def turn():
        raw_holder(store)._execute_write(lambda conn: conn.execute(
            "UPDATE sessions SET runtime_revision=runtime_revision+1, runtime_generation=runtime_generation+1 WHERE id=?", (source,)))
        store.messages.append(source, NewMessage(role="user", content="later"))
    _once(between, turn)
    result = mutate()
    assert result["copied_messages"] == 8
    assert _rows(home, result["branched_session_id"]) == _rows(home, source)[:8]
    with pytest.raises(AuthorityRefusal, match="revision_conflict"):  # the first write still checks it
        mutate("another")


@pytest.mark.parametrize("marks", [("first",), ("first", ""), ("first", "", "")])
def test_a_checkpoint_replaced_during_the_copy_is_still_in_the_branch(home, between, marks):
    """A turn that stores a newer native checkpoint takes the ones before out of their rows: the usable one, and the empty
    markers that may follow it."""
    def carrier(mark):
        return NewMessage(role="assistant", content=mark, codex_reasoning_items=[
            {"type": "reasoning", "id": "r"}, {"type": "compaction", "encrypted_content": mark}])
    source = seed_source(home, "runtime", [*_said(8), *map(carrier, marks)])
    before = _rows(home, source)
    assert all("compaction" in row["codex_reasoning_items"] for row in before[-len(marks):])

    def turn():
        with open_persistence(profile_scope(home=home)) as store:
            store.messages.append_batch(source, [carrier("second")])
    _once(between, turn)
    child = branch(home, "runtime", source)
    assert all("compaction" not in row["codex_reasoning_items"] for row in _rows(home, source)[len(before) - len(marks):-1])
    assert _rows(home, child) == before
    _assert_sound(home, source, child)


def test_an_exact_retry_during_the_copy_makes_one_child(home, runtime, between):
    _store, source, mutate = runtime
    results = []
    _once(between, lambda: results.append(mutate()))
    results.append(mutate())
    assert results[0] == results[1]
    _assert_sound(home, source, results[0]["branched_session_id"])


@pytest.mark.parametrize("change, refusal", [("cleared", "revision_conflict"), ("deleted", "not_found"), ("owner", "stale_epoch")])
def test_a_branch_that_cannot_go_on_leaves_nothing(home, runtime, between, change, refusal):
    store, source, mutate = runtime
    _once(between, {"cleared": lambda: store.messages.clear_transcript(source),
                    "deleted": lambda: store.sessions.delete(source, media_root=str(home / "media")),
                    "owner": lambda: store.runtime.begin_epoch(instance_id="successor")}[change])
    with pytest.raises(Exception, match=refusal):
        mutate()
    assert _children(home, source) == []
    while store.maintenance.drop_deleted_rows(budget_s=60) is False:
        pass
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert {row[0] for row in conn.execute("SELECT session_id FROM messages")} <= {source}


def test_a_seed_whose_chat_has_a_row_already_is_appended_once(home):
    """A title or a queued prompt can create the row of a seeded chat before its first prompt."""
    import threading

    from tui_gateway import server
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    session = {"session_key": "seeded", "seeded": True, "history": history, "history_lock": threading.Lock(),
               "source": "desktop", "profile_home": str(home), "cwd": str(home)}
    assert server._ensure_session_db_row(session)
    for _ in range(2):
        assert server._persist_session_row_for_submit(1, session, "") is None
    assert [(row["role"], row["content"]) for row in _rows(home, "seeded")] == [("user", "hello"), ("assistant", "hi")]


@pytest.mark.parametrize("error", ["database or disk is full", "database is locked"])
def test_a_seed_append_that_stopped_part_way_refuses_the_prompt_and_goes_on_where_it_stopped(home, monkeypatch, error):
    import threading

    from persistence.sqlite.conversation import messages as repository
    from tui_gateway import server
    history = [{"role": "assistant" if n % 2 else "user", "content": f"m{n}"} for n in range(120)]
    session = {"session_key": "seeded", "seeded": True, "history": history, "history_lock": threading.Lock(),
               "source": "desktop", "profile_home": str(home), "cwd": str(home)}
    assert server._ensure_session_db_row(session)
    append, chunks = repository._append_chunk, []

    def full_at_the_second(*args, **kwargs):
        chunks.append(1)
        if len(chunks) in (2, 4):
            raise sqlite3.OperationalError(error)
        return append(*args, **kwargs)
    monkeypatch.setattr(repository, "_append_chunk", full_at_the_second)
    for stored in (50, 100):
        assert "error" in server._persist_session_row_for_submit(1, session, "refused")
        assert len(_rows(home, "seeded")) == stored
    assert server._persist_session_row_for_submit(1, session, "") is None
    assert [row["content"] for row in _rows(home, "seeded")] == [f"m{n}" for n in range(120)]
    assert all(isinstance(message.get("_row_id"), int) for message in history)


def test_a_fork_boundary_that_could_not_be_written_is_written_at_the_next_prompt(home, monkeypatch):
    """Without it a confirmation copied from the parent passes for a fresh one."""
    import threading

    from tui_gateway import server
    with open_persistence(profile_scope(home=home)) as store:
        store.sessions.create(NewSession(session_id="source", source="cli"))
        sessions = type(store.sessions)
    history = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
    session = {"session_key": "seeded", "seeded": True, "parent_session_id": "source", "history": history, "source": "desktop",
               "history_lock": threading.Lock(), "profile_home": str(home), "cwd": str(home)}
    assert server._ensure_session_db_row(session)
    patch, calls = sessions.patch_model_config, []

    def full_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database or disk is full")
        return patch(*args, **kwargs)
    monkeypatch.setattr(sessions, "patch_model_config", full_once)

    def boundary():
        with open_persistence(profile_scope(home=home)) as store:
            return store.sessions.get("seeded").fork_after_row_id
    assert "error" in server._persist_session_row_for_submit(1, session, "")
    assert boundary() is None
    for _ in range(2):
        assert server._persist_session_row_for_submit(1, session, "") is None
    assert boundary() == history[-1]["_row_id"]
    assert len(calls) == 2
    assert [row["content"] for row in _rows(home, "seeded")] == ["hello", "hi"]


def test_an_append_to_a_chat_that_is_still_being_copied_leaves_the_claim_of_the_copy(home, between):
    """The chat has no row yet: the append is refused, and the copy goes on."""
    source = seed_source(home, "tui", _said(8))
    refused = []

    def append():
        with open_persistence(profile_scope(home=home)) as store, pytest.raises(Exception) as error:
            store.messages.append_batch("child", _said(4), chunk_rows=2)
        refused.append(error)
    _once(between, append)
    child = branch(home, "tui", source)
    assert refused and _children(home, source) == [child]
    _assert_sound(home, source, child)
