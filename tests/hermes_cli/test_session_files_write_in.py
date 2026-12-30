"""Import, snapshot restore and the update guard on a home with session files (card t_e0bc2d9b, design step 3).

Each puts only a WHOLE ``state.db`` into a home: the session files the copy names are folded into it first, from the
archive or the snapshot. No session file is written into a home. After ``state.db`` was replaced, the files the OLD
registry named are set aside in ``sessions/.trash`` as ``*.replaced``; nothing is deleted."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import zipfile
from argparse import Namespace
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
import hermes_cli.gateway_setup_service as service_setup
from hermes_cli import backup_restore, update_cmd_maint
from hermes_cli.backup import _write_full_zip_backup, create_quick_snapshot, restore_quick_snapshot, run_import
from persistence.sqlite.admin import session_file
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import session_files_lab  # noqa: F401 -- autouse here too

INSERT = "INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES ('one', 'user', ?, 9.0, ?)"


@pytest.fixture(autouse=True)
def _no_real_gateway_service(monkeypatch):
    import hermes_cli.gateway as gateway_mod

    monkeypatch.setattr(service_setup, "ensure_gateway_service", lambda **kw: False)
    monkeypatch.setattr(gateway_mod, "_is_service_running", lambda: False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A prepared root home holding session ``one`` with one message, closed."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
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


def _place(home) -> Path:
    return session_file.path_for(home, "one")


def _heated(home, *texts) -> None:
    _opened(home)[1].heat_session("one")
    _written(home, *texts)


def _written(home, *texts) -> None:
    with closing(sqlite3.connect(_place(home))) as conn:
        for text in texts:
            conn.execute(INSERT, (text, text))
        conn.commit()
    persistence_assembly.close_all_stores()


def _texts(path) -> list[str]:
    with closing(sqlite3.connect(path)) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id")]


def _named(home) -> list[str]:
    return backup_restore.sessions_named_by(home / "state.db")


def _replaced(home) -> list[Path]:
    return sorted((home / "sessions" / ".trash").glob("*.replaced"))


def _copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(src)) as source, closing(sqlite3.connect(dst)) as target:
        source.backup(target)


def _archive(home, tmp_path, *, state: bool = True, file: bool = True, extra: dict | None = None) -> Path:
    """What a full backup by a release before this design holds of ``home``: ``state.db`` and the session file."""
    staged, rel = tmp_path / "staged", _place(home).relative_to(home).as_posix()
    zip_path = tmp_path / f"backup-{len(list(tmp_path.glob('backup-*')))}.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("config.yaml", "model: test\n")
        if state:
            _copy(home / "state.db", staged / "state.db")
            zf.write(staged / "state.db", "state.db")
        if file:
            _copy(_place(home), staged / rel)
            zf.write(staged / rel, rel)
        for name, data in (extra or {}).items():
            zf.writestr(name, data)
    return zip_path


def _import(zip_path):
    result = run_import(Namespace(zipfile=str(zip_path), force=True))
    persistence_assembly.close_all_stores()
    return result


# import


def test_an_import_folds_the_archives_session_file_into_state_db_and_writes_no_session_file(home, tmp_path):
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path)
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    _place(home).unlink()

    assert _import(archive) is None
    assert _texts(home / "state.db") == ["before the heat", "in the archive's file"] and _named(home) == []
    assert not _place(home).exists() and not list(home.glob(".state*")) and not list(home.glob(".import-session-*"))
    assert not list((home / "sessions").glob("??/gateway.lock"))


def test_an_import_sets_the_file_the_replaced_state_db_named_aside_with_its_turns(home, tmp_path, capsys):
    """Reader 4 F1: the turn written after the archive was taken is in a ``*.replaced`` file, never nowhere."""
    archive = _archive(home, tmp_path, file=False)
    _heated(home, "only in the live file")

    assert _import(archive) is None
    assert _texts(home / "state.db") == ["before the heat"] and _named(home) == []
    assert not _place(home).exists()
    (kept,) = _replaced(home)
    assert _texts(kept) == ["before the heat", "only in the live file"]
    assert "1 session file(s) the replaced state.db had named are kept in" in capsys.readouterr().out


def test_an_import_whose_state_db_names_a_file_the_archive_lacks_leaves_the_home_as_it_was(home, tmp_path, capsys):
    """Reader 4 F2, reader 5 F3: such a ``state.db`` is not put into a home."""
    _heated(home, "in a file the archive lacks")
    archive = _archive(home, tmp_path, file=False)
    _written(home, "later")
    before = (home / "state.db").read_bytes(), _place(home).read_bytes()

    assert _import(archive) == 1
    assert ((home / "state.db").read_bytes(), _place(home).read_bytes()) == before and _named(home) == ["one"]
    assert "names a session in a file of its own and cannot be brought to hold it" in capsys.readouterr().out
    assert (home / "config.yaml").read_text(encoding="utf-8") == "model: test\n"  # the other members, as before


def test_an_import_of_session_files_without_a_state_db_writes_none_and_says_incomplete(home, tmp_path, capsys):
    """Reader 1 faults 1, 2 and 8: an archived session file is never written over the live one."""
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path, state=False)
    _written(home, "newer than the archive")
    before = _place(home).read_bytes()

    assert _import(archive) == 1
    assert _place(home).read_bytes() == before and _named(home) == ["one"]
    assert "the archive holds no state.db of its home" in capsys.readouterr().out
    (kept,) = _replaced(home)  # carried, never dropped: no registry names it
    assert _texts(kept) == ["before the heat", "in the archive's file"]


def test_an_import_leaves_out_the_file_a_fold_left_behind_and_says_so(home, tmp_path, capsys):
    """Reader 1 fault 2: a file the archive's ``state.db`` does not name is not written over a later heat's file."""
    _heated(home, "first heat")
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    archive = _archive(home, tmp_path)
    _heated(home, "only in the file of the second heat")

    assert _import(archive) is None
    assert "a session's own file that the archive's state.db does not name" in capsys.readouterr().out
    assert _texts(home / "state.db") == ["before the heat", "first heat"] and not _place(home).exists()
    assert sorted(map(_texts, _replaced(home))) == [  # the archive's file, carried, and the live one, set aside
        ["before the heat", "first heat"], ["before the heat", "first heat", "only in the file of the second heat"]]


def test_a_keep_host_import_keeps_the_files_it_set_aside(home, tmp_path):
    """Prism acc1f82d1b06: what the archive lacks is pruned from the home, but never what is in ``sessions/.trash``."""
    archive = _archive(home, tmp_path, file=False)
    _heated(home, "only in the live file")

    assert run_import(Namespace(zipfile=str(archive), force=True, keep_host=True)) is None
    persistence_assembly.close_all_stores()
    (kept,) = _replaced(home)
    assert _texts(kept) == ["before the heat", "only in the live file"]


def test_an_import_does_not_write_a_file_its_state_db_names_over_the_live_one_when_it_cannot_be_folded(home, tmp_path):
    """Prism ea1320a6a1bf: a file the archive's ``state.db`` names is that ``state.db``'s to fold, whatever it holds."""
    _heated(home, "in the file")
    theirs = tmp_path / "theirs.db"
    with closing(sqlite3.connect(theirs)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.commit()
    rel = _place(home).relative_to(home).as_posix()
    archive = _archive(home, tmp_path, file=False, extra={rel: theirs.read_bytes()})
    _written(home, "only in the live file")
    before = (home / "state.db").read_bytes(), _place(home).read_bytes()

    assert _import(archive) == 1
    assert ((home / "state.db").read_bytes(), _place(home).read_bytes()) == before


def test_an_import_does_not_write_another_programs_database_over_a_file_the_live_state_db_names(home, tmp_path):
    """Prism 4465f82ae06e: the member comes before the archive's ``state.db``, which is from before the heat, so
    nothing was set aside yet when it is written."""
    old = _archive(home, tmp_path, file=False)
    _heated(home, "only in the live file")
    theirs = tmp_path / "theirs.db"
    with closing(sqlite3.connect(theirs)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.commit()
    archive = tmp_path / "member-first.zip"
    with zipfile.ZipFile(old) as src, zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(_place(home).relative_to(home).as_posix(), theirs.read_bytes())
        for name in src.namelist():
            zf.writestr(name, src.read(name))

    result = _import(archive)
    kept = [path for path in (_place(home), *_replaced(home)) if path.exists() and "only in the live file" in _texts(path)]
    assert kept and result == 1 and _texts(home / "state.db") == ["before the heat"]


def test_an_import_does_not_write_another_programs_database_over_a_file_that_could_not_be_set_aside(home, tmp_path):
    """Prism 7bf0c02a5fa7: the archive's ``state.db`` comes first and replaces the registry, the file it had named
    cannot be set aside (no ``.trash``), and a later member lies at the file's place. No registry names the file
    any more; it is a session's file by its own word and keeps its turns."""
    old = _archive(home, tmp_path, file=False)
    _heated(home, "only in the live file")
    (home / "sessions" / ".trash").rename(home / "sessions" / ".trash-gone")
    theirs = tmp_path / "theirs.db"
    with closing(sqlite3.connect(theirs)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.commit()
    archive = tmp_path / "state-first.zip"
    with zipfile.ZipFile(old) as src, zipfile.ZipFile(archive, "w") as zf:
        for name in src.namelist():
            zf.writestr(name, src.read(name))
        zf.writestr(_place(home).relative_to(home).as_posix(), theirs.read_bytes())

    assert _import(archive) == 1
    assert _named(home) == [] and _texts(_place(home)) == ["before the heat", "only in the live file"]


def test_a_keep_host_import_keeps_what_an_earlier_one_set_aside_in_a_named_profile(home, tmp_path):
    """Prism 4c08ef6487da: nothing under any home's ``sessions/.trash`` is pruned, whatever its name; only
    ``hermes sessions purge`` deletes there."""
    kept = [home / "sessions" / ".trash" / "one.db.1.replaced", home / "sessions" / ".trash" / "one.db.1.replaced-wal",
            home / "profiles" / "work" / "sessions" / ".trash" / "two.db.2.replaced"]
    (home / "profiles" / "work").mkdir(parents=True)
    (home / "profiles" / "work" / "config.yaml").write_text("model: test\n", encoding="utf-8")
    for path in kept:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"the only copy")
    archive = tmp_path / "with-profile.zip"
    with zipfile.ZipFile(_archive(home, tmp_path, file=False)) as src, zipfile.ZipFile(archive, "w") as zf:
        for name in src.namelist():
            zf.writestr(name, src.read(name))
        zf.writestr("profiles/work/config.yaml", "model: test\n")

    assert run_import(Namespace(zipfile=str(archive), force=True, keep_host=True)) is None
    persistence_assembly.close_all_stores()
    assert [path.read_bytes() for path in kept] == [b"the only copy"] * 3


