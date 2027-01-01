"""``hermes sessions restore-file`` (card t_fb791c68): a carried session file whose session ``state.db`` does not hold."""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import closing

from persistence.sqlite.admin import session_file
from tests.hermes_cli.test_sessions_cmd_files import _parsed, _run, session_files_lab  # noqa: F401 -- autouse
from tests.hermes_cli import test_sessions_cmd_files as commands

home = commands.home  # a fixture, bound here: an imported name that is also an argument reads as unused


def _rows(db, sql, *args) -> list[tuple]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(sql, args).fetchall()


MESSAGES = "SELECT id, role, content, timestamp, message_uid FROM messages WHERE session_id = ? ORDER BY id"
ATTEMPTS = "SELECT m.content, t.call_uid, t.attempt_uid FROM tool_attempts t JOIN messages m ON m.id = t.request_row"


def _carried(home, capsys, *, also=lambda conn: None):
    """``a`` heated and written to, its file kept in ``.trash`` as an import keeps it, and ``state.db`` from before ``a``."""
    _run(capsys, "prepare")
    _run(capsys, "heat", session_id="a")
    place = session_file.path_for(home, "a")
    with closing(sqlite3.connect(place)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('a', 'user', 'only in the file', 9.0, 'u1')")
        conn.execute("INSERT INTO tool_attempts SELECT max(id), 'call', 'attempt' FROM messages")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    held = _rows(place, MESSAGES, "a")
    kept = session_file.trash_name(home / "sessions" / ".trash", "a.db", ".replaced")
    shutil.move(place, kept)
    for side in ("-wal", "-shm"):
        place.with_name(place.name + side).unlink(missing_ok=True)
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("DELETE FROM session_file_positions")
        conn.execute("UPDATE sessions SET file_state = NULL")
        conn.execute("DELETE FROM messages WHERE session_id = 'a'")
        conn.execute("DELETE FROM sessions WHERE id = 'a'")
        also(conn)
        conn.commit()
    return kept, held


def test_it_lists_then_restores_the_session_and_says_what(home, capsys):
    kept, held = _carried(home, capsys)
    before = kept.read_bytes()
    code, out = _run(capsys, "restore-file", which=None)
    assert code == 0 and out[0] == f"a\t{kept}" and out[1].startswith("1 carried session file(s)")

    code, out = _run(capsys, "restore-file", which="a")
    assert code == 0 and "restored session a" in out[0] and "3 message(s)" in out[0] and "1 tool attempt(s)" in out[0]
    assert str(kept) in out[1] and "kept their ids" in out[2]
    assert _rows(home / "state.db", MESSAGES, "a") == held
    assert _rows(home / "state.db", ATTEMPTS) == [("only in the file", "call", "attempt")]
    assert _rows(home / "state.db", "SELECT content FROM messages_fts WHERE messages_fts MATCH 'only'") == [("only in the file",)]
    assert kept.read_bytes() == before

    assert _run(capsys, "restore-file", which=None)[1][0].startswith("0 carried")
    code, out = _run(capsys, "restore-file", which="a")
    assert code == 1 and "state.db holds session 'a'; nothing was changed" in out[0]
    assert _run(capsys, "purge", dry_run=False)[0] == 0 and not kept.exists()  # now shown to be a copy


def test_messages_get_new_ids_when_another_session_has_theirs(home, capsys):
    def taken(conn):
        conn.execute("INSERT INTO messages (id, session_id, role, content, timestamp, message_uid) "
                     "VALUES (1, 'b', 'user', 'b has this id', 5.0, 'other')")

    kept, held = _carried(home, capsys, also=taken)
    assert held[0][0] == 1
    code, out = _run(capsys, "restore-file", which=str(kept))
    assert code == 0 and "got new ones" in out[2]
    assert [row[1:] for row in _rows(home / "state.db", MESSAGES, "a")] == [row[1:] for row in held]
    assert _rows(home / "state.db", ATTEMPTS) == [("only in the file", "call", "attempt")]
    assert ("b has this id",) in _rows(home / "state.db", "SELECT content FROM messages WHERE session_id = 'b'")


def test_two_files_of_a_session_and_a_damaged_one_change_nothing(home, capsys):
    kept, _held = _carried(home, capsys)
    other = session_file.trash_name(kept.parent, "a.db", ".replaced")
    shutil.copyfile(kept, other)
    code, out = _run(capsys, "restore-file", which="a")
    assert code == 1 and str(kept) in out[0] and str(other) in out[0]
    with open(other, "r+b") as handle:
        handle.truncate(other.stat().st_size // 2)
    assert _run(capsys, "restore-file", which=str(other))[0] == 1
    assert _rows(home / "state.db", "SELECT 1 FROM sessions WHERE id = 'a'") == []
    assert _run(capsys, "restore-file", which="nobody")[0] == 1


def test_a_file_at_the_sessions_place_is_set_aside_after_it_was_restored(home, capsys):
    kept, held = _carried(home, capsys)
    place = session_file.path_for(home, "a")
    kept.rename(place)
    assert _run(capsys, "restore-file", which="a")[0] == 0
    assert _rows(home / "state.db", MESSAGES, "a") == held and not place.exists()
    assert [path.name.rpartition(".")[2] for path in kept.parent.glob("a.db.*")
            if not path.name.endswith(("-wal", "-shm"))] == ["restored"]


def test_the_parser_takes_a_session_a_path_or_nothing():
    assert _parsed("restore-file").which is None and _parsed("restore-file", "a").which == "a"
