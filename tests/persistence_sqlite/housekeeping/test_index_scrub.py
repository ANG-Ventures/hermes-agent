"""The words of a deleted chat leave the full-text indexes of ``state.db``: FTS5 keeps a deleted row's words, their
positions and its own delete marker in the segments of the index until those are merged."""
import sqlite3
from contextlib import closing

import pytest

from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.sqlite.housekeeping import _index_scrub, maintenance
from persistence_assembly import open_persistence, profile_scope
from session_retention import after_sessions_removed, finish_deletes
from tests.fixtures.storage_holder import raw_holder

INDEXES = ("messages_fts", "messages_fts_trigram")


def _varint(block, at):
    value = 0
    for n in range(9):
        byte = block[at]
        at += 1
        if n == 8:
            return value << 8 | byte, at
        value = value << 7 | byte & 127
        if byte < 128:
            return value, at


def _rows_in_index(home, index):
    """Every rowid a segment of *index* names, delete markers included (the FTS5 file format, "Segment B-Tree Format").
    A term's rows are read up to the end of its leaf, which short messages never pass."""
    found = set()
    with closing(sqlite3.connect(f"file:{home / 'state.db'}?mode=ro", uri=True)) as conn:
        leaves = [block for (key, block) in conn.execute(f"SELECT id, block FROM {index}_data WHERE id>10 ORDER BY id")
                  if not key >> 36 & 1 and not key >> 31 & 31]
    for block in leaves:
        end_of_leaf = int.from_bytes(block[2:4], "big")
        starts, at, offset = [], end_of_leaf, 0
        while at < len(block):
            step, at = _varint(block, at)
            offset += step
            starts.append(offset)
        for n, start in enumerate(starts):
            end, at = starts[n + 1] if n + 1 < len(starts) else end_of_leaf, start
            if n:
                _prefix, at = _varint(block, at)
            size, at = _varint(block, at)
            at += size
            row = 0
            while at < end:
                step, at = _varint(block, at)
                row += step
                found.add(row)
                size, at = _varint(block, at)
                at += size >> 1
    return found


def _chat(store, session_id, word, messages=12):
    store.sessions.create(NewSession(session_id=session_id, source="cli"))
    for n in range(messages):
        store.messages.append(session_id, NewMessage(role="user", content=f"the {word} number {n} walked past"))


def _rows_of(store, session_id):
    return {row[0] for row in raw_holder(store)._read_all("SELECT id FROM messages WHERE session_id=?", (session_id,))}


def _delete(store, home, session_id):
    removed = store.sessions.delete(session_id, media_root=str(home / "media"))
    after_sessions_removed(store, home, removed, reason="delete")


def _held(home, word):
    return [path.name for path in home.glob("state.db*") if path.is_file() and word.encode() in path.read_bytes().lower()]


@pytest.fixture
def store(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _chat(store, "kept", "bittern")
        _chat(store, "gone", "heron")
        yield store


def test_the_gateways_tick_takes_a_deleted_chats_words_out_of_both_indexes(store, tmp_path):
    kept, gone = _rows_of(store, "kept"), _rows_of(store, "gone")
    for index in INDEXES:
        assert kept | gone <= _rows_in_index(tmp_path, index)
    _delete(store, tmp_path, "gone")
    assert _held(tmp_path, "heron") and gone <= _rows_in_index(tmp_path, "messages_fts")
    housekeeping_settled_results()
    for index in INDEXES:
        assert _rows_in_index(tmp_path, index) == kept
    assert _held(tmp_path, "heron") == []
    assert not store.maintenance.scrub_due() and store.maintenance.scrub_index(budget_s=0)
    assert len(store.search.search_messages("bittern", limit=50)) == len(kept)


def test_a_pass_goes_on_where_a_dead_process_left_it_and_beside_new_messages(tmp_path, monkeypatch):
    monkeypatch.setattr(_index_scrub, "STEP_PAGES", 1)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for n in range(6):
            _chat(store, f"kept {n}", f"bittern{n}", messages=60)
        _chat(store, "gone", "heron", messages=60)
        _delete(store, tmp_path, "gone")
        assert not store.maintenance.scrub_index(budget_s=0)
    calls = 0
    with open_persistence(profile_scope(home=tmp_path)) as store:
        while not store.maintenance.scrub_index(budget_s=0):
            calls += 1
            store.messages.append("kept 0", NewMessage(role="user", content=f"a later line {calls}"))
        assert calls > 3
        live = set().union(*(_rows_of(store, f"kept {n}") for n in range(6)))
        for index in INDEXES:
            assert _rows_in_index(tmp_path, index) == live
        with raw_holder(store)._read_ctx() as conn:
            for index in INDEXES:
                assert conn.execute(f"SELECT COUNT(*) FROM {index} WHERE {index} MATCH 'later'").fetchone()[0] == calls


def test_messages_written_during_a_long_merge_do_not_end_the_pass_early(store, tmp_path, monkeypatch):
    """Two old segments in the merge and one new segment per message: at FTS5's default ``usermerge`` of 4 the newest
    level hides the merge that is still open, and a step then finds nothing to do."""
    monkeypatch.setattr(_index_scrub, "STEP_PAGES", 1)
    for n in range(40):
        words = " ".join(f"w{n * 400 + k:x}" for k in range(400))
        store.messages.append("kept", NewMessage(role="user", content=words))
    for index in INDEXES:
        raw_holder(store)._execute_write(lambda conn, index=index: conn.execute(f"INSERT INTO {index}({index}) VALUES('optimize')"))
    gone = _rows_of(store, "gone")
    _delete(store, tmp_path, "gone")
    for n in range(6):
        assert not store.maintenance.scrub_index(budget_s=0)
        store.messages.append("kept", NewMessage(role="user", content=f"a later line {n}"))
    while not store.maintenance.scrub_index(budget_s=0):
        pass
    for index in INDEXES:
        assert not gone & _rows_in_index(tmp_path, index)


def test_a_chat_deleted_during_a_pass_gets_the_next_one(store, tmp_path, monkeypatch):
    monkeypatch.setattr(_index_scrub, "STEP_PAGES", 1)
    _chat(store, "gone too", "plover")
    _delete(store, tmp_path, "gone")
    assert not store.maintenance.scrub_index(budget_s=0)
    _delete(store, tmp_path, "gone too")
    assert finish_deletes(store)
    for index in INDEXES:
        assert _rows_in_index(tmp_path, index) == _rows_of(store, "kept")
    assert _held(tmp_path, "heron") == [] and _held(tmp_path, "plover") == []


def test_a_busy_store_leaves_the_pass_to_the_next_tick(store, tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "_INDEX_SCRUB_PATIENCE_S", 0.05)
    _delete(store, tmp_path, "gone")
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert not store.maintenance.scrub_index(budget_s=1)
        other.execute("ROLLBACK")
    assert finish_deletes(store) and _held(tmp_path, "heron") == []


@pytest.mark.parametrize("session_id, delete", [("empty", True), ("gone", False)], ids=["an empty chat", "a prune"])
def test_what_leaves_no_words_or_is_not_the_users_delete_starts_no_pass(store, tmp_path, session_id, delete):
    store.sessions.create(NewSession(session_id="empty", source="cli"))
    if delete:
        _delete(store, tmp_path, session_id)
    else:
        store.sessions.end(session_id, "done")
        assert store.maintenance.prune_sessions(older_than_days=0, media_root=str(tmp_path / "media")).deleted_ids
    assert store.maintenance.scrub_index(budget_s=0)