def test_a_fold_removes_no_folder_it_did_not_make(home, tmp_path):
    """Prism dc2b078ef72f: a folder in the home whose name starts as the staging folder's does is not this code's
    by its name. What a killed run left is: it holds the marker that run wrote, which names the folder."""
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path)
    (home / ".state-whole-notes").mkdir()
    (home / ".state-whole-notes" / "notes.txt").write_text("the only copy", encoding="utf-8")
    killed = home / ".state-whole-killed"
    killed.mkdir()
    backup_restore.mark_staging(killed)
    (killed / "state.db").write_bytes(b"a copy")
    _aged(killed, home / ".state-whole-notes")

    assert _import(archive) is None
    assert (home / ".state-whole-notes" / "notes.txt").read_text(encoding="utf-8") == "the only copy"
    assert sorted(path.name for path in home.glob(".state-whole-*")) == [".state-whole-notes"]


def _aged(*folders: Path) -> None:
    two_days_ago = time.time() - 2 * 24 * 3600
    for folder in folders:
        os.utime(folder, (two_days_ago, two_days_ago))


def _plain_archive(home, tmp_path) -> Path:
    """An archive whose ``state.db`` names no session in a file: what every default home's backup holds."""
    staged, archive = tmp_path / "plain-staged.db", tmp_path / "plain.zip"
    _copy(home / "state.db", staged)
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(staged, "state.db")
    return archive


