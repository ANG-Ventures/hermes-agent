"""What ``purge`` and the sweep do with a file that is damaged or is not a session's file (card t_770cbb38, the
sixth reader of #2001): a file that does not read whole is never taken for one that holds nothing, another
program's database is not deleted, and one file that cannot be read costs only itself."""

from __future__ import annotations

import os
import random
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from persistence.core.errors import SessionFileDamaged
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

PAGE = 4096
TURNS = 40
INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', ?, 9.0, ?)"


@pytest.fixture
def lab():
    """``(home, door)`` of a prepared profile holding the sessions ``one`` and ``two`` with one message each."""
    home = profile_home("purge-faults")
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    scope = persistence_assembly.profile_scope(home=home)
    with persistence_assembly.open_persistence(scope) as store:
        for session_id in ("one", "two"):
            seed_session(store, session_id, "telegram")
            seed_messages(store, session_id, {"role": "user", "content": f"{session_id} before the heat"})
    door = persistence_assembly.open_profile_repair(scope, read_only=False)
    door.prepare_session_files()
    yield home, door
    persistence_assembly.close_all_stores()


def _heated_with_turns(home: Path, door, session_id: str = "one") -> Path:
    """The session in its file, which alone holds ``TURNS`` turns; where the file is."""
    door.heat_session(session_id)
    path = session_file.path_for(home, session_id)
    with closing(sqlite3.connect(path)) as conn:
        for index in range(TURNS):
            text = f"ONLYCOPY turn {index} " + "x" * 600
            conn.execute(INSERT, (session_id, text, f"{session_id}-{index}"))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return path


def _set_aside(home: Path, door, session_id: str) -> Path:
    """The session's file as ``release --discard-file`` keeps it in the trash."""
    door.release_session_file(session_id, discard_file=True)
    (kept,) = (home / "sessions" / ".trash").glob(f"{session_id}.db.*.released")
    return kept


