"""The words of a deleted chat leave the full-text indexes of ``state.db``: FTS5 keeps a deleted row's words, their
positions and its own delete marker in the segments of the index until those are merged."""
import json
import math
import random
import shutil
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from gateway.run_housekeeping_disk import housekeeping_settled_results
from persistence.conversation.messages import NewMessage
from persistence.conversation.sessions import NewSession
from persistence.sqlite import _side_checkpoint
from persistence.sqlite.admin import _maintenance as admin_maintenance
from persistence.sqlite.conversation._store import retirement
from persistence.sqlite.housekeeping import _index_scrub, maintenance
from persistence_assembly import open_persistence, profile_scope
import session_retention
from session_retention import after_sessions_removed, finish_deletes
from sqlite_support import is_sqlite_wal_reset_vulnerable
from tests.fixtures.storage_holder import optimize_fts, raw_holder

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
    assert _held(tmp_path, "heron") and gone & _rows_in_index(tmp_path, "messages_fts")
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


def _marked_rows(store, home):
    """A second delete whose words an ordinary merge has left in both indexes, in one segment. The levels of the first
    pass are still there, empty. One message longer than all the others brings every segment down to the first level, so
    the merge writes to the second one, not to the last, and keeps the delete markers."""
    _delete(store, home, "gone")
    assert finish_deletes(store)
    store.sessions.create(NewSession(session_id="second", source="cli"))
    store.messages.append("second", NewMessage(role="user", content=" ".join(f"plover{n}" for n in range(3000))))
    rows = _rows_of(store, "second")
    _delete(store, home, "second")
    for index in INDEXES:
        raw_holder(store)._execute_write(
            lambda conn, index=index: conn.execute(f"INSERT INTO {index}({index}, rank) VALUES('merge', -1000)"))
        assert rows <= _rows_in_index(home, index)
    return rows


@pytest.mark.parametrize("words", [1, 60], ids=["one-page segments", "longer segments"])
def test_every_later_delete_in_a_store_leaves_no_row_or_marker(tmp_path, words):
    """Each pass leaves the index on other levels than it found it, and FTS5's own merges move it again."""
    sizes = random.Random(7)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _chat(store, "kept", "bittern", messages=20)
        for n in range(12):
            _chat(store, f"gone {n}", " ".join(f"heron{n}x{k}" for k in range(words)), messages=sizes.choice([1, 5, 30, 50]))
            _delete(store, tmp_path, f"gone {n}")
            while not store.maintenance.scrub_index(budget_s=0):
                pass
            for index in INDEXES:
                assert _rows_in_index(tmp_path, index) == _rows_of(store, "kept"), (n, index)
        assert len(store.search.search_messages("bittern", limit=50)) == 20


def _levels(store, index):
    """The segments on each level of *index*, lowest first (the "structure record", row 10 of its data)."""
    with raw_holder(store)._read_ctx() as conn:
        block = conn.execute(f"SELECT block FROM {index}_data WHERE id=10").fetchone()[0]
    count, at = _varint(block, 4)
    levels = []
    for _ in range(2):  # how many segments, a write counter
        _, at = _varint(block, at)
    for _ in range(count):
        _merging, at = _varint(block, at)
        segments, at = _varint(block, at)
        for _ in range(3 * segments):
            _, at = _varint(block, at)
        levels.append(segments)
    return levels


def _healthy(store, index):
    raw_holder(store)._execute_write(lambda conn: conn.execute(f"INSERT INTO {index}({index}, rank) VALUES('integrity-check', 1)"))


def test_the_levels_of_the_indexes_do_not_grow_with_the_chats_deleted(store, tmp_path):
    """FTS5 adds levels to an index with every merge of all of it, takes none away, and lets one message's automatic merge
    write 64 pages for each: at 65 levels some messages took over a second beside a pass."""
    most = _index_scrub.LEVELS_KEPT + 2
    assert most < 20
    for n in range(8):
        _chat(store, f"gone {n}", f"heron{n}")
        _delete(store, tmp_path, f"gone {n}")
        for _step in range(100):  # a pass that never ends must fail here, not hang the suite
            done = store.maintenance.scrub_index(budget_s=0)
            assert all(len(_levels(store, index)) <= most for index in INDEXES), n
            if done:
                break
        else:
            pytest.fail(f"the pass after delete {n} is not over after 100 steps")
    for index in INDEXES:
        _healthy(store, index)
        assert _rows_in_index(tmp_path, index) == _rows_of(store, "kept") | _rows_of(store, "gone")