def test_the_next_run_removes_the_marked_staging_folders_a_killed_run_left_a_day_ago(home, tmp_path):
    """Reader of #2277, leftovers: a killed run's folder holds a full ``state.db`` and stayed for good, because it
    was only looked for when the incoming ``state.db`` names a file. A marked folder younger than a day may be a
    running import's; one with no marker is not this code's."""
    archive = _plain_archive(home, tmp_path)
    for name in (".state-whole-old", ".import-session-old", ".state-whole-young", ".import-session-young",
                 ".import-session-theirs"):
        (home / name).mkdir()
        (home / name / "state.db").write_bytes(b"a copy")
        if not name.endswith("theirs"):
            backup_restore.mark_staging(home / name)
    _aged(home / ".state-whole-old", home / ".import-session-old", home / ".import-session-theirs")

    assert _import(archive) is None
    assert sorted(path.name for path in home.glob(".*-*") if path.name.startswith((".state-whole-", ".import-"))) == [
        ".import-session-theirs", ".import-session-young", ".state-whole-young"]


def _before_any_heat(home, tmp_path) -> bytes:
    staged = tmp_path / "before-any-heat.db"
    _copy(home / "state.db", staged)
    return staged.read_bytes()


def test_an_import_carries_a_session_file_its_state_db_does_not_name_into_a_new_home(home, tmp_path, capsys):
    """Reader of #2277, B1: the update guard restored ``state.db`` and left the session's file at its place, a
    backup carried that file, and the archive is imported on a new machine. The file holds the only copy of the
    turns since; it is kept in ``sessions/.trash`` and the reason given is what happened."""
    state = _before_any_heat(home, tmp_path)
    _heated(home, "only in the file")
    archive = _archive(home, tmp_path, state=False, extra={"state.db": state})
    shutil.rmtree(home / "sessions")
    for side in ("", "-wal", "-shm"):
        (home / f"state.db{side}").unlink(missing_ok=True)

    assert _import(archive) is None
    out = capsys.readouterr().out
    assert _texts(home / "state.db") == ["before the heat"] and _named(home) == [] and not _place(home).exists()
    (kept,) = _replaced(home)
    assert _texts(kept) == ["before the heat", "only in the file"]
    assert "a fold left it behind" not in out and str(kept) in out
    assert not list(home.glob(".import-session-*"))


