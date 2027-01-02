"""A session in a file of its own takes turns there (build step 3 of ``sqlite-sessions``)."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from contextlib import closing
from pathlib import Path

import pytest

from persistence import SessionFileDamaged, SessionFileRefused, TurnLeaseLost
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from persistence.sqlite import SQLiteBackend, _session_router
from persistence.sqlite.admin import session_file, session_move
from persistence.sqlite.admin._base import AdminFile
from tests.persistence_sqlite.conftest import profile_home, store_for
from tests.waiting import wait_until

SID = "router-session"
TABLES = {"messages": "session_id", "session_model_usage": "session_id"}


@pytest.fixture
def hot(scope_a):
    """``(backend, store, admin)`` over a home whose session ``SID`` holds two rows and is in its own file."""
    _session_router.MISROUTED.clear()
    profile_home(scope_a.name)
    backend = SQLiteBackend({scope_a.hermes_home_key: store_for(scope_a)}, session_files=True)
    store = backend.open(scope_a)
    store.sessions.create(NewSession(SID, "cli"))
    store.messages.append_batch(SID, [NewMessage(role="user", content="before"), NewMessage(role="assistant", content="heat")])
    admin = AdminFile(store_for(scope_a), read_only=False)
    session_file.prepare_home(admin.db_path.parent)
    session_move.heat(admin, SID)
    try:
        yield backend, store, admin
    finally:
        backend.close()


def _rows(path: Path, sql: str, *params):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql, params).fetchall()


def _file(admin: AdminFile) -> Path:
    return session_file.path_for(admin.db_path.parent, SID)


def _contents(store) -> list:
    return [message.content for message in store.messages.read_conversation(SID)]


def _turn(store, number: int, holder: str = "turn") -> None:
    assert store.coordination.try_acquire_turn_lease(session_id=SID, holder=holder)
    store.messages.append_batch(SID, [NewMessage(role="user", content=f"ask {number}"),
                                      NewMessage(role="assistant", content=f"reply {number}")], turn_lease_holder=holder)
    store.usage.queue_usage(SID, UsageDelta(
        route=BillingRoute(model="m", billing_provider="p"), tokens=TokenCounts(input_tokens=10, output_tokens=1),
        api_call_count=1, source="cli"))
    store.coordination.release_turn_lease(session_id=SID, holder=holder)


def test_twenty_turns_go_to_the_file_and_a_fold_brings_them_home(hot):
    _, store, admin = hot
    for number in range(20):
        _turn(store, number)
    assert store.usage.flush_usage()
    said = ["before", "heat", *(text for n in range(20) for text in (f"ask {n}", f"reply {n}"))]
    assert _contents(store) == said
    assert _rows(_file(admin), "SELECT COUNT(*) FROM messages")[0][0] == 42
    assert _rows(admin.db_path, "SELECT COUNT(*) FROM messages")[0][0] == 2
    record = store.sessions.get(SID)
    assert (record.model, record.message_count) == ("m", 42)  # one column of each owner
    with closing(session_file.open_reader(_file(admin), SID)) as file:
        before = {table: [tuple(row) for row in file.execute(f"SELECT * FROM {table} ORDER BY 1")] for table in TABLES}
        names = {table: [row[1] for row in file.execute(f"PRAGMA table_info({table})")] for table in TABLES}
    assert session_move.fold(admin, SID).status == "folded"
    for table in TABLES:
        assert _rows(admin.db_path, f"SELECT {', '.join(names[table])} FROM {table} ORDER BY 1") == before[table]
    assert _contents(store) == said
    _turn(store, 20)
    assert _contents(store)[-1] == "reply 20"
    assert _session_router.MISROUTED == []


def test_a_running_turn_keeps_its_lease_through_a_fold_and_a_heat(hot):
    _, store, admin = hot
    assert store.coordination.try_acquire_turn_lease(session_id=SID, holder="turn")
    assert _rows(admin.db_path, "SELECT COUNT(*) FROM session_turn_leases")[0][0] == 0
    assert list(store.coordination.list_active_turn_lease_ids()) == [SID]
    for move in (session_move.fold, session_move.heat):
        move(admin, SID)
        assert store.coordination.turn_lease_holder(session_id=SID) == "turn"
        assert not store.coordination.try_acquire_turn_lease(session_id=SID, holder="other")
        store.messages.append_batch(SID, [NewMessage(role="assistant", content=move.__name__)], turn_lease_holder="turn")
        with pytest.raises(TurnLeaseLost):
            store.messages.append_batch(SID, [NewMessage(role="user", content="no")], turn_lease_holder="other")
    assert _contents(store) == ["before", "heat", "fold", "heat"]


def test_a_control_owned_column_is_written_to_the_home_file(hot):
    _, store, admin = hot
    store.sessions.set_title(SID, "A title")
    store.sessions.end(SID, "user_exit")
    assert _rows(admin.db_path, "SELECT title, end_reason FROM sessions") == [("A title", "user_exit")]
    record = store.sessions.get(SID)
    assert (record.title, record.end_reason) == ("A title", "user_exit")
    assert session_move.state_of(admin, SID) == "file"


def test_a_statement_the_file_does_not_own_is_counted_and_runs_at_home(hot):
    _, store, admin = hot
    holder = _session_router.session_holder(store.holder(), SID)
    holder._write_sql("UPDATE sessions SET title = ? WHERE id = ?", ("moved", SID))
    assert [what for _, what in _session_router.MISROUTED] == ["UPDATE of sessions.title"]
    assert _rows(admin.db_path, "SELECT title, file_state FROM sessions") == [("moved", None)]


def test_a_rewind_folds_the_session_first(hot):
    _, store, admin = hot
    _turn(store, 1)
    store.messages.rewind_user_turn(SID, -1)
    assert session_move.state_of(admin, SID) is None
    assert _contents(store) == ["before", "heat"]


def test_a_row_id_alone_finds_the_sessions_file(hot):
    _, store, admin = hot
    _turn(store, 1)
    row_id = _rows(_file(admin), "SELECT MAX(id) FROM messages")[0][0]
    assert _rows(admin.db_path, "SELECT COUNT(*) FROM messages WHERE id = ?", row_id) == [(0,)]
    assert store.messages.message_storage_state(row_id) is not None
    assert session_move.state_of(admin, SID) == "file"


def test_the_wal_of_a_session_in_use_does_not_grow_with_its_turns(hot, monkeypatch):
    _, store, admin = hot
    monkeypatch.setattr(session_file, "CHECKPOINT_EVERY_WRITES", 5)
    wal = Path(f"{_file(admin)}-wal")
    sizes = []
    for number in range(40):
        store.messages.append(SID, NewMessage(role="user" if number % 2 else "assistant", content=f"{number}" * 2000))
        sizes.append(wal.stat().st_size)
    assert max(sizes[20:]) <= max(sizes[:20])


@pytest.mark.parametrize("child_first", [False, True], ids=["ended then continued", "continued then ended"])
def test_a_conversation_has_one_lease_when_a_compression_continues_it(hot, child_first):
    """The continuation of a delegated session carries the ``_delegate_from`` of its parent, and the walk to the live
    tip does not step to it: the lease was looked for in two files, and two turns ran."""
    _, store, admin = hot
    marker = {"_delegate_from": "the-parent"}
    store.sessions.create(NewSession("part-1", "cli", parent_session_id=SID, model_config=marker))
    steps = [lambda: store.sessions.end("part-1", "compression"),
             lambda: store.sessions.create(NewSession("part-2", "cli", parent_session_id="part-1", model_config=marker))]
    session_move.heat(admin, "part-1")
    assert store.coordination.try_acquire_turn_lease(session_id="part-1", holder="turn", ttl_seconds=300.0)
    for step in reversed(steps) if child_first else steps:
        step()
        for part in ("part-1", "part-2"):
            if store.sessions.get(part) is not None and part not in session_move.sessions_in_files(admin):
                session_move.heat(admin, part)
    for part in ("part-1", "part-2"):
        assert not store.coordination.try_acquire_turn_lease(session_id=part, holder="another", ttl_seconds=300.0)
        assert store.coordination.turn_lease_holder(session_id=part) == "turn"
        assert store.coordination.turn_lease_expires_at(session_id=part, holder="turn") is not None
    store.messages.append("part-2", NewMessage(role="user", content="goes on"), turn_lease_holder="turn")
    assert [row.content for row in store.messages.read_transcript("part-2")] == ["goes on"]
    assert session_move.sessions_in_files(admin) == ["part-1", "part-2", SID]


def test_an_archive_that_only_a_file_names_is_not_taken_for_one_nobody_names(hot):
    """The collector deletes what ``archives_named`` does not return."""
    _, store, _ = hot
    store.maintenance.index_archives(budget_s=30)
    name = f"{'a' * 8}_call.txt"
    store.messages.append(SID, NewMessage(role="user", content=f"saved to cache/spillover/{name}"))
    assert store.messages.archives_named([name, "other.txt"]) == {name}


def test_a_platform_message_that_only_a_file_holds_is_known(hot):
    """A restart runs again each message of the platform that the store does not know."""
    _, store, _ = hot
    store.messages.append(SID, NewMessage(role="user", content="hi", platform_message_id="42"))
    assert [store.messages.knows_platform_message_id(mid, unless_flag="unanswered") for mid in ("42", "43")] == [True, False]


def test_media_that_only_a_file_mentions_is_held(hot, tmp_path):
    _, store, _ = hot
    store.maintenance.index_archives(budget_s=30)
    digest = "b" * 64
    reference = {"path": f"/media/{digest}/cat.png", "sha256": digest}
    store.messages.append(SID, NewMessage(role="user", content=f"see {reference['path']}"))
    assert store.admissions.history_mentions([reference])[1] == {reference["path"]}


def _segments(store, *children: str, root: str = "root") -> None:
    """A conversation that ended for a compression, and sessions that each continue it, the newest last."""
    store.sessions.create(NewSession(root, "cli"))
    store.sessions.end(root, "compression")
    for child in children:
        store.sessions.create(NewSession(child, "cli", parent_session_id=root))


def test_media_named_in_a_file_that_was_folded_since_the_first_look_is_held(hot, tmp_path):
    """Prism 3087111024bd: the folded row has an id of the file's block, below the watermark of ``state.db``."""
    _, store, admin = hot
    store.sessions.create(NewSession("other", "cli"))
    store.messages.append("other", NewMessage(role="user", content="a higher id"))
    store.maintenance.index_archives(budget_s=30)
    digest = "c" * 64
    reference = {"path": f"/media/{digest}/cat.png", "sha256": digest}
    watermark, mentioned = store.admissions.history_mentions([reference])
    assert not mentioned
    store.messages.append(SID, NewMessage(role="user", content=f"see {reference['path']}"))
    session_move.fold(admin, SID)
    assert _rows(admin.db_path, "SELECT MAX(id) FROM messages WHERE session_id = ?", SID)[0][0] < watermark
    from persistence.sqlite.authority._admission_media import unheld_media
    candidates, held = unheld_media(store.holder(), [reference], after_id=watermark, retain_history=True, media_root=tmp_path)
    assert candidates == [] and reference["path"] in held