@pytest.mark.parametrize("clean", ["pass", "optimize"])
def test_an_index_that_already_has_many_levels_comes_down(store, tmp_path, monkeypatch, clean):
    """As an earlier release leaves it; a connection that has read the index before goes on finding the same messages."""
    with monkeypatch.context() as earlier:
        earlier.setattr(_index_scrub, "_drop_empty_levels", lambda *_: None)
        for _merge in range(100):  # an SQLite that adds levels more slowly must not keep the suite here
            if len(_levels(store, INDEXES[1])) >= 60:
                break
            for index in INDEXES:
                raw_holder(store)._execute_write(lambda conn, index=index: _index_scrub.spread_segments(conn, index))
        else:
            pytest.fail(f"SQLite {sqlite3.sqlite_version} stays at {len(_levels(store, INDEXES[1]))} levels")
    find = "SELECT COUNT(*) FROM messages_fts WHERE messages_fts MATCH 'bittern'"
    with closing(sqlite3.connect(tmp_path / "state.db")) as other:
        assert other.execute(find).fetchone()[0] == 12
        _delete(store, tmp_path, "gone")
        if clean == "pass":
            assert finish_deletes(store)
        else:
            assert optimize_fts(store) == len(INDEXES)
        for index in INDEXES:
            assert len(_levels(store, index)) <= _index_scrub.LEVELS_KEPT + 2
            _healthy(store, index)
            assert _rows_in_index(tmp_path, index) == _rows_of(store, "kept")
        assert other.execute(find).fetchone()[0] == 12
        assert len(store.search.search_messages("bittern", limit=50)) == 12


def test_dropping_levels_keeps_segments_their_order_and_an_open_merge(store):
    """The empty levels go from the top; a merge that is open reads one level and writes to the next."""
    index = INDEXES[0]
    conn = raw_holder(store)._conn

    def record(levels):
        body = b"".join(bytes([merging, len(segments)]) + b"".join(bytes([n, 1, 1]) for n in segments) for merging, segments in levels)
        return b"\0\0\0\7" + bytes([len(levels), sum(len(segments) for _, segments in levels), 0x81, 0x05]) + body

    def dropped(block):
        conn.execute(f"UPDATE {index}_data SET block=? WHERE id=10", (block,))
        _index_scrub._drop_empty_levels(conn, index)
        return conn.execute(f"SELECT block FROM {index}_data WHERE id=10").fetchone()[0]
    none = (0, [])
    conn.execute("BEGIN IMMEDIATE")
    try:
        assert dropped(record([(0, [9]), none, (0, [7, 8]), *[none] * 20, (2, [5, 6]), (0, [4]), none, none, (0, [3])])) == record(
            [(0, [9]), none, (0, [7, 8]), *[none] * 5, (2, [5, 6]), (0, [4]), (0, [3])])
        for unchanged in (record([(0, [2]), none, (0, [1])]), b"\0\0\0\7\xff\0\0\1" + bytes([40, 0, 0]) + bytes(80)):
            assert dropped(unchanged) == unchanged
    finally:
        conn.rollback()


def _record(levels, total=None):
    """A structure record of *levels*, each the count of its segments; *total* is what it says of all of them."""
    def varint(value):
        return bytes([value]) if value < 128 else bytes([0x80 | value >> 7, value & 127])
    body = b"".join(bytes([0, segments]) + b"\1\1\1" * segments for segments in levels)
    return b"\0\0\0\7" + varint(len(levels)) + varint(sum(levels) if total is None else total) + b"\5" + body