def test_an_import_of_a_state_db_no_release_reads_says_that_and_not_session_file(home, tmp_path, capsys):
    """Reader of #2277, A2: an unknown schema format in the header. No session is in a file there."""
    staged = tmp_path / "format.db"
    _copy(home / "state.db", staged)
    with staged.open("r+b") as stream:
        stream.seek(44)
        stream.write((9).to_bytes(4, "big"))
    archive = tmp_path / "format.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(staged, "state.db")
    before = _texts(home / "state.db")

    assert _import(archive) == 1
    out = capsys.readouterr().out
    assert "failed its integrity check" in out and "names a session in a file of its own" not in out
    assert _texts(home / "state.db") == before


def test_an_import_into_a_home_with_no_state_db_publishes_a_whole_one(home, tmp_path):
    _heated(home, "in the archive's file")
    archive = _archive(home, tmp_path)
    for path in (home / "state.db", _place(home)):
        for side in ("", "-wal", "-shm"):
            Path(f"{path}{side}").unlink(missing_ok=True)

    assert _import(archive) is None
    assert _texts(home / "state.db") == ["before the heat", "in the archive's file"] and _named(home) == []
    assert not _place(home).exists() and not list(home.glob(".state.db.*"))


def test_an_import_writes_another_programs_database_at_a_session_files_place(home, tmp_path):
    """Reader 3 B8: judged by the file's own word, not by its place."""
    theirs = tmp_path / "theirs.db"
    with closing(sqlite3.connect(theirs)) as conn:
        conn.execute("CREATE TABLE notes (text TEXT)")
        conn.execute("INSERT INTO notes VALUES ('theirs')")
        conn.commit()
    archive = _archive(home, tmp_path, file=False, extra={"sessions/ab/notes.db": theirs.read_bytes()})

    assert _import(archive) is None
    with closing(sqlite3.connect(home / "sessions" / "ab" / "notes.db")) as conn:
        assert conn.execute("SELECT text FROM notes").fetchall() == [("theirs",)]


def test_a_full_backup_leaves_out_the_folder_a_killed_import_staged_its_state_db_in(home, tmp_path):
    for folder in (".state-whole-abc", ".import-session-abc"):
        _copy(home / "state.db", home / folder / "state.db")

    assert _write_full_zip_backup(tmp_path / "full.zip", home)
    with zipfile.ZipFile(tmp_path / "full.zip") as zf:
        assert [name for name in zf.namelist() if name.endswith("state.db")] == ["state.db"]


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("killed_at", [1, 2, 3])
def test_an_import_killed_between_the_replacement_and_a_set_aside_loses_no_turn(home, tmp_path, killed_at):
    """Design section A.5: SIGKILL after ``state.db`` was replaced, before the ``killed_at``-th file is set aside.
    ``state.db`` names no file; each turn is in a ``*.replaced`` file or in the file still at its place, which
    three sweeps leave there and a heat takes back."""
    from persistence.sqlite.admin import session_move

    sessions = ("one", "two", "three")
    store, door = _opened(home)
    for sid in sessions[1:]:
        seed_session(store, sid, "telegram")
    persistence_assembly.close_all_stores()
    archive = _archive(home, tmp_path, file=False)
    for sid in sessions:
        _opened(home)[1].heat_session(sid)
        with closing(sqlite3.connect(session_file.path_for(home, sid))) as conn:
            conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                         "VALUES (?, 'user', ?, 9.0, ?)", (sid, f"{sid} since the archive", f"uid-{sid}"))
            conn.commit()
    persistence_assembly.close_all_stores()

    pid = os.fork()
    if not pid:
        calls, real = [], session_move.set_aside

        def set_aside(*args, **kwargs):
            calls.append(1)
            if len(calls) == killed_at:
                os.kill(os.getpid(), 9)
            return real(*args, **kwargs)

        session_move.set_aside = set_aside
        try:
            _import(archive)
        finally:
            os._exit(1)  # only when the kill did not happen
    assert os.waitpid(pid, 0)[1] == 9

    def held(path) -> set[str]:
        with closing(sqlite3.connect(path)) as conn:
            return {row[0] for row in conn.execute("SELECT content FROM messages")}

    assert _named(home) == [] and len(_replaced(home)) == killed_at - 1
    store, door = _opened(home)
    for _ in range(3):
        door.sweep_session_files()
    at_place = [sid for sid in sessions if session_file.path_for(home, sid).exists()]
    assert len(at_place) == len(sessions) - (killed_at - 1)
    for sid in at_place:
        door.heat_session(sid)
    persistence_assembly.close_all_stores()
    assert sorted(_named(home)) == sorted(at_place)
    everywhere = set().union(*(held(path) for path in _replaced(home)),
                              *(held(session_file.path_for(home, sid)) for sid in at_place))
    assert {f"{sid} since the archive" for sid in sessions} <= everywhere