def test_a_lease_is_seen_from_a_continuation_that_does_not_hold_it(hot):
    """Prism 66a8f571e92f: the lease is with the live segment, whichever segment is asked about."""
    from persistence.sqlite.authority._runtime_guards import has_active_branch_turn

    _, store, admin = hot
    _segments(store, "older", "newer")
    session_move.heat(admin, "newer")
    assert store.coordination.try_acquire_turn_lease(session_id="newer", holder="turn")
    holder = store.holder()
    with holder._read_ctx() as conn:
        assert [has_active_branch_turn(holder, conn, [part]) for part in ("older", "newer")] == [True, True]


def test_the_row_a_session_had_before_its_heat_does_not_answer_for_its_file(hot):
    """Prism 5d89175a42d5: the restart backfill skipped a message whose flag was set after the heat."""
    _, store, admin = hot
    session_move.fold(admin, SID)
    row = store.messages.append(SID, NewMessage(role="user", content="hi", platform_message_id="42"))
    session_move.heat(admin, SID)
    assert store.messages.knows_platform_message_id("42", unless_flag="unanswered")
    store.messages.merge_message_display_metadata(SID, row, display_kind=None, display_metadata={"unanswered": True})
    assert not store.messages.knows_platform_message_id("42", unless_flag="unanswered")