@pytest.mark.parametrize("block, reason", [
    pytest.param(_record([1] * 128 + [0] * 2), "ValueError: 128 levels", id="128 levels in use"),
    pytest.param(_record([1] + [0] * 40) + b"\0", "ValueError: 1 bytes after", id="a byte too many"),
    pytest.param(_record([1] + [0] * 40, total=2), "1 segments for 2", id="another total of segments"),
    pytest.param(_record([1] + [0] * 40)[:-1], "IndexError", id="cut short"),
])
def test_a_structure_record_that_reads_oddly_is_left_alone_and_named_once(store, monkeypatch, caplog, block, reason):
    monkeypatch.setattr(_index_scrub, "_trim_failure_logged", False)
    conn = raw_holder(store)._conn
    conn.execute("BEGIN IMMEDIATE")
    try:
        for index in INDEXES:
            conn.execute(f"UPDATE {index}_data SET block=? WHERE id=10", (block,))
            _index_scrub._trim_levels(conn, index)
            assert conn.execute(f"SELECT block FROM {index}_data WHERE id=10").fetchone()[0] == block
    finally:
        conn.rollback()
    line, = [record.getMessage() for record in caplog.records if "empty levels" in record.getMessage()]
    assert INDEXES[0] in line and reason in line


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "setconfig"), reason="Python 3.12 can put SQLite in defensive mode")
@pytest.mark.parametrize("clean", ["pass", "optimize"])
def test_an_sqlite_that_refuses_the_trim_still_clears_a_deleted_chat(store, tmp_path, monkeypatch, caplog, clean):
    """Defensive mode refuses a write to an index's own tables, except FTS5's."""
    monkeypatch.setattr(_index_scrub, "_trim_failure_logged", False)
    for n in range(8):  # well past LEVELS_KEPT, so that there is something to trim
        with monkeypatch.context() as earlier:
            earlier.setattr(_index_scrub, "_drop_empty_levels", lambda *_: None)
            _chat(store, f"gone {n}", f"plover{n}")
            _delete(store, tmp_path, f"gone {n}")
            assert finish_deletes(store)
    raw_holder(store)._conn.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
    _delete(store, tmp_path, "gone")
    if clean == "pass":
        housekeeping_settled_results()
        assert not _index_due(store) and _held(tmp_path, "heron") == []
    else:
        assert optimize_fts(store) == len(INDEXES)
    for index in INDEXES:
        assert len(_levels(store, index)) > _index_scrub.LEVELS_KEPT + 2  # the trim was refused
        _healthy(store, index)
        assert _rows_in_index(tmp_path, index) == _rows_of(store, "kept")
    line, = [record.getMessage() for record in caplog.records if "empty levels" in record.getMessage()]
    assert INDEXES[0] in line and "OperationalError" in line


def test_a_trim_that_ends_the_transaction_ends_the_step(store, tmp_path, monkeypatch):
    """SQLite rolls all of it back at a full disk; what the step did after that would commit statement by statement."""
    def full(conn, _table):
        conn.rollback()
        raise sqlite3.OperationalError("database or disk is full")
    _delete(store, tmp_path, "gone")
    before = {index: _index_file(store, index) for index in INDEXES}
    with monkeypatch.context() as failing:
        failing.setattr(_index_scrub, "_drop_empty_levels", full)
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            raw_holder(store)._execute_write(_index_scrub.scrub_index_step)
    assert {index: _index_file(store, index) for index in INDEXES} == before
    assert finish_deletes(store) and not _index_due(store)


@pytest.mark.parametrize("layout", ["content", "content, content=''"], ids=["inline", "contentless"])
def test_the_next_merge_does_not_write_the_dropped_levels_back(layout):
    """A connection keeps the structure record it last read. The filler's delete reads it in the inline layout."""
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        conn.execute(f"CREATE VIRTUAL TABLE t USING fts5({layout})")
        conn.execute("INSERT INTO t(t, rank) VALUES('usermerge', 2)")
        conn.executemany("INSERT INTO t(rowid, content) VALUES(?, ?)", [(n, f"bittern {n}") for n in range(1, 30)])
        for _pass in range(12):
            conn.execute("BEGIN IMMEDIATE")
            _index_scrub.spread_segments(conn, "t")
            conn.execute("INSERT INTO t(t, rank) VALUES('merge', -100)")
            conn.execute("COMMIT")
            block = conn.execute("SELECT block FROM t_data WHERE id=10").fetchone()[0]
            assert _varint(block, 4)[0] <= _index_scrub.LEVELS_KEPT + 2