def test_a_default_home_gets_two_reads_and_nothing_else(tmp_path, monkeypatch):
    """Design section C: a home that never had a session file pays one read of the incoming ``state.db`` and one
    of the one it replaces, no folder, no listing."""
    home = tmp_path / "plain"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    seed_session(store, "one", "telegram")
    seed_messages(store, "one", {"role": "user", "content": "plain"})
    persistence_assembly.close_all_stores()
    snapshot = create_quick_snapshot(hermes_home=home)
    staged = tmp_path / "staged.db"
    _copy(home / "state.db", staged)
    archive = tmp_path / "plain.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.write(staged, "state.db")
    reads, real, live = [], backup_restore.sessions_named_by, backup_restore.replaced_registry
    monkeypatch.setattr(backup_restore, "sessions_named_by", lambda path, **kw: reads.append("copy") or real(path, **kw))
    monkeypatch.setattr(backup_restore, "replaced_registry", lambda path: reads.append("live") or live(path))
    forbidden = lambda *a, **k: pytest.fail("a default home was given more than the reads")  # noqa: E731
    monkeypatch.setattr(backup_restore, "set_replaced_aside", lambda path, named: [] if not named else forbidden())
    monkeypatch.setattr(backup_restore.tempfile, "TemporaryDirectory", forbidden)

    assert _import(archive) is None
    assert reads == ["copy", "live"]
    del reads[:]
    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    assert reads == ["copy", "live"]
    assert _texts(home / "state.db") == ["plain"]
    del reads[:]
    for name in ("state.db", "state.db-wal", "state.db-shm"):
        (home / name).unlink(missing_ok=True)
    assert _import(archive) is None  # a home with no state.db: the one read, and no folder to stage it in
    assert reads == ["copy"] and _texts(home / "state.db") == ["plain"] and not list(home.glob(".state*"))


# snapshot restore


def _old_snapshot(home) -> str:
    """A quick snapshot as a release before this design wrote it: ``state.db`` as it names the session's file,
    and the file, both listed."""
    snapshot = create_quick_snapshot(hermes_home=home)
    folder, rel = home / "state-snapshots" / snapshot, _place(home).relative_to(home).as_posix()
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    for name in ("state.db", rel):
        (folder / name).unlink(missing_ok=True)
        _copy(home / name, folder / name)
        manifest["files"][name] = (folder / name).stat().st_size
    manifest.pop("session_files", None)
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return snapshot


def _tree(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


def test_a_restore_folds_the_snapshots_session_file_into_a_copy_and_sets_the_live_file_aside(home):
    _heated(home, "in the snapshot's file")
    snapshot = _old_snapshot(home)
    folder = home / "state-snapshots" / snapshot
    held = _tree(folder)
    _written(home, "after the snapshot")

    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    assert _texts(home / "state.db") == ["before the heat", "in the snapshot's file"] and _named(home) == []
    assert not _place(home).exists() and _tree(folder) == held and not list(home.glob(".state-whole-*"))
    (kept,) = _replaced(home)
    assert _texts(kept) == ["before the heat", "in the snapshot's file", "after the snapshot"]


def test_a_restore_is_refused_before_any_file_changes_when_the_snapshot_lacks_a_file_its_state_db_names(home, capsys):
    _heated(home, "in the file")
    snapshot = _old_snapshot(home)
    folder = home / "state-snapshots" / snapshot
    (folder / _place(home).relative_to(home)).unlink()
    (home / "config.yaml").write_text("persistence:\n  provider: sqlite-sessions\n# later\n", encoding="utf-8")
    before = (home / "state.db").read_bytes(), _place(home).read_bytes(), (home / "config.yaml").read_bytes()

    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert ((home / "state.db").read_bytes(), _place(home).read_bytes(), (home / "config.yaml").read_bytes()) == before
    assert "cannot be brought to hold it" in capsys.readouterr().out and not list(home.glob(".state-whole-*"))


def test_a_restore_of_a_snapshot_from_before_a_heat_keeps_the_turns_since_in_a_replaced_file(home):
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "since the heat")

    assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    assert _texts(home / "state.db") == ["before the heat"] and _named(home) == [] and not _place(home).exists()
    (kept,) = _replaced(home)
    assert _texts(kept) == ["before the heat", "since the heat"]


