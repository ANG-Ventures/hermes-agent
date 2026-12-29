"""A backup, a quick snapshot, an import, a snapshot restore and the update's ``state.db`` guard do not handle
session files (card t_7a997dfd, round 7): each refuses, before it touches anything, on a profile whose config says
``persistence.provider: sqlite-sessions`` and names ``hermes sessions leave``; on any other profile each runs as
before and nothing of the home is looked at for the check."""
from __future__ import annotations

import os
import sqlite3
import types
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from hermes_cli import backup, update_cmd_maint
from hermes_cli.backup import create_quick_snapshot, restore_quick_snapshot
from hermes_cli.config_store import ConfigStore
from hermes_cli.session_file_gate import profile_homes, session_files_refusal
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"
WAY_OUT = "`hermes sessions fold --all`, `hermes sessions purge`, then `hermes sessions leave`"
ON, OFF = "persistence:\n  provider: sqlite-sessions\n", "persistence:\n  provider: sqlite\n"


def _provider(home, text: str) -> None:
    (home / "config.yaml").write_text(text, encoding="utf-8")
    ConfigStore.clear_all_caches()



@pytest.fixture
def home(monkeypatch):
    """A prepared profile under ``sqlite-sessions`` holding session ``one`` with one message, closed."""
    home = profile_home("snapshots")
    monkeypatch.setenv("HERMES_HOME", str(home))
    _provider(home, ON)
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


class _Taken:
    """The snapshot and the archive that were taken of a home while its profile was on the default provider."""

    def __init__(self, home: Path) -> None:
        _provider(home, OFF)
        self.snapshot = create_quick_snapshot(hermes_home=home)
        self.archive = backup._write_full_zip_backup(home.parent / "before.zip", home)
        _provider(home, ON)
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
def test_each_command_refuses_a_profile_on_sqlite_sessions_and_changes_nothing(home, command, capsys, caplog):
    """Ruling 1 (round 7): the profile's config decides. None of them handles session files, so each refuses with
    the one message before it touches anything."""
    taken = _Taken(home)
    _heated(home, "in the file")
    before = _everything(home)
    capsys.readouterr()
    COMMANDS[command](home, taken)
    said = " ".join((capsys.readouterr().out + "".join(record.getMessage() for record in caplog.records)).split())
    assert WAY_OUT in said and "`persistence.provider: sqlite-sessions`" in said
    persistence_assembly.close_all_stores()
    assert _everything(home) == before
    assert _texts(home / "state.db") == ["before the heat"]
    assert _texts(session_file.path_for(home, "one")) == ["before the heat", "in the file"]


def test_a_refused_snapshot_says_that_an_update_goes_on_without_one(home, capsys):
    assert create_quick_snapshot(hermes_home=home) is None
    assert "No snapshot or backup of this profile was made" in capsys.readouterr().out


def test_snapshot_restore_in_the_chat_shows_the_refusal(home, capsys):
    """Reader 4, F6: it said "was not fully restored; some files were refused (see logs)", with nothing touched."""
    from hermes_cli import cli_snapshot

    taken = _Taken(home)
    capsys.readouterr()
    cli_snapshot.restore_snapshot_command(types.SimpleNamespace(_session_db=None), ["/snapshot", "restore", taken.snapshot])
    said = capsys.readouterr().out
    assert WAY_OUT in said and "not fully restored" not in said


def test_no_file_decides_it_a_profile_on_sqlite_sessions_with_no_session_file_is_refused(home):
    """Ruling 1: "No scan decides it". Nothing was heated here."""
    assert WAY_OUT in session_files_refusal([home])
    _provider(home, OFF)
    assert session_files_refusal([home]) is None


def test_after_fold_and_leave_each_command_runs_again(home, capsys):
    """The message's way out is the whole way out."""
    _heated(home, "in the file")
    door = _opened(home)[1]
    assert door.fold_session("one").status == "folded"
    assert door.leave_session_files(lambda: _provider(home, OFF)) == {
        "in_the_way": [], "set_aside": [str(session_file.path_for(home, "one"))]}
    persistence_assembly.close_all_stores()
    assert not session_file.path_for(home, "one").exists() and session_files_refusal([home]) is None
    taken = _Taken(home)
    _provider(home, OFF)
    assert backup.run_backup(types.SimpleNamespace(output=str(home.parent / "full.zip"))) is True
    assert restore_quick_snapshot(taken.snapshot, hermes_home=home) is True
    assert backup.run_import(types.SimpleNamespace(zipfile=str(taken.archive), force=True, keep_host=False)) is None
    assert "Import complete" in capsys.readouterr().out
    assert _texts(home / "state.db") == ["before the heat", "in the file"]


@pytest.mark.parametrize("config", ["model: x\n", "persistence:\n  provider: no-such-provider\n", ": not yaml: [\n"])
def test_a_profile_not_on_sqlite_sessions_runs_whatever_its_home_holds_and_nothing_is_read_for_the_check(
        home, config, monkeypatch):
    """Ruling 2: main's code, no added check. A session still in its file (the provider set back by hand), a
    config that names no known provider or cannot be parsed: none refuses, and neither ``state.db`` nor
    ``sessions/`` is opened to decide it."""
    _heated(home, "in the file")
    _provider(home, config)
    for side in ("-wal", "-shm"):
        Path(f"{home / 'state.db'}{side}").unlink(missing_ok=True)
    def names() -> list[str]:
        return sorted(path.relative_to(home).as_posix() for path in home.rglob("*"))

    before = names()
    monkeypatch.setattr(persistence_assembly, "open_profile_repair", None)
    monkeypatch.setattr(persistence_assembly, "open_store_admin", None)
    assert session_files_refusal([home]) is None
    assert names() == before


@pytest.mark.platforms("posix")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads a directory of mode 000")
def test_a_profile_folder_that_cannot_be_read_is_not_taken_for_one_with_session_files(home):
    """Reader 4, F5: one profile owned by another account stopped the backup of the whole install."""
    _provider(home, OFF)
    locked = home / "profiles" / "other"
    locked.mkdir(parents=True)
    os.chmod(locked, 0)
    try:
        assert profile_homes(home) == [home, locked] and session_files_refusal(profile_homes(home)) is None
        os.chmod(home / "profiles", 0)
        assert profile_homes(home) == [home]
    finally:
        os.chmod(home / "profiles", 0o700)
        os.chmod(locked, 0o700)