def test_a_pass_clears_markers_an_earlier_merge_kept(store, tmp_path):
    rows = _marked_rows(store, tmp_path)
    assert _index_due(store) and finish_deletes(store)
    for index in INDEXES:
        assert not rows & _rows_in_index(tmp_path, index)


def test_sessions_optimize_clears_markers_an_earlier_merge_kept(store, tmp_path):
    """A store that an earlier release left like this has no delete due, so no pass comes: the command is the way out."""
    rows = _marked_rows(store, tmp_path)
    assert optimize_fts(store) == len(INDEXES)
    for index in INDEXES:
        assert not rows & _rows_in_index(tmp_path, index)
        with raw_holder(store)._read_ctx() as conn:
            assert not conn.execute(f"SELECT 1 FROM {index} WHERE {index} MATCH 'xxx'").fetchall()


def test_a_pass_an_earlier_release_left_open_starts_again_on_both_indexes(store, tmp_path):
    """It began its merges without ``spread_segments``, and those it had finished may have kept the markers."""
    rows = _marked_rows(store, tmp_path)
    holder = raw_holder(store)
    mark = holder.get_meta_committed("fts.scrub.due.v1")
    holder.set_meta(_index_scrub.PASS_KEY, json.dumps({"mark": mark, "left": [INDEXES[1]], "begun": True}))
    assert not store.maintenance.scrub_index(budget_s=0) and holder.get_meta_committed("fts.scrub.due.v1") == mark
    assert finish_deletes(store)
    for index in INDEXES:
        assert not rows & _rows_in_index(tmp_path, index)


def _index_file(store, index):
    with raw_holder(store)._read_ctx() as conn:
        return [tuple(row) for row in conn.execute(f"SELECT id, block FROM {index}_data ORDER BY id")]


def test_a_second_optimize_leaves_an_unchanged_index_alone(store, tmp_path):
    """A rewrite holds the write lock for as long as the index is large, and every automatic VACUUM asks for one."""
    assert optimize_fts(store) == len(INDEXES)
    before = {index: _index_file(store, index) for index in INDEXES}
    assert optimize_fts(store) == len(INDEXES)
    assert {index: _index_file(store, index) for index in INDEXES} == before
    rows = _rows_of(store, "gone")
    _delete(store, tmp_path, "gone")
    assert optimize_fts(store) == len(INDEXES)
    for index in INDEXES:
        assert not rows & _rows_in_index(tmp_path, index)


def test_an_interrupted_optimize_gives_the_write_lock_back(store, tmp_path, monkeypatch):
    def interrupted(conn, table):
        raise KeyboardInterrupt
    monkeypatch.setattr(admin_maintenance, "optimize_index", interrupted)
    with pytest.raises(KeyboardInterrupt):
        optimize_fts(store)
    assert not raw_holder(store)._conn.in_transaction
    with closing(sqlite3.connect(tmp_path / "state.db", timeout=0)) as other:
        other.execute("BEGIN IMMEDIATE")


def test_segments_names_the_pages_an_index_has(store):
    _fill(store, messages=4)
    conn = raw_holder(store)._conn
    for index in INDEXES:
        found = _index_scrub.segments(conn, index)
        pages = [(segment << 37) + page for segment, first, last in found for page in range(first, last + 1)]
        there = {key for (key,) in conn.execute(f"SELECT id FROM {index}_data WHERE id > 10 AND NOT (id >> 31 & 63)")}
        assert found and set(pages) == there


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


def _fill(store, messages=40):
    """Indexes of a few MB, each in one segment that every pass has to rewrite."""
    text = random.Random(1)
    for _ in range(messages):
        store.messages.append("kept", NewMessage(role="user", content=" ".join(f"{text.getrandbits(40):x}" for _ in range(5000))))


def _wal(home):
    return (home / "state.db-wal").stat().st_size


def _index_due(store):
    return raw_holder(store).get_meta_committed("fts.scrub.due.v1") is not None