def test_a_file_that_cannot_be_set_aside_stays_at_its_place_and_the_restore_says_so(home, monkeypatch):
    """The window of design section A.5 and a refused move leave the same home: ``state.db`` names no file, the
    file is at its place with every turn, and a heat takes it back."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "since the heat")
    (home / "sessions" / ".trash").rename(home / "sessions" / ".trash-gone")

    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    persistence_assembly.close_all_stores()
    assert _named(home) == [] and _texts(_place(home)) == ["before the heat", "since the heat"]
    (home / "sessions" / ".trash-gone").rename(home / "sessions" / ".trash")
    _store, door = _opened(home)
    for _ in range(3):
        door.sweep_session_files()
    assert _place(home).exists()
    assert door.heat_session("one").status == "adopted" and _named(home) == ["one"]
    assert _texts(_place(home)) == ["before the heat", "since the heat"]


def test_a_restore_does_not_write_through_a_link_at_a_session_files_place(home):
    """Prism df3bc6bf4bbf: the place of a session's file must not lead a restore into another home's database."""
    _heated(home, "in the file")
    snapshot = _old_snapshot(home)
    other = home / "profiles" / "other"
    other.mkdir(parents=True)
    with closing(sqlite3.connect(other / "state.db")) as conn:
        conn.execute("CREATE TABLE theirs (x)")
        conn.commit()
    theirs = (other / "state.db").read_bytes()
    for side in ("", "-wal", "-shm"):
        Path(f"{_place(home)}{side}").unlink(missing_ok=True)
    _place(home).symlink_to(other / "state.db")

    restore_quick_snapshot(snapshot, hermes_home=home)
    persistence_assembly.close_all_stores()
    assert (other / "state.db").read_bytes() == theirs
    assert _texts(home / "state.db") == ["before the heat", "in the file"] and _named(home) == []


def test_a_restore_without_state_db_leaves_the_live_session_files(home):
    _heated(home, "in the file")
    snapshot = _old_snapshot(home)
    path = home / "state-snapshots" / snapshot / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["files"]["state.db"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    _written(home, "after the snapshot")

    restore_quick_snapshot(snapshot, hermes_home=home)
    assert _named(home) == ["one"] and _replaced(home) == []
    assert _texts(_place(home)) == ["before the heat", "in the file", "after the snapshot"]


def test_a_restore_that_did_not_restore_state_db_fails_when_the_snapshot_lists_session_files(home):
    """Prism 774d36cb951d: they are one unit with ``state.db``; the restore of the rest is not a success."""
    _heated(home, "in the file")
    snapshot = _old_snapshot(home)
    (home / "state-snapshots" / snapshot / "state.db").unlink()
    _written(home, "after the snapshot")

    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _named(home) == ["one"] and _texts(_place(home)) == ["before the heat", "in the file", "after the snapshot"]


@pytest.mark.platforms("posix")
def test_a_restore_folds_no_file_from_outside_the_snapshot(home, capsys):
    """Prism cbb220ef1006: a shard folder of the snapshot that is a link out of it holds no file of the snapshot."""
    _heated(home, "in the snapshot's file")
    snapshot = _old_snapshot(home)
    shard = home / "state-snapshots" / snapshot / _place(home).parent.relative_to(home)
    for path in shard.iterdir():
        path.unlink()
    shard.rmdir()
    shard.symlink_to(_place(home).parent)
    _written(home, "after the snapshot")
    before = (home / "state.db").read_bytes()

    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert (home / "state.db").read_bytes() == before and "cannot be brought to hold it" in capsys.readouterr().out
    assert _texts(_place(home)) == ["before the heat", "in the snapshot's file", "after the snapshot"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes in a read-only folder")
@pytest.mark.platforms("posix")
def test_a_snapshot_state_db_that_cannot_be_opened_is_refused_by_the_restores_own_check(tmp_path, monkeypatch, caplog):
    """Reader 3 B7: the ``state.db`` of a snapshot in a folder that cannot be written is refused by the restore's
    own check, in the restore's own words. That check runs before any file is changed (t_48c8f47d), so the
    snapshot's other files are not restored either, and the restore is not a success."""
    home = tmp_path / "plain"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model: old\n", encoding="utf-8")
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    seed_session(store, "one", "telegram")
    persistence_assembly.close_all_stores()
    snapshot = create_quick_snapshot(hermes_home=home)
    (home / "config.yaml").write_text("model: new\n", encoding="utf-8")
    folder = home / "state-snapshots" / snapshot
    folder.chmod(0o500)
    try:
        assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    finally:
        folder.chmod(0o700)
    assert (home / "config.yaml").read_text(encoding="utf-8") == "model: new\n"
    assert "the snapshot's state.db cannot be restored" in caplog.text and "cannot be made whole" not in caplog.text