def test_a_long_chain_has_the_same_lease_in_its_file_and_in_state_db(hot):
    """Prism 496979f88b07: the file's registry stopped at 100 ancestors and the lease key with it."""
    _, store, admin = hot
    parts = [f"part-{number}" for number in range(103)]
    with closing(sqlite3.connect(admin.db_path)) as conn, conn:
        conn.executemany("INSERT INTO sessions (id, source, started_at, parent_session_id, ended_at, end_reason) VALUES (?, 'cli', ?, ?, ?, ?)",
                         [(part, number, parts[number - 1] if number else None, *((number, "compression") if part != parts[-1] else (None, None)))
                          for number, part in enumerate(parts)])
    tip = parts[-1]
    assert store.coordination.try_acquire_turn_lease(session_id=tip, holder="turn")
    session_move.heat(admin, tip)
    assert store.coordination.turn_lease_holder(session_id=tip) == "turn"
    assert not store.coordination.try_acquire_turn_lease(session_id=tip, holder="other")
    store.messages.append(tip, NewMessage(role="user", content="goes on"), turn_lease_holder="turn")


def test_a_lease_taken_while_the_session_was_heated_is_not_left_in_state_db(hot, monkeypatch):
    """Prism c05922b26f0c: no guard trigger is on the lease table, so the write has to look again."""
    from persistence.sqlite.authority import coordination

    _, store, admin = hot
    session_move.fold(admin, SID)
    found = coordination.lease_holder

    def heated_after_the_look(home, session_id):
        place = found(home, session_id)
        monkeypatch.setattr(coordination, "lease_holder", found)
        session_move.heat(admin, SID)
        assert store.coordination.try_acquire_turn_lease(session_id=SID, holder="first")
        return place

    monkeypatch.setattr(coordination, "lease_holder", heated_after_the_look)
    assert not store.coordination.try_acquire_turn_lease(session_id=SID, holder="second")
    assert store.coordination.turn_lease_holder(session_id=SID) == "first"


