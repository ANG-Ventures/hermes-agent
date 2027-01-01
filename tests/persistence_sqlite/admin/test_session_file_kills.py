"""``heat`` and ``fold`` killed between two steps: a child process is sent SIGKILL at each numbered point, and what it
left is whole in the one place the registry names, and the verb then runs again. SIGKILL proves the ORDER of the steps
and that each can be replayed; it does not prove what a power cut leaves (that is the drive's flush, not tested here)."""

from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session, seed_usage
from tests.persistence_sqlite.conftest import profile_home

# Ten sessions a test, each with an interpreter of its own to kill: over a minute on a loaded host.
pytestmark = [pytest.mark.platforms("posix"), pytest.mark.timeout(300)]

RUNS = 10
HOME_ROWS = ["hello", "hi", "more"]
FILE_ROWS = [*HOME_ROWS, "given to the file"]
# point -> where the registry says the session is after a kill there
HEAT_POINTS = {"heat:1": None, "heat:2": None, "heat:3": "file"}
FOLD_POINTS = {"fold:1": "file", "fold:2": "file", "fold:3": None, "fold:4": None}
CHILD = """
import os, signal, sys
from pathlib import Path
import persistence_assembly

home, verb, session_id, point = sys.argv[1:5]
admin = persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=Path(home)), read_only=False)
def step(name):
    if name == point:
        os.kill(os.getpid(), signal.SIGKILL)
getattr(admin, verb + "_session")(session_id, on_step=step)
"""


def _store(name: str, session_ids: list[str]):
    home = profile_home(name)
    scope = persistence_assembly.profile_scope(home=home)
    with persistence_assembly.open_persistence(scope) as store:
        for session_id in session_ids:
            seed_session(store, session_id, "telegram", system_prompt=f"prompt of {session_id}")
            seed_messages(store, session_id, *({"role": "user", "content": content} for content in HOME_ROWS))
            seed_usage(store, session_id, model="m1", input_tokens=7, output_tokens=3)
    admin = persistence_assembly.open_profile_repair(scope, read_only=False)
    admin.prepare_session_files()
    return home, admin


def _killed(home: Path, verb: str, session_id: str, point: str) -> None:
    persistence_assembly.close_all_stores()  # the child is the only process on the store, as a killed owner was
    done = subprocess.run([sys.executable, "-c", CHILD, str(home), verb, session_id, point],
                          cwd=Path(__file__).parents[3], capture_output=True, text=True, timeout=120)
    assert done.returncode == -signal.SIGKILL, done.stderr


def _rows(path: Path, session_id: str) -> list[tuple[int, str]]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT id, content FROM messages WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()


def _state(home: Path, session_id: str):
    with closing(sqlite3.connect(home / "state.db")) as conn:
        return conn.execute("SELECT file_state FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]


def _whole(home: Path, session_id: str, expected_state, contents: list[str]) -> None:
    """The session is where the registry says, there it has each row once, and no row of it is anywhere but there or
    in the copy the verb was making."""
    assert _state(home, session_id) == expected_state
    place = home / "state.db" if expected_state is None else session_file.path_for(home, session_id)
    rows = _rows(place, session_id)
    assert [content for _, content in rows] == contents and len({row_id for row_id, _ in rows}) == len(contents)


@pytest.mark.parametrize("point", sorted(HEAT_POINTS))
def test_heat_killed_at_each_point_leaves_the_session_whole_and_runs_again(point):
    sessions = [f"s{run}" for run in range(RUNS)]
    home, admin = _store(f"kill-{point.replace(':', '-')}", sessions)
    with closing(sqlite3.connect(home / "state.db")) as conn:
        before = conn.execute("SELECT * FROM messages ORDER BY id").fetchall()
    for session_id in sessions:
        _killed(home, "heat", session_id, point)
        _whole(home, session_id, HEAT_POINTS[point], HOME_ROWS)
        admin = persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False)
        if HEAT_POINTS[point] is None:
            assert admin.heat_session(session_id).status == "heated"  # the file the dead heat left is put aside
            _whole(home, session_id, "file", HOME_ROWS)
        assert admin.fold_session(session_id).status == "folded"
        _whole(home, session_id, None, HOME_ROWS)
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT * FROM messages ORDER BY id").fetchall() == before  # none lost, none doubled
        assert conn.execute("SELECT COUNT(*) FROM session_file_positions").fetchone()[0] == 0


@pytest.mark.parametrize("point", sorted(FOLD_POINTS))
def test_fold_killed_at_each_point_leaves_the_session_whole_and_runs_again(point):
    sessions = [f"s{run}" for run in range(RUNS)]
    home, admin = _store(f"kill-{point.replace(':', '-')}", sessions)
    for session_id in sessions:
        admin.heat_session(session_id)
        with closing(sqlite3.connect(session_file.path_for(home, session_id))) as conn:
            conn.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?, 'assistant', ?, 9.0)",
                         (session_id, FILE_ROWS[-1]))
            conn.commit()
    for session_id in sessions:
        _killed(home, "fold", session_id, point)
        _whole(home, session_id, FOLD_POINTS[point], FILE_ROWS)
        admin = persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False)
        if FOLD_POINTS[point] is None:
            assert admin.heat_session(session_id).status == "heated"  # the file the fold left is put aside
            _whole(home, session_id, "file", FILE_ROWS)
        assert admin.fold_session(session_id).status == "folded"
        _whole(home, session_id, None, FILE_ROWS)
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*), COUNT(DISTINCT id) FROM messages").fetchone() == (RUNS * 4, RUNS * 4)
        assert conn.execute("SELECT COUNT(*) FROM sessions WHERE file_state IS NOT NULL").fetchone()[0] == 0
