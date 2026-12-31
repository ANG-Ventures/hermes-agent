"""``StoreAdmin.make_whole`` (card t_770cbb38, design step 1 of t_8dae51a1): a COPY of ``state.db`` is brought to
hold every session it says is in a file of its own, or is refused. The home is only read. Nothing calls it yet;
these are the acceptance tests of the design's section G row 1, with the operator's rulings 1 and 3."""

from __future__ import annotations

import hashlib
import shutil
import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Callable, Optional

import pytest

import persistence_assembly
from hermes_constants import get_hermes_home
from persistence.core.errors import CopyNotWhole, PermanentStoreError
from persistence.sqlite.admin import session_file, session_move
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

pytestmark = pytest.mark.platforms("posix")

REPO = Path(__file__).parents[3]
INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', ?, 9.0, ?)"
BETWEEN = "written between the two copies"
# What another PROCESS does to the home between the copy of state.db and the copy of a session's file.
OTHER = """
import sqlite3, sys
from contextlib import closing
from pathlib import Path
import persistence_assembly
from persistence.sqlite.admin import session_file
from session_retention import after_sessions_removed

home, steps, session_id = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
scope = persistence_assembly.profile_scope(home=home)
door = persistence_assembly.open_profile_repair(scope, read_only=False)
for step in steps.split("+"):
    if step == "heat":
        door.heat_session(session_id)
    elif step == "fold":
        door.fold_session(session_id)
    elif step == "write":
        with closing(sqlite3.connect(session_file.path_for(home, session_id))) as conn:
            conn.execute(sys.argv[4], (session_id, sys.argv[5], "between"))
            conn.commit()
    elif step == "delete":
        store = persistence_assembly.open_persistence(scope)
        removed = store.sessions.delete(session_id, media_root=str(home / "media"))
        after_sessions_removed(store, home, removed, reason="delete", primary=session_id, sessions_dir=home / "sessions")
persistence_assembly.close_all_stores()
"""
# ``make_whole`` killed at its Nth line: exit 0 when it finished before that line.
KILLED = """
import os, signal, sys
from pathlib import Path
import persistence_assembly

stage, home, at = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
lines = 0
def count(frame, event, arg):
    global lines
    if event == "line":
        lines += 1
        if lines == at:
            os.kill(os.getpid(), signal.SIGKILL)
    return count
def watch(frame, event, arg):
    return count if frame.f_code.co_filename.endswith("session_whole.py") else None
admin = persistence_assembly.open_store_admin(stage / "state.db", read_only=False, provider="sqlite")
sys.settrace(watch)
admin.make_whole(home)
"""


@pytest.fixture
def lab():
    """``(home, door)`` of a prepared profile holding the sessions ``one``, ``two`` and ``three``, one message each."""
    home = profile_home("whole")
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    scope = persistence_assembly.profile_scope(home=home)
    with persistence_assembly.open_persistence(scope) as store:
        for session_id in ("one", "two", "three"):
            seed_session(store, session_id, "telegram")
            seed_messages(store, session_id, {"role": "user", "content": f"{session_id} before the heat"})
    door = persistence_assembly.open_profile_repair(scope, read_only=False)
    door.prepare_session_files()
    yield home, door
    persistence_assembly.close_all_stores()


def _heated(home: Path, door, session_id: str = "one", turns: int = 3) -> None:
    """The session in its file, which alone holds ``turns`` turns."""
    door.heat_session(session_id)
    with closing(sqlite3.connect(session_file.path_for(home, session_id))) as conn:
        for index in range(turns):
            conn.execute(INSERT, (session_id, f"{session_id} only in its file {index}", f"{session_id}-{index}"))
        conn.commit()


def _read(db: Path) -> sqlite3.Connection:
    """A staging copy is read as its owner reads it. A file of the home is read without a write to it: a
    read-write connection that is the last to close brings the WAL into the file, and the home is compared by
    its bytes."""
    if not db.is_relative_to(get_hermes_home()):
        return sqlite3.connect(db)
    return sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)