def test_the_file_of_another_heat_is_neither_read_nor_written(hot):
    """Prism 5adfe15707e0: a ``state.db`` put back hands the same block to another heat."""
    _, store, admin = hot
    with closing(sqlite3.connect(admin.db_path)) as conn, conn:
        conn.execute("UPDATE session_file_positions SET heat = heat + 1 WHERE session_id = ?", (SID,))
    with pytest.raises(SessionFileRefused, match="another heat"):
        store.messages.append(SID, NewMessage(role="user", content="lost"))
    with pytest.raises(SessionFileRefused, match="another heat"):
        store.messages.read_conversation(SID)
    assert _rows(_file(admin), "SELECT COUNT(*) FROM messages") == [(2,)]


def test_a_damaged_file_stays_registered_when_a_verb_wants_it_folded(hot):
    """Prism 4c671104bdd7: only the owner's own fold gives a file up; a rewind is not that."""
    _, store, admin = hot
    _turn(store, 1)
    store.holder().session_files.drop(SID)
    path = _file(admin)
    path.write_bytes(b"not a database" * 1000)
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    with pytest.raises(SessionFileDamaged):
        store.messages.rewind_user_turn(SID, -1)
    assert session_move.state_of(admin, SID) == "file" and path.exists()


def test_a_worker_that_may_not_read_a_session_does_not_fold_it(hot):
    """Prism a6b13611a5fa: the fold came before the refusal, and a refusal does not take a fold back."""
    from persistence.core.errors import AuthorityRefusal
    from persistence.workers.executions import WorkerKind

    _, store, admin = hot
    store.sessions.create(NewSession("assigned", "cli"))
    epoch = store.runtime.begin_epoch(instance_id="instance")
    store.worker_executions.register(epoch=epoch, execution_id="exec", session_id="assigned", generation=0,
                                     kind=WorkerKind.COMPUTE, adoption_secret="adoption-secret-0123456789abcdef")
    named = {"epoch": epoch, "execution_id": "exec", "session_id": "assigned", "generation": 0, "sequence": 1, "target_session_id": SID}
    compression = store.worker_executions
    for ask in (lambda: compression.compression_session_context(**named), lambda: compression.compression_lineage_view(**named),
                lambda: compression.cleanup_compression_lock(**named, holder="h"), lambda: compression.cleanup_turn_lease(**named, holder="h")):
        with pytest.raises(AuthorityRefusal, match="permission_denied"):
            ask()
    assert session_move.state_of(admin, SID) == "file"


