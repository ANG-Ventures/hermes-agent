"""A backup, a quick snapshot, an import, a snapshot restore and the update's ``state.db`` guard do not handle
session files (card t_7a997dfd, round 6): on a home where ``state.db`` is not the whole home each refuses before
it touches anything and names ``hermes sessions fold --all``; on a home that never had a session file each runs
as before, and ``state.db`` is not opened for the check."""
from __future__ import annotations

import os
import shutil
import sqlite3
import types
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from hermes_cli import backup, update_cmd_maint
from hermes_cli.backup import create_quick_snapshot, restore_quick_snapshot
from hermes_cli.session_file_gate import session_files_refusal
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"
WAY_OUT = "Run `hermes sessions fold --all` for that home, then try again."


@pytest.fixture
def home(monkeypatch):
    """A prepared profile under ``sqlite-sessions`` holding session ``one`` with one message, closed."""
    home = profile_home("snapshots")
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(backup, "_revive_gateway_after_import", lambda root: None)
    store, door = _opened(home)
    seed_session(store, "one", "telegram")
    seed_messages(store, "one", {"role": "user", "content": "before the heat"})
    door.prepare_session_files()
    persistence_assembly.close_all_stores()
    yield home
    persistence_assembly.close_all_stores()


def _opened(home):
    scope = persistence_assembly.profile_scope(home=home)
    return persistence_assembly.open_persistence(scope), persistence_assembly.open_profile_repair(scope, read_only=False)


def _heated(home, *texts) -> None:
    _opened(home)[1].heat_session("one")
    with closing(sqlite3.connect(session_file.path_for(home, "one"))) as conn:
        for text in texts:
            conn.execute(INSERT, (text, text))
        conn.commit()
    persistence_assembly.close_all_stores()