def _wal_peak(store, home, monkeypatch, passes):
    """The largest ``-wal`` beside a pass; the store's own checkpoint, every 50 writes, is off. A message is written
    during each checkpoint of the pass and is not copied by it (the read holds it back, as a commit in the middle of the
    copy does): the next step then finds a log that is not all copied."""
    holder, step, peak = raw_holder(store), maintenance.scrub_index_step, [0]
    passive = _side_checkpoint.passive_checkpoint
    monkeypatch.setattr(holder, "_kick_wal_checkpoint", lambda: None)

    def beside_a_message(*args):
        with closing(sqlite3.connect(home / "state.db", isolation_level=None)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM state_meta").fetchone()
            store.messages.append("kept", NewMessage(role="user", content="a later line"))
            passive(*args)
    monkeypatch.setattr(_side_checkpoint, "passive_checkpoint", beside_a_message)

    def measured(conn):
        peak[0] = max(peak[0], _wal(home))
        return step(conn)
    monkeypatch.setattr(maintenance, "scrub_index_step", measured)
    done = [store.maintenance.scrub_index(budget_s=600) for _ in range(passes)]
    return max(peak[0], _wal(home)), done


needs_wal = pytest.mark.skipif(is_sqlite_wal_reset_vulnerable(), reason="the store keeps no -wal on this SQLite")


def test_a_step_stops_long_before_the_index_is_merged(store, tmp_path):
    """A step holds the write lock for as long as it writes."""
    _fill(store)
    _delete(store, tmp_path, "gone")
    steps = 1
    while not raw_holder(store)._execute_write(_index_scrub.scrub_index_step):
        steps += 1
    assert steps > 10


def test_a_pass_is_off_the_write_lock_for_as_long_as_it_was_on_it(store, monkeypatch):
    now, slept, held = [0.0], [], iter([0.01, 0.2, 0.03])

    def step(conn):
        took = next(held, None)
        now[0] += took or 0
        return took is None

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds
    raw_holder(store)._execute_write(retirement.mark_index_scrub_due)
    monkeypatch.setattr(raw_holder(store), "_execute_write", lambda fn, **_: fn(raw_holder(store)._conn))
    monkeypatch.setattr(maintenance, "scrub_index_step", step)
    monkeypatch.setattr(maintenance, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep))
    assert store.maintenance.scrub_index(budget_s=60)
    assert slept == pytest.approx([0.01, 0.2, 0.03])


def test_no_merge_touches_an_index_set_aside_as_damaged(store, tmp_path, monkeypatch):
    _delete(store, tmp_path, "gone")
    monkeypatch.setattr(raw_holder(store), "_fts_stale", True)
    monkeypatch.setattr(maintenance, "scrub_index_step", lambda conn: pytest.fail("a merge on a damaged index"))
    assert not store.maintenance.scrub_index(budget_s=60) and _index_due(store)


def test_a_pass_does_not_answer_for_a_chat_deleted_after_its_index_was_done(store, tmp_path, monkeypatch):
    monkeypatch.setattr(_index_scrub, "STEP_PAGES", 1)
    _chat(store, "gone too", "plover")
    gone = _rows_of(store, "gone") | _rows_of(store, "gone too")
    _delete(store, tmp_path, "gone")
    holder = raw_holder(store)
    while '"left": ["messages_fts_trigram"], "begun": true' not in (holder.get_meta_committed(_index_scrub.PASS_KEY) or ""):
        assert not store.maintenance.scrub_index(budget_s=0)
    _delete(store, tmp_path, "gone too")
    while not store.maintenance.scrub_index(budget_s=0):
        pass
    assert not _index_due(store)
    for index in INDEXES:
        assert not gone & _rows_in_index(tmp_path, index)


def test_a_cleared_chat_that_is_then_deleted_leaves_no_words(store, tmp_path):
    kept = _rows_of(store, "kept")
    store.messages.clear_transcript("gone")
    _delete(store, tmp_path, "gone")
    housekeeping_settled_results()
    for index in INDEXES:
        assert _rows_in_index(tmp_path, index) == kept
    assert _held(tmp_path, "heron") == []