def test_a_restore_carries_a_session_file_the_snapshots_state_db_does_not_name(home, caplog):
    """Reader of #2277, B1: a snapshot of an earlier release lists a session's file that its ``state.db`` does
    not name. It is kept in ``sessions/.trash`` with its turns, and that is logged; the snapshot is not written in."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "turn only in the file")
    folder, rel = home / "state-snapshots" / snapshot, _place(home).relative_to(home).as_posix()
    _copy(_place(home), folder / rel)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][rel] = (folder / rel).stat().st_size
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    # A snapshot state.db that names no file is restored from where it lies, and that read leaves -wal/-shm there.
    held = {name: data for name, data in _tree(folder).items() if not name.startswith("state.db-")}
    _written(home, "after the snapshot")

    with caplog.at_level("WARNING"):
        assert restore_quick_snapshot(snapshot, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    assert _texts(home / "state.db") == ["before the heat"] and _named(home) == [] and not _place(home).exists()
    assert sorted(map(_texts, _replaced(home))) == [  # the snapshot's file, carried, and the live one, set aside
        ["before the heat", "turn only in the file"], ["before the heat", "turn only in the file", "after the snapshot"]]
    assert "does not name" in caplog.text and not list(home.glob(".import-session-*"))
    assert {name: data for name, data in _tree(folder).items() if not name.startswith("state.db-")} == held


def test_a_restore_in_a_process_that_loaded_the_storage_code_before_the_update_is_refused_in_words(
        tmp_path, monkeypatch, capsys):
    """Reader of #2277, mixed code: a chat left open over an update holds the storage code of the release before,
    which cannot say which sessions a ``state.db`` names. The restore refuses and says to restart."""
    from persistence.sqlite.admin.store import SQLiteStoreAdmin

    home = tmp_path / "plain"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    seed_session(store, "one", "telegram")
    persistence_assembly.close_all_stores()
    snapshot = create_quick_snapshot(hermes_home=home)
    before = (home / "state.db").read_bytes()
    monkeypatch.delattr(SQLiteStoreAdmin, "sessions_named_in_files")

    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert "restart" in capsys.readouterr().out and (home / "state.db").read_bytes() == before


def _listed(folder: Path, rel: str, src: Path) -> None:
    """Put a copy of the database ``src`` into a snapshot at ``rel`` and list it in the manifest."""
    _copy(src, folder / rel)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"][rel] = (folder / rel).stat().st_size
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_a_snapshot_that_records_no_session_files_and_whose_state_db_cannot_be_read_restores_nothing(
        tmp_path, monkeypatch, capsys):
    """Reader 7 F1, an ordinary home: a snapshot from before its manifest had ``session_files`` has only its
    ``state.db`` to say which session files are its own. One that cannot be read restores nothing and is a failure."""
    home = tmp_path / "plain"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("model: in the snapshot\n", encoding="utf-8")
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    seed_session(store, "one", "telegram")
    persistence_assembly.close_all_stores()
    folder = home / "state-snapshots" / create_quick_snapshot(hermes_home=home)
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    manifest.pop("session_files", None)
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with (folder / "state.db").open("r+b") as stream:
        stream.seek(100)
        stream.write(b"\x55" * 2900)
    (home / "config.yaml").write_text("model: live\n", encoding="utf-8")
    before = (home / "state.db").read_bytes()

    assert restore_quick_snapshot(folder.name, hermes_home=home) is False
    assert (home / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    assert (home / "state.db").read_bytes() == before and "nothing was restored" in capsys.readouterr().out


def test_an_import_carries_a_file_with_a_named_sessions_name_in_another_shard(home, tmp_path, capsys):
    """Reader 7 F2: the archive's ``state.db`` names session one's file by its place. A file called ``one.db`` in
    another shard is a file nobody names: it is carried with its turns, and that is said."""
    _heated(home, "in the named file")
    stray = tmp_path / "stray.db"
    _copy(_place(home), stray)
    with closing(sqlite3.connect(stray)) as conn:
        conn.execute(INSERT, ("only in the other shard",) * 2)
        conn.commit()
    other = "sessions/ff/one.db"
    assert other != _place(home).relative_to(home).as_posix()
    archive = _archive(home, tmp_path)
    with zipfile.ZipFile(archive, "a") as zf:
        zf.write(stray, other)

    assert _import(archive) is None
    assert other in capsys.readouterr().out and not (home / other).exists()
    assert ["before the heat", "in the named file", "only in the other shard"] in list(map(_texts, _replaced(home)))
    assert _texts(home / "state.db") == ["before the heat", "in the named file"]


def test_a_restore_carries_a_file_with_a_named_sessions_name_in_another_shard(home, tmp_path, caplog):
    """Reader 7 F3: the same file in a snapshot."""
    _heated(home, "in the named file")
    folder = home / "state-snapshots" / _old_snapshot(home)
    stray = tmp_path / "stray.db"
    _copy(_place(home), stray)
    with closing(sqlite3.connect(stray)) as conn:
        conn.execute(INSERT, ("only in the other shard",) * 2)
        conn.commit()
    _listed(folder, "sessions/ff/one.db", stray)

    with caplog.at_level("WARNING"):
        assert restore_quick_snapshot(folder.name, hermes_home=home) is True
    persistence_assembly.close_all_stores()
    assert "sessions/ff/one.db is a session's own file" in caplog.text and not (home / "sessions/ff/one.db").exists()
    assert ["before the heat", "in the named file", "only in the other shard"] in list(map(_texts, _replaced(home)))


@pytest.mark.parametrize("kind", ["newer", "damaged"])
def test_a_restore_carries_an_unnamed_file_it_cannot_read_and_is_not_a_success(home, tmp_path, caplog, kind):
    """Reader 7 F4: a file at a session's place that the snapshot's ``state.db`` does not name and that this
    release cannot read (a newer file version, damage) may be somebody's turns. It is kept in ``sessions/.trash``
    byte for byte, and the restore says so and is not a success."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "turn only in the file")
    folder, rel = home / "state-snapshots" / snapshot, _place(home).relative_to(home).as_posix()
    _listed(folder, rel, _place(home))
    if kind == "newer":
        with closing(sqlite3.connect(folder / rel)) as conn:
            conn.execute("UPDATE schema_version SET version = version + 50")
            conn.commit()
    else:
        with (folder / rel).open("r+b") as stream:
            stream.seek(100)
            stream.write(b"\x55" * 2900)
    held = (folder / rel).read_bytes()

    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    persistence_assembly.close_all_stores()
    assert "cannot be read as a session's file by this release" in caplog.text
    assert len(_replaced(home)) == 2  # the snapshot's file, carried, and the live one, set aside
    assert kind == "newer" or [path for path in _replaced(home) if path.read_bytes() == held]
    assert _texts(home / "state.db") == ["before the heat"]