def _an_earlier_first_page(tmp_path: Path) -> bytes:
    """Page 1 of a database before any table was made in it: what a lost write of the first page puts back."""
    empty = tmp_path / "empty.db"
    with closing(sqlite3.connect(empty)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE x (a)")
        conn.execute("DROP TABLE x")
    return empty.read_bytes()[:PAGE]


def _the_first_page_create_wrote(tmp_path: Path) -> bytes:
    """Page 1 as ``session_file.create`` first puts it in the file: ``PRAGMA journal_mode=WAL`` on an empty file
    writes a one-page database with no table; the tables reach the file at the first checkpoint."""
    first = tmp_path / "first.db"
    with closing(sqlite3.connect(first)) as conn:
        conn.execute("PRAGMA page_size=4096")
        conn.execute("PRAGMA journal_mode=WAL")
    data = first.read_bytes()
    assert len(data) == PAGE
    return data


def _with_no_message_in_its_tree(data: bytes, tmp_path: Path) -> bytearray:
    """A session's file whose ``messages`` table and its indexes have their root pages back as they were before
    the first row: every page of every message is still in the file, and no query finds one."""
    empty = tmp_path / "empty-session.db"
    session_file.create(empty, "one", 1 << 24, 7).close()
    with closing(sqlite3.connect(empty)) as conn:
        roots = [row[0] for row in conn.execute("SELECT rootpage FROM sqlite_schema WHERE tbl_name = 'messages' "
                                                "AND rootpage > 1")]
    before, damaged = empty.read_bytes(), bytearray(data)
    assert roots and len(before) >= max(roots) * PAGE
    for root in roots:
        damaged[(root - 1) * PAGE:root * PAGE] = before[(root - 1) * PAGE:root * PAGE]
    return damaged


def _turns_in(path: Path) -> int:
    data = path.read_bytes()
    return sum(f"ONLYCOPY turn {turn} ".encode() in data for turn in range(TURNS))


def _trash(home: Path) -> list[Path]:
    return sorted(entry for entry in (home / "sessions" / ".trash").iterdir()
                  if not entry.name.endswith(("-wal", "-shm")))


# ── F1: a file that does not read whole never "holds nothing" ──


def test_a_purge_keeps_a_damaged_file_whose_first_page_shows_no_table(lab, tmp_path):
    """The sixth reader's F1, through the verbs: the file is the only copy of 40 turns, its first page goes back
    to an earlier state, the fold sets it aside as ``*.damaged`` and says it is kept. The purge then deleted it:
    its schema showed no ``sessions`` and no ``messages`` table, which passed for "holds nothing"."""
    home, door = lab
    path = _heated_with_turns(home, door)
    data = bytearray(path.read_bytes())
    data[:PAGE] = _an_earlier_first_page(tmp_path)
    path.write_bytes(data)
    with pytest.raises(SessionFileDamaged):
        door.fold_session("one")
    (kept,) = _trash(home)
    assert kept.name.endswith(".damaged") and _turns_in(kept) == TURNS
    for dry_run in (True, False):
        (entry,) = door.purge_session_files(dry_run=dry_run)
        assert not entry["deleted"] and "cannot be read as a session's file" in entry["kept"]
    assert _trash(home) == [kept] and _turns_in(kept) == TURNS


def test_a_purge_keeps_another_programs_database(lab):
    """The same cause: a database with neither table, under a name the trash gives, was deleted."""
    home, door = lab
    foreign = home / "sessions" / ".trash" / "notes.db.17"
    with closing(sqlite3.connect(foreign)) as conn:
        conn.execute("CREATE TABLE notes (x)")
        conn.execute("INSERT INTO notes VALUES ('precious')")
        conn.commit()
    (entry,) = door.purge_session_files()
    assert not entry["deleted"] and entry["kept"]
    with closing(sqlite3.connect(foreign)) as conn:
        assert conn.execute("SELECT x FROM notes").fetchall() == [("precious",)]


def test_the_sweep_keeps_a_damaged_staging_file_of_a_killed_heat(lab, tmp_path):
    """The sweep deletes one thing by itself, a killed heat's staging file that holds no message, on the same
    answer: a staging file whose first page went back was deleted without a person."""
    home, door = lab
    path = _heated_with_turns(home, door)
    data = bytearray(path.read_bytes())
    data[:PAGE] = _an_earlier_first_page(tmp_path)
    left = session_file.heating_path(session_file.path_for(home, "two"), 7)
    left.write_bytes(data)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(left, (old, old))
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 0
    (kept,) = _trash(home)
    assert not left.exists() and kept.name.endswith(".unfinished") and _turns_in(kept) == TURNS
    (entry,) = door.purge_session_files()
    assert not entry["deleted"] and _turns_in(kept) == TURNS


def test_a_staging_file_that_holds_nothing_and_reads_whole_is_still_deleted(lab):
    """What the answer is for: a heat that died before it copied a row."""
    home, door = lab
    path = session_file.path_for(home, "two")
    left = session_file.heating_path(path, 7)
    session_file.create(left, "two", 1 << 24, 7).close()
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(left, (old, old))
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 1
    assert not left.exists() and _trash(home) == []


def test_what_a_killed_heat_left_is_judged_by_the_file_alone_and_compared_with_state_db_only_by_the_purge(lab):
    """Prism c1c2a3ee27b5 on #2001 (``_unfinished`` compares a stale read of ``state.db`` with a fresh one) was
    found at dd2cdf41, where the sweep deleted a staging file that ``state.db`` held alike. As merged, the sweep
    reads no ``state.db`` for it: a staging file that holds a message is set aside even when ``state.db`` holds
    every message of it, so there is no read of the home to go stale. The comparison is the purge's, in one read
    transaction of ``state.db`` under the maintenance reservation."""
    home, door = lab
    door.heat_session("one")  # the file holds what state.db holds of the session, and nothing more
    left = session_file.heating_path(session_file.path_for(home, "one"), 7)
    with closing(sqlite3.connect(f"{session_file.path_for(home, 'one').as_uri()}?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(left)) as target:
        source.backup(target)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(left, (old, old))
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 0
    (kept,) = _trash(home)
    assert not left.exists() and kept.name.endswith(".unfinished")
    (entry,) = door.purge_session_files()
    assert entry["deleted"] and _trash(home) == []


# ── Two Prism findings on #2216 (card t_57d45d64): a file longer than its first page says is not empty ──


def test_a_purge_keeps_a_file_whose_first_page_is_the_one_create_first_wrote(lab, tmp_path):
    """Prism 4d564274094b: ``quick_check`` walks only the pages page 1 declares. The first page a session file
    ever has declares one page and no table, so with it back in front of 40 turns the file read whole and empty,
    and the purge deleted the only copy."""
    home, door = lab
    path = _heated_with_turns(home, door)
    data = bytearray(path.read_bytes())
    data[:PAGE] = _the_first_page_create_wrote(tmp_path)
    path.write_bytes(data)
    with pytest.raises(SessionFileDamaged):
        door.fold_session("one")
    (kept,) = _trash(home)
    assert kept.name.endswith(".damaged") and _turns_in(kept) == TURNS
    for dry_run in (True, False):
        (entry,) = door.purge_session_files(dry_run=dry_run)
        assert not entry["deleted"] and "cannot be read as a session's file" in entry["kept"]
    assert _trash(home) == [kept] and _turns_in(kept) == TURNS


def test_the_sweep_keeps_a_staging_file_whose_first_page_is_the_one_create_first_wrote(lab, tmp_path):
    """The same first page on a killed heat's staging file, which the sweep deletes with nobody asked."""
    home, door = lab
    path = _heated_with_turns(home, door)
    data = bytearray(path.read_bytes())
    data[:PAGE] = _the_first_page_create_wrote(tmp_path)
    left = session_file.heating_path(session_file.path_for(home, "two"), 7)
    left.write_bytes(data)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(left, (old, old))
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 0
    (kept,) = _trash(home)
    assert not left.exists() and kept.name.endswith(".unfinished") and _turns_in(kept) == TURNS
    (entry,) = door.purge_session_files()
    assert not entry["deleted"] and _turns_in(kept) == TURNS


def test_the_sweep_keeps_a_staging_file_whose_messages_tree_went_back_to_empty(lab, tmp_path):
    """Prism 1516dd81fa7b: the file opens as a session's file (schema, session row and clock read), and no query
    finds a message because the root pages of ``messages`` went back to before the first row. The sweep unlinked
    it on that empty query alone; the 40 turns were still in its pages."""
    home, door = lab
    path = _heated_with_turns(home, door)
    left = session_file.heating_path(path, 7)
    left.write_bytes(_with_no_message_in_its_tree(path.read_bytes(), tmp_path))
    with closing(sqlite3.connect(f"{left.as_uri()}?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT 1 FROM messages LIMIT 1").fetchone() is None
        assert conn.execute("SELECT id FROM sessions").fetchall() == [("one",)]
    for side in ("-wal", "-shm"):
        Path(f"{left}{side}").unlink(missing_ok=True)
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(left, (old, old))
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 0
    (kept,) = _trash(home)
    assert not left.exists() and kept.name.endswith(".unfinished") and _turns_in(kept) == TURNS
    (entry,) = door.purge_session_files()
    assert not entry["deleted"] and entry["kept"] and _turns_in(kept) == TURNS


def test_what_a_heat_killed_before_its_first_checkpoint_left_is_still_deleted(lab):
    """A file with a WAL that holds bytes is not judged. A killed heat's WAL is its own, so the sweep brings it
    in first: the staging file of a heat killed before it copied a row does not pile up in the trash."""
    home, door = lab
    path = session_file.path_for(home, "two")
    live = session_file.heating_path(path, 7)
    left = session_file.heating_path(path, 8)
    with closing(session_file.create(live, "two", 1 << 24, 7)):  # open: its tables are in the WAL alone
        left.write_bytes(live.read_bytes())
        Path(f"{left}-wal").write_bytes(Path(f"{live}-wal").read_bytes())
    live.unlink()
    assert left.stat().st_size == PAGE and Path(f"{left}-wal").stat().st_size
    old = time.time() - 2 * session_file.TRASH_KEEP_S
    os.utime(left, (old, old))
    assert door.sweep_session_files(now=time.time() + 2 * session_file.TRASH_KEEP_S)["deleted"] == 1
    assert not left.exists() and _trash(home) == []


# ── F2: one file that cannot be read costs only itself ──


def _damages(pages: int):
    """A part of the sixth reader's matrix (``c_damage.py``, 951 cases, five minutes), every case one plain
    change of bytes: a page's cell count set to 0 (every page: two of them raised), a page zeroed, the file cut,
    and seeded random bytes anywhere (13 of 400 raised) or in a b-tree header."""
    def zeroed(data: bytearray, page: int) -> None:
        data[page * PAGE:(page + 1) * PAGE] = bytes(PAGE)

    def no_cells(data: bytearray, page: int) -> None:
        offset = page * PAGE + (100 if page == 0 else 0)
        data[offset + 3:offset + 5] = b"\0\0"

    def flipped(data: bytearray, seed: int) -> None:
        dice = random.Random(seed)
        for _ in range(dice.choice((1, 2, 8))):
            data[dice.randrange(len(data))] = dice.randrange(256)

    def header(data: bytearray, seed: int) -> None:
        dice = random.Random(1000 + seed)
        page = dice.randrange(pages)
        data[page * PAGE + (100 if page == 0 else 0) + dice.randrange(12)] = dice.randrange(256)

    for page in range(pages):
        yield f"cell count of page {page + 1} -> 0", lambda data, page=page: no_cells(data, page)
    for page in range(0, pages, 8):
        yield f"page {page + 1} zeroed", lambda data, page=page: zeroed(data, page)
    for keep in range(1, pages, 24):
        yield f"cut to {keep} page(s)", lambda data, keep=keep: data.__delitem__(slice(keep * PAGE, None))
    for seed in range(30):
        yield f"random bytes #{seed}", lambda data, seed=seed: flipped(data, seed)
    for seed in range(370, 378):
        yield f"random b-tree header byte #{seed}", lambda data, seed=seed: header(data, seed)


@pytest.mark.slow_test(300, reason="some hundred purges, each a write transaction of state.db; a loaded runner needs more than 60s")
def test_a_damaged_file_in_the_trash_costs_only_itself_and_is_never_deleted(lab):
    """The sixth reader's F2 and its matrix: 16 of 951 damages made ``purge`` raise ``TypeError`` or
    ``UnicodeDecodeError`` (a record row that is not there, text that is not text), so the files after the damaged
    one were never gone through. Here each damage is put on the only copy of 40 turns, with a plain copy sorted
    after it: the purge answers every time, keeps the damaged file with its reason, and deletes the copy."""
    home, door = lab
    _heated_with_turns(home, door)
    only_copy = _set_aside(home, door, "one")
    door.heat_session("two")
    plain_copy = _set_aside(home, door, "two")  # state.db holds every message of it
    good, plain = only_copy.read_bytes(), plain_copy.read_bytes()
    assert only_copy.name < plain_copy.name
    raised, deleted, kept_for = [], [], set()
    for label, change in _damages(len(good) // PAGE):
        data = bytearray(good)
        change(data)
        only_copy.write_bytes(data)
        plain_copy.write_bytes(plain)
        try:
            listed = {Path(entry["path"]).name: entry for entry in door.purge_session_files()}
        except Exception as exc:  # noqa: BLE001 -- the fault under test is that anything at all escapes
            raised.append(f"{label}: {type(exc).__name__}: {exc}")
            continue
        if listed[only_copy.name]["deleted"] or not only_copy.exists():
            deleted.append(label)
        elif not listed[only_copy.name]["kept"]:
            raised.append(f"{label}: kept with no reason")
        else:
            kept_for.add(listed[only_copy.name]["kept"].split("(")[0].strip())
        if not listed[plain_copy.name]["deleted"] or plain_copy.exists():
            raised.append(f"{label}: the plain copy after it was not deleted")
    assert raised == [] and deleted == []
    assert any("cannot be read through" in why or "cannot be read as a session's file" in why for why in kept_for)