def test_ending_the_live_continuation_does_not_let_a_second_turn_in(hot):
    """Prism 879b90278185: the open sibling became the live segment, in another database than the lease."""
    _, store, admin = hot
    _segments(store, "older", "newer")
    session_move.heat(admin, "newer")
    assert store.coordination.try_acquire_turn_lease(session_id="newer", holder="first")
    store.sessions.end("newer", "user_exit")
    assert not store.coordination.try_acquire_turn_lease(session_id="older", holder="second")
    assert store.coordination.turn_lease_holder(session_id="older") == "first"


_WRITER = textwrap.dedent("""
    import sys
    from persistence import ProfileScope
    from persistence.conversation.messages import NewMessage
    from persistence.sqlite import SQLiteBackend
    from pathlib import Path
    home, first = Path(sys.argv[1]), int(sys.argv[2])
    scope = ProfileScope(profile_dir=home, name=home.name)
    store = SQLiteBackend({scope.hermes_home_key: home / "state.db"}, session_files=True).open(scope)
    assert store.coordination.try_acquire_turn_lease(session_id="router-session", holder=f"pid:{first}", ttl_seconds=0.1)
    for number in range(first, first + 100000):
        store.messages.append_batch("router-session", [NewMessage(role="user" if number % 2 else "assistant", content=f"row {number}")],
                                    turn_lease_holder=f"pid:{first}", turn_lease_ttl_seconds=0.1)
        print(number, flush=True)
""")


def test_a_killed_writer_loses_no_acknowledged_row(hot):
    _, store, admin = hot
    acknowledged: list[int] = []
    for kill in range(10):
        first = (kill + 1) * 1_000_000
        writer = subprocess.Popen([sys.executable, "-c", _WRITER, str(admin.db_path.parent), str(first)],
                                  stdout=subprocess.PIPE, text=True, cwd=Path(__file__).parents[3], env=os.environ)
        for _ in range(5 + 3 * kill):
            acknowledged.append(int(writer.stdout.readline()))
        time.sleep(0.003 * kill)  # health: allow HX013 -- each kill lands at another moment of a write
        writer.send_signal(signal.SIGKILL)
        acknowledged += [int(line) for line in writer.stdout.read().split("\n")[:-1]]
        writer.wait()
        stored = [row[0] for row in _rows(_file(admin), "SELECT content FROM messages WHERE content LIKE 'row %' ORDER BY id")]
        assert len(stored) == len(set(stored))
        assert set(stored) >= {f"row {number}" for number in acknowledged}
        wait_until(lambda: (store.coordination.turn_lease_expires_at(session_id=SID, holder=f"pid:{first}") or 0) < time.time(),
                   what="the dead writer's lease running out")
    _turn(store, 1)
    assert _contents(store)[-1] == "reply 1"
    assert _rows(admin.db_path, "SELECT COUNT(*) FROM messages")[0][0] == 2