def test_a_restore_names_another_programs_database_it_leaves_out(tmp_path, monkeypatch, capsys):
    """Reader 7 F5, an ordinary home: a snapshot of an earlier release holds another program's database at a
    session file's place. It is not put back (ruled), and one line names it; nothing is carried."""
    home = tmp_path / "plain"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    seed_session(store, "one", "telegram")
    persistence_assembly.close_all_stores()
    folder = home / "state-snapshots" / create_quick_snapshot(hermes_home=home)
    notes = tmp_path / "notes.db"
    with closing(sqlite3.connect(notes)) as conn:
        conn.execute("CREATE TABLE notes (t)")
        conn.commit()
    _listed(folder, "sessions/ab/notes.db", notes)

    assert restore_quick_snapshot(folder.name, hermes_home=home) is True
    out = capsys.readouterr().out
    assert "sessions/ab/notes.db is another program's database and was left out" in out
    assert not list(home.glob("sessions/ab/*")) + list(home.glob("sessions/.trash/*"))
    assert (folder / "sessions/ab/notes.db").is_file()


# update guard


def _damage(path: Path, table: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
        size = conn.execute("PRAGMA page_size").fetchone()[0]
    with path.open("r+b") as stream:
        stream.seek((page - 1) * size)
        stream.write(b"\x00" * 16)


def _guard(home, snapshot) -> None:
    update_cmd_maint._verify_and_restore_one_state_db(home, label="default home", snapshot_id=snapshot)
    persistence_assembly.close_all_stores()


def test_the_guard_sets_the_files_the_damaged_state_db_named_aside_as_import_and_restore_do(home, capsys):
    """Ruling 2: no session is left split between the restored ``state.db`` and a file it does not name."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "since the snapshot")
    _damage(home / "state.db", "gateway_routing")

    _guard(home, snapshot)
    out = capsys.readouterr().out
    assert "Auto-restored from snapshot" in out and "1 session file(s) the replaced state.db had named" in out
    assert _texts(home / "state.db") == ["before the heat"] and _named(home) == [] and not _place(home).exists()
    (kept,) = _replaced(home)
    assert _texts(kept) == ["before the heat", "since the snapshot"]


def test_the_guard_folds_the_file_an_older_snapshot_holds_before_it_publishes(home, capsys):
    _heated(home, "in the snapshot's file")
    snapshot = _old_snapshot(home)
    _damage(home / "state.db", "gateway_routing")

    _guard(home, snapshot)
    assert "Auto-restored from snapshot" in capsys.readouterr().out
    assert _texts(home / "state.db") == ["before the heat", "in the snapshot's file"] and _named(home) == []
    assert len(_replaced(home)) == 1 and not list(home.glob(".state-whole-*"))


def test_the_guard_leaves_the_files_at_their_places_when_the_damaged_registry_cannot_be_read(home, capsys):
    """What the guard cannot do: a ``sessions`` table that cannot be read names nothing, so nothing is moved. No
    message is lost: the file holds every turn and no sweep takes it."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "since the snapshot")
    _damage(home / "state.db", "sessions")

    _guard(home, snapshot)
    assert "Auto-restored from snapshot" in capsys.readouterr().out
    assert _named(home) == [] and _replaced(home) == []
    assert _texts(_place(home)) == ["before the heat", "since the snapshot"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read-only file")
@pytest.mark.platforms("posix")
def test_the_guard_says_its_result_when_a_file_the_damaged_state_db_named_cannot_be_written(home, capsys):
    """Reader of #2277, B2: the file cannot be brought up to date, so it is not moved. That is said, and the
    guard goes on to its own result."""
    snapshot = create_quick_snapshot(hermes_home=home)
    _heated(home, "since the snapshot")
    _damage(home / "state.db", "gateway_routing")
    _place(home).chmod(0o444)
    _place(home).parent.chmod(0o555)
    try:
        _guard(home, snapshot)
    finally:
        _place(home).parent.chmod(0o700)
    out = capsys.readouterr().out
    assert "Auto-restored from snapshot" in out and "its file was not set aside and is still at its place" in out
    assert _named(home) == [] and _texts(_place(home)) == ["before the heat", "since the snapshot"]