def _texts(db: Path, session_id: str) -> list[str]:
    with closing(_read(db)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT content FROM messages WHERE session_id = ? ORDER BY id", (session_id,))]


def _named(db: Path) -> list[tuple[str, Optional[str]]]:
    with closing(_read(db)) as conn:
        return conn.execute("SELECT id, file_state FROM sessions WHERE file_state IS NOT NULL ORDER BY id").fetchall()


def _tree(root: Path) -> list[str]:
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*"))


def _bytes_of(home: Path) -> dict[str, str]:
    """Every file under the home by its content. A read of a SQLite file in WAL mode may leave an empty ``-wal``
    and a ``-shm`` beside it, as a backup of ``state.db`` does today: those two are not content."""
    persistence_assembly.close_all_stores()
    return {path.relative_to(home).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(home.rglob("*")) if path.is_file() and not path.name.endswith("-shm")
            and not (path.name.endswith("-wal") and not path.stat().st_size)}


def _copy_of(home: Path, stage: Path) -> Path:
    """A staging folder holding a copy of the home's ``state.db`` as the backup API gives it: one read snapshot."""
    stage.mkdir()
    with closing(_read(home / "state.db")) as source, closing(sqlite3.connect(stage / "state.db")) as target:
        source.backup(target)
    return stage


def _door(stage: Path, *, read_only: bool = False):
    return persistence_assembly.open_store_admin(stage / "state.db", read_only=read_only, provider="sqlite")


def _other_process(home: Path, steps: str, session_id: str) -> None:
    persistence_assembly.close_all_stores()
    done = subprocess.run([sys.executable, "-c", OTHER, str(home), steps, session_id, INSERT, BETWEEN], cwd=REPO,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stderr


def _captured(home: Path, tmp_path: Path, between: Callable[[], None] = lambda: None):
    """What a command that copies out does with ``make_whole``: a copy of ``state.db``, then the copy made whole,
    and on a refusal that says the home went on a fresh copy, three times at most. ``between`` runs once, after
    the first copy of ``state.db``. ``(the staging folder, what make_whole answered, how many copies it took)``."""
    for attempt in (1, 2, 3):
        stage = _copy_of(home, tmp_path / f"stage-{attempt}")
        if attempt == 1:
            between()
        try:
            return stage, _door(stage).make_whole(home), attempt
        except CopyNotWhole as exc:
            if not exc.retry or attempt == 3:
                raise
            shutil.rmtree(stage)


# ── the design's A.3: what each interleaving between the two copies gives ──


def test_a_copy_is_brought_to_hold_every_session_that_is_in_a_file_and_the_home_is_only_read(lab, tmp_path):
    home, door = lab
    _heated(home, door, "one")
    _heated(home, door, "two", turns=5)
    before = _bytes_of(home)
    stage, done, copies = _captured(home, tmp_path)
    assert done.sessions == ("one", "two") and done.rows == 8 and copies == 1
    assert _named(stage / "state.db") == [] and _tree(stage) == ["state.db"]  # one file, and nothing beside it
    for session_id in ("one", "two"):
        assert _texts(stage / "state.db", session_id) == _texts(session_file.path_for(home, session_id), session_id)
    assert _texts(stage / "state.db", "three") == ["three before the heat"]
    with closing(sqlite3.connect(stage / "state.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert _bytes_of(home) == before and _named(home / "state.db") == [("one", "file"), ("two", "file")]


def test_turns_written_to_the_file_after_the_copy_of_state_db_are_in_the_copy(lab, tmp_path):
    home, door = lab
    _heated(home, door)
    stage, done, copies = _captured(home, tmp_path, lambda: _other_process(home, "write", "one"))
    assert copies == 1 and _texts(stage / "state.db", "one")[-1] == BETWEEN
    assert _texts(stage / "state.db", "one") == _texts(session_file.path_for(home, "one"), "one")


def test_a_session_heated_after_the_copy_of_state_db_is_in_the_copy_as_state_db_held_it(lab, tmp_path):
    """The copy does not name it, so nothing is fetched: it holds the session whole as of the copy."""
    home, door = lab
    stage, done, copies = _captured(home, tmp_path, lambda: _other_process(home, "heat+write", "one"))
    assert done.sessions == () and copies == 1 and _tree(stage) == ["state.db"]
    assert _texts(stage / "state.db", "one") == ["one before the heat"]


def test_a_session_folded_after_the_copy_of_state_db_is_folded_into_the_copy_from_the_file_the_fold_left(lab, tmp_path):
    home, door = lab
    _heated(home, door)
    stage, done, copies = _captured(home, tmp_path, lambda: _other_process(home, "write+fold", "one"))
    assert done.sessions == ("one",) and copies == 1
    assert _texts(stage / "state.db", "one") == _texts(home / "state.db", "one") and BETWEEN in _texts(stage / "state.db", "one")


def test_a_session_folded_and_heated_again_is_refused_and_a_fresh_copy_is_made_whole(lab, tmp_path):
    """The file at the place is another heat's: the fold of the copy refuses it, and says a fresh copy may do."""
    home, door = lab
    _heated(home, door)
    stage, done, copies = _captured(home, tmp_path, lambda: _other_process(home, "fold+heat+write", "one"))
    assert done.sessions == ("one",) and copies == 2 and _named(stage / "state.db") == []
    assert _texts(stage / "state.db", "one") == _texts(session_file.path_for(home, "one"), "one")
    assert _texts(stage / "state.db", "one")[-1] == BETWEEN
    assert not (tmp_path / "stage-1").exists()


def test_a_session_deleted_after_the_copy_of_state_db_is_not_in_the_fresh_copy(lab, tmp_path):
    home, door = lab
    _heated(home, door)
    stage, done, copies = _captured(home, tmp_path, lambda: _other_process(home, "delete", "one"))
    assert done.sessions == () and copies == 2 and _texts(stage / "state.db", "one") == []


def test_a_file_on_a_volume_that_is_not_mounted_is_refused_each_time_and_the_session_is_named(lab, tmp_path):
    """An unmounted volume shows an empty directory at its mount point: no shard is there."""
    home, door = lab
    _heated(home, door)
    persistence_assembly.close_all_stores()
    (home / "sessions").rename(home / "sessions.elsewhere")
    (home / "sessions").mkdir()
    with pytest.raises(CopyNotWhole) as refused:
        _captured(home, tmp_path)
    assert refused.value.session_id == "one" and refused.value.retry
    assert (tmp_path / "stage-3").exists() and _tree(tmp_path / "stage-3") == ["state.db"]
    assert _named(tmp_path / "stage-3" / "state.db") == [("one", "file")]


# ── ruling 1: a registry that cannot be read never counts as "names none" ──


def test_a_copy_whose_sessions_page_is_damaged_is_refused_and_not_taken_for_one_that_names_none(lab, tmp_path):
    """The backup API copies a damaged page without an error. The copy still has the registry column, and the
    read of it fails: published as whole, it would lack every turn that is only in a file."""
    home, door = lab
    _heated(home, door)
    stage = _copy_of(home, tmp_path / "stage")
    with closing(sqlite3.connect(stage / "state.db")) as conn:
        (root,) = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = 'sessions'").fetchone()
        (size,) = conn.execute("PRAGMA page_size").fetchone()
    data = bytearray((stage / "state.db").read_bytes())
    data[(root - 1) * size:root * size] = bytes(size)
    (stage / "state.db").write_bytes(data)
    with pytest.raises(CopyNotWhole) as refused:
        _door(stage).make_whole(home)
    assert refused.value.reason == "registry" and not refused.value.retry and refused.value.session_id is None
    assert _tree(stage) == ["state.db"] and (stage / "state.db").read_bytes() == bytes(data)


def test_a_copy_that_names_a_session_and_lost_its_record_of_which_file_is_refused(lab, tmp_path):
    """Reader 2's ``new2 b1``: an archived ``state.db`` without ``session_file_positions``."""
    home, door = lab
    _heated(home, door)
    stage = _copy_of(home, tmp_path / "stage")
    with closing(sqlite3.connect(stage / "state.db")) as conn:
        conn.execute("DROP TABLE session_file_positions")
        conn.commit()
    with pytest.raises(CopyNotWhole) as refused:
        _door(stage).make_whole(home)
    assert (refused.value.reason, refused.value.session_id, refused.value.retry) == ("registry", "one", False)
    assert _named(stage / "state.db") == [("one", "file")]


@pytest.mark.parametrize("shape", ["no file_state column", "no sessions table", "not a database", "damaged schema"])
def test_a_copy_that_names_none_is_only_read(lab, tmp_path, shape):
    """Every home on the default provider: one statement on the copy, nothing written, nothing left beside it,
    and the caller goes on as it did before. No file is fetched."""
    home, door = lab
    _heated(home, door)
    stage = tmp_path / "stage"
    stage.mkdir()
    with closing(sqlite3.connect(stage / "state.db")) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        if shape != "no sessions table":
            conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO sessions VALUES ('plain')")
        conn.commit()
    if shape == "not a database":
        (stage / "state.db").write_bytes(b"not a database " * 500)
    elif shape == "damaged schema":
        data = bytearray((stage / "state.db").read_bytes())
        data[100:4096] = bytes(3996)
        (stage / "state.db").write_bytes(data)
    before = (stage / "state.db").read_bytes()
    fetched = []
    done = _door(stage).make_whole(lambda session_id, dest: fetched.append(session_id) or False)
    assert done.sessions == () and done.rows == 0 and fetched == []
    assert _tree(stage) == ["state.db"] and (stage / "state.db").read_bytes() == before


# ── ruling 3: every named file is fetched before the first is folded ──


def test_every_named_file_is_fetched_before_the_first_is_folded(lab, tmp_path):
    home, door = lab
    for session_id in ("one", "two", "three"):
        _heated(home, door, session_id)
    stage = _copy_of(home, tmp_path / "stage")
    still_named = []

    def fetch(session_id: str, dest: Path) -> bool:
        still_named.append(len(_named(stage / "state.db")))
        with closing(_read(session_file.path_for(home, session_id))) as source, closing(sqlite3.connect(dest)) as target:
            source.backup(target)
        return True

    assert _door(stage).make_whole(fetch).sessions == ("one", "three", "two")
    assert still_named == [3, 3, 3] and _named(stage / "state.db") == [] and _tree(stage) == ["state.db"]


# ── a copy that cannot be made whole stays as it was: the session is never given up on a copy ──


def test_a_fetched_file_that_is_damaged_refuses_the_copy_and_does_not_give_the_session_back(lab, tmp_path):
    """In a home a fold gives a session whose file is damaged back to ``state.db`` with what ``state.db`` holds.
    On a copy that would be a "whole" copy without the turns that are only in the file."""
    home, door = lab
    _heated(home, door)
    stage = _copy_of(home, tmp_path / "stage")

    def fetch(session_id: str, dest: Path) -> bool:
        data = bytearray(session_file.path_for(home, session_id).read_bytes())
        data[4096:8192] = bytes(4096)
        dest.write_bytes(data)
        return True

    with pytest.raises(CopyNotWhole) as refused:
        _door(stage).make_whole(fetch)
    assert (refused.value.reason, refused.value.session_id, refused.value.retry) == ("damaged", "one", False)
    assert _named(stage / "state.db") == [("one", "file")] and _texts(stage / "state.db", "one") == ["one before the heat"]
    assert not (stage / "sessions").exists()


def test_a_file_that_is_not_at_its_place_refuses_the_copy_and_says_a_fresh_copy_may_do(lab, tmp_path):
    home, door = lab
    _heated(home, door)
    stage = _copy_of(home, tmp_path / "stage")
    with pytest.raises(CopyNotWhole) as refused:
        _door(stage).make_whole(lambda session_id, dest: False)
    assert (refused.value.reason, refused.value.session_id, refused.value.retry) == ("missing", "one", True)
    assert _named(stage / "state.db") == [("one", "file")] and not (stage / "sessions").exists()


def test_a_home_itself_is_never_made_whole(lab):
    """The handle is for a copy in a folder of its own. On a home the named files are at their places, and none
    is folded from there: a home is folded by ``fold``, under its locks."""
    home, door = lab
    _heated(home, door)
    before = _bytes_of(home)
    with pytest.raises(CopyNotWhole) as refused:
        _door(home).make_whole(home)
    assert refused.value.reason == "staging" and _bytes_of(home) == before


def test_a_read_only_handle_does_not_make_a_copy_whole(lab, tmp_path):
    home, door = lab
    stage = _copy_of(home, tmp_path / "stage")
    with pytest.raises(PermanentStoreError):
        _door(stage, read_only=True).make_whole(home)


# ── requirement R1: a copy made by another release ──


def test_a_copy_of_an_earlier_shape_is_brought_to_this_shape_and_made_whole(lab, tmp_path):
    """Requirement R1 of the design (from reader 5 F8). The copy is put back to an earlier shape here:
    ``session_id_blocks`` without the two columns a fold writes when it finishes, and a fetched file of version 3
    with no trigger on ``tool_attempts``. This is built by hand; reader 5's own home (``c7_more.py``) was not run."""
    home, door = lab
    _heated(home, door)
    stage = _copy_of(home, tmp_path / "stage")
    with closing(sqlite3.connect(stage / "state.db")) as conn:
        for column in ("settled_version", "settled_mark"):
            conn.execute(f"ALTER TABLE session_id_blocks DROP COLUMN {column}")
        conn.commit()

    def fetch(session_id: str, dest: Path) -> bool:
        with closing(_read(session_file.path_for(home, session_id))) as source, closing(sqlite3.connect(dest)) as target:
            source.backup(target)
            for verb in ("insert", "update", "delete"):
                target.execute(f"DROP TRIGGER session_file_attempt_{verb}")
            target.execute("UPDATE schema_version SET version = 3")
            target.commit()
        return True

    assert _door(stage).make_whole(fetch).sessions == ("one",)
    assert _named(stage / "state.db") == []
    assert _texts(stage / "state.db", "one") == _texts(session_file.path_for(home, "one"), "one")


# ── cost: one writer, no pacing; and size ──


def test_a_fold_of_a_copy_does_not_stay_off_the_lock_between_its_transactions(lab, tmp_path, monkeypatch):
    """Nobody waits for a copy's write lock. A fold of the home still stays off it for as long as it held it."""
    home, door = lab
    _heated(home, door, turns=1200)
    stage = _copy_of(home, tmp_path / "stage")
    slept = []

    def sleep(seconds: float) -> None:
        if sys._getframe(1).f_code.co_filename == session_move.__file__:
            slept.append(seconds)

    monkeypatch.setattr(session_move.time, "sleep", sleep)
    assert _door(stage).make_whole(home).rows == 1200
    assert slept == []
    assert door.fold_session("one").status == "folded" and len(slept) > 1


@pytest.mark.slow_test(240, reason="6,000 rows written to a file and folded into a copy; a loaded runner needs more than 60s")
def test_a_session_of_many_messages_that_are_only_in_its_file_is_whole_in_the_copy(lab, tmp_path):
    """The design's 150,000-message case at a size a test can afford; the rig runs it at 150,000."""
    home, door = lab
    door.heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        conn.executemany(INSERT, (("one", f"message {index} " + "lorem ipsum " * 40, f"u{index}") for index in range(6000)))
        conn.commit()
    stage, done, copies = _captured(home, tmp_path)
    assert done.rows == 6000 and copies == 1
    assert _texts(stage / "state.db", "one") == _texts(session_file.path_for(home, "one"), "one")


# ── a kill ──


@pytest.mark.slow_test(900, reason="one fresh interpreter for each kill point, some dozens of them")
def test_make_whole_killed_at_every_third_line_leaves_the_home_as_it_was_and_only_the_staging_folder(lab, tmp_path):
    """SIGKILL proves the order of the steps, not what a power cut leaves. After each kill the home is byte for
    byte what it was, the staging folder is the only thing left, and a new copy is made whole."""
    home, door = lab
    _heated(home, door)
    _heated(home, door, "two")
    before, kills, at = _bytes_of(home), 0, 3
    work = tmp_path / "work"
    work.mkdir()
    while True:
        stage = _copy_of(home, work / "stage")
        done = subprocess.run([sys.executable, "-c", KILLED, str(stage), str(home), str(at)], cwd=REPO,
                              capture_output=True, text=True, timeout=300)
        assert _bytes_of(home) == before and _named(home / "state.db") == [("one", "file"), ("two", "file")]
        assert [entry.name for entry in work.iterdir()] == ["stage"]
        if done.returncode == 0:
            break
        assert done.returncode == -signal.SIGKILL, done.stderr
        kills, at = kills + 1, at + 3
        shutil.rmtree(stage)
    assert kills >= 10 and _named(stage / "state.db") == [] and _tree(stage) == ["state.db"]
    for session_id in ("one", "two"):
        assert _texts(stage / "state.db", session_id) == _texts(session_file.path_for(home, session_id), session_id)


# ── which file a copy holds (card t_c5b50d03): the very file that was folded, or an earlier version of it ──


def _file_door(path: Path):
    return persistence_assembly.open_store_admin(path, read_only=True, provider="sqlite")


def _write(path: Path, text: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(INSERT, ("one", text, text))
        conn.commit()


def test_a_copy_holds_the_file_that_was_folded_and_an_earlier_version_of_it_and_no_other(lab, tmp_path):
    home, door = lab
    _heated(home, door)
    place = session_file.path_for(home, "one")
    earlier = tmp_path / "earlier" / place.name
    earlier.parent.mkdir()
    shutil.copyfile(place, earlier)
    _write(place, "after the earlier copy")
    _stage, done, _copies = _captured(home, tmp_path)
    (folded,) = done.files
    assert folded.record.session_id == "one" and folded.record.generation is not None

    assert _file_door(place).session_file_held_in(folded, live=True)  # as it was folded
    assert _file_door(earlier).session_file_held_in(folded)  # the copy holds what an earlier version held
    assert sorted(path.name for path in earlier.parent.iterdir()) == [place.name]  # the read left nothing beside it

    written_again = tmp_path / "again" / place.name
    written_again.parent.mkdir()
    shutil.copyfile(earlier, written_again)
    _write(written_again, "a turn the folded file never had")
    assert not _file_door(written_again).session_file_held_in(folded)  # the same version number, another mark

    _write(place, "after the fold")
    assert not _file_door(place).session_file_held_in(folded, live=True)  # a later version: a turn the copy lacks

    _other_process(home, "fold+heat", "one")
    assert not _file_door(place).session_file_held_in(folded, live=True)  # another heat's file at the same place

    assert not _file_door(home / "state.db").session_file_held_in(folded)  # not a session's file
    assert not _file_door(tmp_path / "nothing.db").session_file_held_in(folded)  # not there