@needs_wal
def test_a_pass_keeps_the_write_ahead_log_small(store, tmp_path, monkeypatch):
    monkeypatch.setattr(maintenance, "CHECKPOINT_STEPS", 2, raising=False)
    _fill(store)
    _delete(store, tmp_path, "gone")
    size = (tmp_path / "state.db").stat().st_size
    peak, done = _wal_peak(store, tmp_path, monkeypatch, passes=1)
    assert done == [True] and peak < size / 3


@needs_wal
def test_a_pass_waits_for_a_reader_that_holds_the_log(store, tmp_path, monkeypatch):
    """No checkpoint gets past what an open read may still need, so every further step would only add to the log."""
    monkeypatch.setattr(maintenance, "CHECKPOINT_STEPS", 2, raising=False)
    monkeypatch.setattr(_index_scrub, "WAL_BYTES_MAX", 400_000, raising=False)
    _fill(store)
    _delete(store, tmp_path, "gone")
    with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM messages").fetchone()
        peak, done = _wal_peak(store, tmp_path, monkeypatch, passes=5)
        assert done == [False] * 5 and peak < (tmp_path / "state.db").stat().st_size / 3
    assert finish_deletes(store, index_budget_s=600) and _held(tmp_path, "heron") == []


@needs_wal
def test_an_unfinished_pass_leaves_an_empty_log(store, tmp_path):
    _fill(store)
    _delete(store, tmp_path, "gone")
    assert not finish_deletes(store, index_budget_s=0)
    assert _index_due(store) and _wal(tmp_path) == 0


def test_a_disk_short_of_room_puts_the_pass_off(store, tmp_path, monkeypatch, caplog):
    _delete(store, tmp_path, "gone")
    before = _rows_in_index(tmp_path, "messages_fts")
    with monkeypatch.context() as short:
        short.setattr(shutil, "disk_usage", lambda _path: SimpleNamespace(total=1 << 40, used=0, free=200 << 20))
        housekeeping_settled_results()
    assert _index_due(store) and _rows_in_index(tmp_path, "messages_fts") == before
    line, = [record.getMessage() for record in caplog.records if "free disk" in record.getMessage()]
    assert "200 MB are free" in line and "heron" not in line
    housekeeping_settled_results()
    assert not _index_due(store) and _held(tmp_path, "heron") == []


@needs_wal
def test_a_disk_that_fills_during_a_pass_takes_messages_again_after_it(store, tmp_path, monkeypatch):
    """A disk with room for a ``-wal`` of 1 MB: past that every write fails, a pass's and a message's alike."""
    monkeypatch.setattr(_index_scrub, "STEP_PAGES", 20)
    _fill(store)
    _delete(store, tmp_path, "gone")
    holder = raw_holder(store)
    write, full = holder._execute_write, []

    def on_a_small_disk(fn, *args, **kwargs):
        if _wal(tmp_path) > 1 << 20:
            full.append(fn)
            raise sqlite3.OperationalError("database or disk is full")
        return write(fn, *args, **kwargs)
    monkeypatch.setattr(holder, "_execute_write", on_a_small_disk)
    monkeypatch.setattr(holder, "_kick_wal_checkpoint", lambda: None)
    housekeeping_settled_results()
    assert full and _index_due(store)
    store.messages.append("kept", NewMessage(role="user", content="a line after the disk was full"))
    for _tick in range(100):
        if not _index_due(store):
            break
        housekeeping_settled_results()
    assert not _index_due(store) and _held(tmp_path, "heron") == []