def _texts(path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id")]


def _copy_of_state(home, name: str) -> Path:
    copy = home.parent / name
    with closing(sqlite3.connect(home / "state.db")) as source, closing(sqlite3.connect(copy)) as target:
        source.backup(target)
    return copy


def _put_back(home, copy: Path) -> None:
    persistence_assembly.close_all_stores()
    for side in ("-wal", "-shm"):
        Path(f"{home / 'state.db'}{side}").unlink(missing_ok=True)
    shutil.copy(copy, home / "state.db")


class _Taken:
    """The snapshot and the archive that were taken of a home while it had no session file."""

    def __init__(self, home: Path) -> None:
        self.snapshot = create_quick_snapshot(hermes_home=home)
        self.archive = backup._write_full_zip_backup(home.parent / "before.zip", home)
        assert self.snapshot and self.archive and self.archive.is_file()


def _snapshot(home, taken) -> None:
    assert create_quick_snapshot(hermes_home=home) is None


def _restore(home, taken) -> None:
    assert restore_quick_snapshot(taken.snapshot, hermes_home=home) is False


def _full_backup(home, taken) -> None:
    out = home.parent / "refused.zip"
    with pytest.raises(SystemExit) as stopped:
        backup.run_backup(types.SimpleNamespace(output=str(out)))
    assert stopped.value.code == 1 and not out.exists()


def _quick_backup_command(home, taken) -> None:
    """`hermes backup --quick`: a refusal is exit 1, not "No state files found to snapshot." and 0."""
    with pytest.raises(SystemExit) as stopped:
        backup.run_quick_backup(types.SimpleNamespace(label=None))
    assert stopped.value.code == 1


def _automatic_backup(home, taken) -> None:
    out = home.parent / "refused-auto.zip"
    assert backup._write_full_zip_backup(out, home) is None and not out.exists()


def _import(home, taken) -> None:
    with pytest.raises(SystemExit) as stopped:
        backup.run_import(types.SimpleNamespace(zipfile=str(taken.archive), force=True, keep_host=False))
    assert stopped.value.code == 1


def _guard(home, taken) -> None:
    snap = home / "state-snapshots" / taken.snapshot / "state.db"
    assert update_cmd_maint._restore_state_db_from_snapshot(home / "state.db", snap) is False


COMMANDS = {"quick snapshot": _snapshot, "quick backup command": _quick_backup_command, "snapshot restore": _restore,
            "hermes backup": _full_backup,
            "automatic backup": _automatic_backup, "hermes import": _import, "update guard": _guard}


def _everything(home) -> dict[str, bytes]:
    """Every file under the home but SQLite's side files and lock files, by content."""
    return {path.relative_to(home).as_posix(): path.read_bytes() for path in sorted(home.rglob("*"))
            if path.is_file() and not path.name.endswith(("-wal", "-shm", ".lock"))}


@pytest.mark.parametrize("command", sorted(COMMANDS))
def test_each_command_refuses_a_home_with_a_session_in_its_file_and_changes_nothing(home, command, capsys, caplog):
    """Ruling 1: none of them handles session files, so each refuses with the one message before it touches
    anything."""
    taken = _Taken(home)
    _heated(home, "in the file")
    before = _everything(home)
    capsys.readouterr()
    COMMANDS[command](home, taken)
    said = capsys.readouterr().out + "".join(record.getMessage() for record in caplog.records)
    assert WAY_OUT in said and "1 session(s) are in a file of their own: one" in said
    persistence_assembly.close_all_stores()
    assert _everything(home) == before
    assert _texts(home / "state.db") == ["before the heat"]
    assert _texts(session_file.path_for(home, "one")) == ["before the heat", "in the file"]


def test_after_the_fold_each_command_runs_again(home, capsys):
    """The message's way out is the whole way out: the file a fold leaves in its shard is not in the way."""
    _heated(home, "in the file")
    assert _opened(home)[1].fold_session("one").status == "folded"
    persistence_assembly.close_all_stores()
    assert session_file.path_for(home, "one").is_file() and session_files_refusal([home]) is None
    taken = _Taken(home)
    assert backup.run_backup(types.SimpleNamespace(output=str(home.parent / "full.zip"))) is True
    assert restore_quick_snapshot(taken.snapshot, hermes_home=home) is True
    assert backup.run_import(types.SimpleNamespace(zipfile=str(taken.archive), force=True, keep_host=False)) is None
    assert "Import complete" in capsys.readouterr().out
    assert _texts(home / "state.db") == ["before the heat", "in the file"]


def test_a_file_that_holds_a_turn_state_db_lacks_is_in_the_way_in_its_shard_and_set_aside(home):
    """Ruling 1, "set aside": not only a session the registry names. A ``state.db`` put back from before the heat
    names no file, and the file holds every turn since; the same file moved to the trash holds them still."""
    before = _copy_of_state(home, "state.before")
    _heated(home, "since the heat")
    _put_back(home, before)
    path = session_file.path_for(home, "one")
    refusal = session_files_refusal([home])
    assert refusal and str(path) in refusal and "1 message(s) of session one" in refusal and WAY_OUT in refusal
    aside = _opened(home)[1].set_session_file_aside("one")
    persistence_assembly.close_all_stores()
    refusal = session_files_refusal([home])
    assert refusal and str(aside) in refusal and "1 message(s) of session one" in refusal
    assert create_quick_snapshot(hermes_home=home) is None
    aside.unlink()  # by hand: the one way such a file goes
    assert session_files_refusal([home]) is None


def test_a_home_whose_provider_was_set_back_with_a_session_still_in_its_file_is_refused_too(home):
    _heated(home, "in the file")
    (home / "config.yaml").write_text("model: x\n", encoding="utf-8")
    assert create_quick_snapshot(hermes_home=home) is None
    (home / "config.yaml").write_text("persistence:\n  provider: no-such-provider\n", encoding="utf-8")
    assert WAY_OUT in session_files_refusal([home])


def test_a_state_db_that_cannot_be_read_shows_no_session_file_to_be_a_copy(home):
    """The update guard runs on a damaged ``state.db``: it does not put an older one in its place while a session
    file is there, whatever that ``state.db`` would have said of it."""
    taken = _Taken(home)
    _heated(home, "in the file")
    with open(home / "state.db", "r+b") as raw:
        raw.write(b"\0" * 100)
    damaged = (home / "state.db").read_bytes()
    _guard(home, taken)
    assert (home / "state.db").read_bytes() == damaged
    assert "state.db cannot be read" in session_files_refusal([home])


def test_a_home_that_never_had_a_session_file_is_not_opened_for_the_check(monkeypatch):
    """Ruling 2: on such a home the check looks at the names under ``sessions/`` and nothing else. A read of
    ``state.db`` would leave a ``-wal`` and a ``-shm`` beside it. Another program's database at a session's place
    there is not a session file, and a snapshot takes it as before."""
    home = profile_home("plain")
    (home / "config.yaml").write_text("model: x\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        seed_session(store, "one", "telegram")
    persistence_assembly.close_all_stores()
    other = home / "sessions" / "ab" / "x.db"
    other.parent.mkdir(parents=True)
    with closing(sqlite3.connect(other)) as conn:
        conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, content TEXT)")
        conn.execute("INSERT INTO messages (content) VALUES ('not ours')")
        conn.commit()
    for side in ("-wal", "-shm"):
        Path(f"{home / 'state.db'}{side}").unlink(missing_ok=True)
    names = sorted(os.listdir(home))
    assert session_files_refusal([home]) is None and sorted(os.listdir(home)) == names
    snapshot = create_quick_snapshot(hermes_home=home)
    assert snapshot and (home / "state-snapshots" / snapshot / "sessions" / "ab" / "x.db").is_file()