@needs_wal
def test_a_pass_that_gets_nowhere_says_so_once(store, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(_index_scrub, "WAL_BYTES_MAX", 0)
    _delete(store, tmp_path, "gone")

    def lines():
        return [record.getMessage() for record in caplog.records if "got nowhere" in record.getMessage()]
    for _again in range(2):
        caplog.clear()
        with closing(sqlite3.connect(tmp_path / "state.db", isolation_level=None)) as reader:
            store.messages.append("kept", NewMessage(role="user", content="a later line"))
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM messages").fetchone()
            store.messages.append("kept", NewMessage(role="user", content="a later line"))
            for _tick in range(4):
                housekeeping_settled_results()
            assert lines() == []
            for _tick in range(8):
                housekeeping_settled_results()
        line, = lines()
        assert "5 tries" in line and "heron" not in line
        store.maintenance.scrub_index(budget_s=0)  # a step: the next stall is a new one
        assert _index_due(store)


def test_the_disk_and_the_log_are_looked_at_every_few_steps(store, tmp_path, monkeypatch):
    """20 steps wrote up to 168 MB to the log of a large store, and the room asked for is 256 MB."""
    monkeypatch.setattr(_index_scrub, "STEP_PAGES", 1)
    _fill(store, messages=4)
    _delete(store, tmp_path, "gone")
    ran, look, step = [], maintenance.room_for_steps, maintenance.scrub_index_step
    monkeypatch.setattr(maintenance, "room_for_steps", lambda holder: ran.append(0) or look(holder))

    def counted(conn):
        ran[-1] += 1
        return step(conn)
    monkeypatch.setattr(maintenance, "scrub_index_step", counted)
    assert store.maintenance.scrub_index(budget_s=math.inf)
    assert len(ran) > 3 and max(ran) <= 30


def test_an_unfinished_pass_does_not_settle_what_the_answer_stores_still_owe(store, tmp_path, monkeypatch):
    _delete(store, tmp_path, "gone")
    raw_holder(store)._execute_write(retirement.mark_wal_scrub_due)
    monkeypatch.setattr(session_retention, "_forget_in_api_stores", lambda _home: False)
    assert not finish_deletes(store, index_budget_s=0)
    assert _index_due(store) and store.maintenance.scrub_due()


@pytest.fixture
def large(monkeypatch):
    """Every index counts as large, and a step is short enough for a pass to take several."""
    monkeypatch.setattr(_index_scrub, "WEEKLY_OVER_BYTES", 0)
    monkeypatch.setattr(_index_scrub, "STEP_PAGES", 1)


def _began_at(store):
    return float(raw_holder(store).get_meta_committed(_index_scrub.BEGAN_AT_KEY))


def _a_week_later(store):
    raw_holder(store).set_meta(_index_scrub.BEGAN_AT_KEY, str(_began_at(store) - _index_scrub.PASS_EVERY_S - 1))


def _tick_steps(monkeypatch):
    """The steps of each of the gateway's ticks from now on, in a list that grows."""
    ran, step = [], maintenance.scrub_index_step
    monkeypatch.setattr(maintenance, "scrub_index_step", lambda conn: ran.append(1) or step(conn))
    return ran


def test_deletes_on_a_large_index_share_one_pass_a_week(store, tmp_path, monkeypatch, large):
    _chat(store, "gone too", "plover")
    _chat(store, "gone last", "whimbrel")
    _delete(store, tmp_path, "gone")
    housekeeping_settled_results()
    assert not _index_due(store), "the first pass does not wait"
    ran, looks = _tick_steps(monkeypatch), []
    monkeypatch.setattr(maintenance, "room_for_steps", lambda holder: looks.append(1) or True)
    for session_id in ("gone too", "gone last"):
        _delete(store, tmp_path, session_id)
        housekeeping_settled_results()
    assert (ran, looks) == ([], []) and _index_due(store), "a tick that waits neither writes nor empties the log"
    assert store.maintenance.scrub_index(budget_s=60) is None and finish_deletes(store) is None
    assert store.search.search_messages("plover", limit=5) == store.search.search_messages("whimbrel", limit=5) == ()
    assert not store.maintenance.scrub_due(), "the log holds nothing of them"
    _a_week_later(store)
    housekeeping_settled_results()
    assert ran and not _index_due(store)
    for index in INDEXES:
        assert _rows_in_index(tmp_path, index) == _rows_of(store, "kept")
    assert _held(tmp_path, "plover") == [] and _held(tmp_path, "whimbrel") == []


def test_a_delete_during_a_weekly_pass_waits_for_the_next_and_the_pass_survives_a_reopen(tmp_path, monkeypatch, large):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _chat(store, "kept", "bittern")
        _chat(store, "gone", "heron")
        _chat(store, "gone too", "plover")
        gone, later = _rows_of(store, "gone"), _rows_of(store, "gone too")
        _delete(store, tmp_path, "gone")
        assert store.maintenance.scrub_index(budget_s=0) is False
        began = _began_at(store)
    with open_persistence(profile_scope(home=tmp_path)) as store:
        holder = raw_holder(store)
        while '"left": ["messages_fts_trigram"]' not in holder.get_meta_committed(_index_scrub.PASS_KEY):
            assert store.maintenance.scrub_index(budget_s=0) is False
        _delete(store, tmp_path, "gone too")  # the first index is done: this one's words stay in it
        housekeeping_settled_results()
        assert holder.get_meta_committed(_index_scrub.PASS_KEY) is None and _began_at(store) == began
        assert not gone & _rows_in_index(tmp_path, INDEXES[0]) and later <= _rows_in_index(tmp_path, INDEXES[0])
        ran = _tick_steps(monkeypatch)
        housekeeping_settled_results()
        assert ran == [] and _index_due(store)
        _a_week_later(store)
        housekeeping_settled_results()
        assert not _index_due(store) and not later & _rows_in_index(tmp_path, INDEXES[0])


def test_a_small_index_is_cleaned_on_the_tick_after_each_delete(store, tmp_path):
    _chat(store, "gone too", "plover")
    for session_id in ("gone", "gone too"):
        _delete(store, tmp_path, session_id)
        housekeeping_settled_results()
        assert not _index_due(store)
    assert _held(tmp_path, "heron") == [] and _held(tmp_path, "plover") == []


def test_the_size_that_counts_is_that_of_the_indexes(store, tmp_path, monkeypatch):
    _delete(store, tmp_path, "gone")
    assert finish_deletes(store)
    _fill(store, messages=4)
    _chat(store, "gone too", "plover")
    _delete(store, tmp_path, "gone too")
    conn = raw_holder(store)._conn
    size = sum(conn.execute(f"SELECT SUM(length(block)) FROM {index}_data").fetchone()[0] for index in INDEXES)
    for limit, waits in ((size * 0.9, True), (size * 1.2, False)):
        monkeypatch.setattr(_index_scrub, "WEEKLY_OVER_BYTES", limit)
        assert _index_scrub.pass_waits(conn) is waits


def test_a_pass_begun_by_a_release_without_the_clock_counts_as_this_weeks(store, tmp_path, monkeypatch, large):
    _chat(store, "gone too", "plover")
    _delete(store, tmp_path, "gone")
    assert store.maintenance.scrub_index(budget_s=0) is False
    raw_holder(store)._execute_write(lambda conn: conn.execute("DELETE FROM state_meta WHERE key=?", (_index_scrub.BEGAN_AT_KEY,)))
    _delete(store, tmp_path, "gone too")
    housekeeping_settled_results()
    assert _index_due(store) and raw_holder(store).get_meta_committed(_index_scrub.PASS_KEY) is None


def test_sessions_optimize_clears_a_large_index_at_once_and_is_this_weeks_pass(store, tmp_path, monkeypatch, large):
    _delete(store, tmp_path, "gone")
    assert finish_deletes(store)
    _chat(store, "gone too", "plover")
    rows = _rows_of(store, "gone too")
    _delete(store, tmp_path, "gone too")
    assert finish_deletes(store) is None
    _a_week_later(store)
    assert optimize_fts(store) == len(INDEXES)
    for index in INDEXES:
        assert not rows & _rows_in_index(tmp_path, index)
    ran = _tick_steps(monkeypatch)
    housekeeping_settled_results()
    assert ran == [] and not _index_due(store), "the tick does not write the index again"
    assert _held(tmp_path, "plover") == []


def test_a_cli_delete_says_that_the_words_wait(store, tmp_path, capsys, large):
    from hermes_cli.sessions_cmd import _clear_search_index
    _delete(store, tmp_path, "gone")
    assert finish_deletes(store)
    _chat(store, "gone too", "plover")
    _delete(store, tmp_path, "gone too")
    _clear_search_index(store)
    said = capsys.readouterr().out
    assert "up to seven days" in said and "hermes sessions optimize" in said
