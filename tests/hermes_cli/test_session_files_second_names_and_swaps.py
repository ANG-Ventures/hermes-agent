"""What the rerun on a Mac found last (card t_59e7ddf8): an import that reaches a live session file by a second name it
has in the home, a ``prepare`` through a link, a folder or a file swapped for a link while a verb runs, and an export
from a store that cannot pin one read transaction while the session is folded."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from hermes_cli.backup import _write_full_zip_backup
from persistence.core.errors import SessionFileRefused
from persistence.sqlite.admin import session_file, session_move
from persistence.sqlite.admin._base import AdminFile
from persistence.sqlite.conversation._store import retirement
from persistence.sqlite.housekeeping import _portability
from tests.hermes_cli import test_session_files_final_mac_read as mac
from tests.hermes_cli import test_session_files_write_in as written_in
from tests.hermes_cli import test_sessions_cmd_files as commands
from tests.hermes_cli.test_session_files_write_in import (  # noqa: F401 -- fixtures, the lab among them
    _heated, _import, _no_real_gateway_service, _opened, _place, _texts, _written, session_files_lab)

home, command_home = written_in.home, commands.home
pytestmark = pytest.mark.platforms("posix")
CONFIG = "persistence:\n  provider: sqlite-sessions\n"


# 1. an import that reaches a live session file by another name


def _second_name(home: Path, how: str) -> str:
    """Give the live file of ``one`` another name in ``home``; that name, relative to it."""
    place = _place(home)
    if how == "a link to sessions":
        (home / "alias").symlink_to(home / "sessions")
        return f"alias/{place.parent.name}/one.db"
    if how == "a link to the shard":
        (home / "alias").symlink_to(place.parent)
        return "alias/one.db"
    name = {"a link to the file": "alias.db", "a hard link": "alias.db", "a hard link with no .db": "notes.bin",
            "a hard link in a profile": "profiles/other/alias.db"}[how]
    (home / name).parent.mkdir(parents=True, exist_ok=True)
    if how == "a link to the file":
        (home / name).symlink_to(place)
    else:
        os.link(place, home / name)
    return name


def _member(home: Path, tmp_path: Path, what: str) -> Path:
    member = tmp_path / "member"
    if what == "an older copy":
        written_in._copy(_place(home), member)
    else:
        with closing(sqlite3.connect(member)) as conn:
            conn.execute("CREATE TABLE notes (text)")
            conn.commit()
    return member


@pytest.mark.parametrize("what", ["an older copy", "another program's database"])
@pytest.mark.parametrize("how", ["a link to sessions", "a link to the shard", "a link to the file", "a hard link",
                                 "a hard link with no .db", "a hard link in a profile"])
def test_an_import_never_writes_over_a_live_session_file_by_another_name_it_has(how, what, home, tmp_path, capsys):
    _heated(home, "in the archive")
    member = _member(home, tmp_path, what)
    _written(home, "only in the file")
    rel = _second_name(home, how)
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(member, rel)
        zf.writestr("zz-last.txt", "the import goes on")
    assert _import(tmp_path / "a.zip") == 1
    assert _texts(_place(home)) == ["before the heat", "in the archive", "only in the file"]
    said = capsys.readouterr().out
    assert rel in said and str(_place(home)) in said and "another name of a session's file" in said
    assert (home / "zz-last.txt").exists()


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root lists any folder")
@pytest.mark.parametrize("unlisted", ["sessions", "the shard"])
def test_a_live_file_in_a_folder_that_may_not_be_listed_is_known_by_its_other_name(unlisted, home, tmp_path):
    _heated(home, "in the archive")
    member = _member(home, tmp_path, "an older copy")
    _written(home, "only in the file")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(member, _second_name(home, "a hard link"))
    folder = home / "sessions" if unlisted == "sessions" else _place(home).parent
    folder.chmod(0o311)
    try:
        assert _import(tmp_path / "a.zip") == 1
    finally:
        folder.chmod(0o700)
    assert _texts(_place(home)) == ["before the heat", "in the archive", "only in the file"]


def test_hermess_own_backup_of_a_hard_linked_session_file_loses_no_later_turn(home, tmp_path):
    _heated(home, "in the backup")
    _second_name(home, "a hard link")
    persistence_assembly.close_all_stores()
    assert _write_full_zip_backup(tmp_path / "own.zip", home)
    _written(home, "after the backup")
    assert "alias.db" in zipfile.ZipFile(tmp_path / "own.zip").namelist()
    _import(tmp_path / "own.zip")
    (kept,) = written_in._replaced(home)  # state.db was replaced: the file it named is set aside, with its every turn
    assert _texts(kept) == ["before the heat", "in the backup", "after the backup"]


def test_an_import_keeps_a_file_set_aside_that_has_another_name(home, tmp_path):
    kept = home / "sessions" / ".trash" / "one.db.1234567890123456789.replaced"
    _heated(home, "in the archive")
    written_in._copy(_place(home), kept)
    member = _member(home, tmp_path, "another program's database")
    (home / "alias").symlink_to(home / "sessions")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(member, f"alias/.trash/{kept.name}")
    assert _import(tmp_path / "a.zip") == 1
    assert _texts(kept) == ["before the heat", "in the archive"]


@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root lists any folder")
def test_an_import_keeps_a_file_set_aside_where_it_may_not_be_listed_by_its_hard_link(home, tmp_path, capsys):
    """Nothing names such a file: no listing and no registry row. Other files with two names are imported."""
    kept = home / "sessions" / ".trash" / "one.db.1234567890123456789.replaced"
    _heated(home, "in the archive")
    member = _member(home, tmp_path, "an older copy")
    _written(home, "only in the file")
    written_in._copy(_place(home), kept)
    os.link(kept, home / "alias.db")
    (home / "notes.txt").write_text("before", encoding="utf-8")
    os.link(home / "notes.txt", home / "notes-too.txt")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(member, "alias.db")
        zf.writestr("notes.txt", "from the archive")
    kept.parent.chmod(0o300)
    try:
        assert _import(tmp_path / "a.zip") == 1
    finally:
        kept.parent.chmod(0o700)
    assert _texts(kept) == ["before the heat", "in the archive", "only in the file"]
    assert "alias.db" in capsys.readouterr().out
    assert (home / "notes.txt").read_text(encoding="utf-8") == "from the archive"


def test_another_programs_database_with_two_names_is_imported_as_before(home, tmp_path):
    notes = home / "sessions" / "ab" / "notes.db"
    shutil.copy(_member(home, tmp_path, "another program's database"), notes)
    os.link(notes, home / "notes.db")
    with closing(sqlite3.connect(tmp_path / "member")) as conn:
        conn.execute("INSERT INTO notes VALUES ('from the archive')")
        conn.commit()
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", CONFIG)
        zf.write(tmp_path / "member", "notes.db")
    assert _import(tmp_path / "a.zip") is None
    with closing(sqlite3.connect(home / "notes.db")) as conn:
        assert conn.execute("SELECT text FROM notes").fetchall() == [("from the archive",)]


# 2. a prepare through a link


@pytest.mark.parametrize("there", [True, False], ids=["to a folder", "to nothing"])
@pytest.mark.parametrize("where", ["sessions", "sessions/ab", "sessions/.trash"])
def test_prepare_makes_nothing_in_a_home_with_a_link(where, there, command_home, tmp_path, capsys):
    outside, link = tmp_path / "outside", command_home / where
    if there:
        outside.mkdir()
        (outside / "theirs.txt").write_text("x", encoding="utf-8")
    shutil.rmtree(command_home / "sessions", ignore_errors=True)
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(outside)
    code, out = commands._run(capsys, "prepare")
    assert code == 1 and f"{link} is a symbolic link" in out[-1]
    assert (os.listdir(outside) == ["theirs.txt"]) if there else not outside.exists()
    assert where == "sessions" or os.listdir(command_home / "sessions") == [link.name]  # nothing beside it either


# 3. a folder swapped for a link while a verb runs


def _everything(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def _swapped(place: Path, tmp_path: Path, *, same: bool) -> None:
    """What somebody does meanwhile: ``place`` is moved away and a link to ``outside`` is put there, which holds
    nothing, or (``same``) files of the same names."""
    if same:  # no file SQLite keeps beside a database: one that is there after was made through the link
        shutil.copytree(place, tmp_path / "outside", ignore=shutil.ignore_patterns("*-wal", "*-shm"))
    else:
        (tmp_path / "outside").mkdir()
    (tmp_path / "before").mkdir()
    shutil.copytree(tmp_path / "outside", tmp_path / "before", dirs_exist_ok=True)
    place.rename(tmp_path / "parked")
    place.symlink_to(tmp_path / "outside")


def _after(monkeypatch, name: str, nth: int, then) -> None:
    """Have ``then`` run right after the ``nth`` call of ``session_file.<name>``."""
    real, calls = getattr(session_file, name), []

    def watched(*args, **kwargs):
        done = real(*args, **kwargs)
        calls.append(1)
        if len(calls) == nth:
            then()
        return done

    monkeypatch.setattr(session_file, name, watched)


@pytest.mark.parametrize("same", [False, True], ids=["an empty folder", "a folder with the same files"])
@pytest.mark.parametrize("verb, where, step, nth", [
    ("heat", "shard", "refuse_links", 1), ("heat", "shard", "refuse_link_at", 1), ("heat", "shard", "full_flush", 1),
    ("heat", "sessions", "refuse_links", 1), ("release", "sessions/.trash", "refuse_links", 2),
    ("release", "sessions/.trash", "refuse_link_at", 5), ("release", "shard", "refuse_links", 1), ("release", "shard", "refuse_links", 2),
    ("purge", "sessions/.trash", "refuse_links", 2), ("purge", "sessions/.trash", "refuse_link_at", 1),
    ("sweep", "sessions/.trash", "refuse_links", 1), ("sweep", "shard", "refuse_links", 1),
    ("sweep", "sessions", "refuse_link_at", 2)])
def test_a_verb_changes_nothing_through_a_link_made_while_it_runs(verb, where, step, nth, same, command_home, tmp_path,
                                                                  monkeypatch, capsys):
    home = command_home
    commands._run(capsys, "prepare")
    for session_id in ("a", "b"):
        assert commands._run(capsys, "heat", session_id=session_id)[0] == 0
    assert commands._run(capsys, "fold", session_id="b")[0] == 0
    if verb == "purge":
        mac._sweep(home)
    persistence_assembly.close_all_stores()
    about = {"heat": "c", "release": "a"}.get(verb, "b")
    place = session_file.path_for(home, about).parent if where == "shard" else home / where
    held, states = _everything(place), commands._states(home)
    _after(monkeypatch, step, nth, lambda: _swapped(place, tmp_path, same=same))
    if verb == "sweep":
        assert session_move.sweep(AdminFile(home / "state.db", read_only=False), now=2e10)["trashed"] == 0
    else:
        how = {"heat": {"session_id": "c"}, "purge": {"dry_run": False},
               "release": {"session_id": "a", "discard_file": True, "accept_loss": True}}[verb]
        code, out = commands._run(capsys, verb, **how)
        assert code == 1 and "is a symbolic link" in out[-1]
    persistence_assembly.close_all_stores()
    assert place.is_symlink()  # the swap did happen
    outside = _everything(tmp_path / "outside")
    if step == "refuse_link_at":  # between the last look and the read: SQLite opens by path, and a read makes these two
        outside = {name: data for name, data in outside.items()
                   if not (name.endswith("-shm") or (name.endswith("-wal") and not data))}
    assert outside == _everything(tmp_path / "before")
    assert commands._states(home) == states
    parked = _everything(tmp_path / "parked")
    assert {name: parked.get(name) for name in held if name.endswith(".db")} == {
        name: data for name, data in held.items() if name.endswith(".db")}


@pytest.mark.parametrize("step, nth, then", [
    ("full_flush", 1, "a link"), ("full_flush", 1, "nothing"), ("full_flush", 1, "an empty folder"),
    ("_fsync_dir", 1, "nothing"), ("_fsync_dir", 2, "nothing")])  # the sync of ``create``, then that of ``publish``
def test_a_heat_whose_shard_is_gone_before_it_opens_something_there_is_refused(step, nth, then, command_home, tmp_path,
                                                                               monkeypatch, capsys):
    """The swap comes right BEFORE the step, which opens by name what was there (the flush does on macOS only)."""
    home, calls = command_home, []
    commands._run(capsys, "prepare")
    shard, states, real = session_file.path_for(home, "a").parent, commands._states(home), getattr(session_file, step)

    def swapped_first(path: Path) -> None:
        calls.append(path)
        if len(calls) == nth:
            _swapped(shard, tmp_path, same=False)
            if then != "a link":
                shard.unlink()
            if then == "an empty folder":
                shard.mkdir()
        real(path)

    monkeypatch.setattr(session_file, step, swapped_first)
    code, out = commands._run(capsys, "heat", session_id="a")
    assert len(calls) >= nth and code == 1 and "refused: " in out[-1]
    assert then != "a link" or f"{shard} is a symbolic link" in out[-1]
    assert commands._states(home) == states and _everything(tmp_path / "outside") == {}
    if os.path.lexists(shard):
        shard.unlink() if shard.is_symlink() else shard.rmdir()
    (tmp_path / "parked").rename(shard)
    assert commands._run(capsys, "heat", session_id="a")[0] == 0


def test_a_damaged_file_behind_a_link_is_still_given_up_by_the_fold(command_home, tmp_path, capsys):
    """A fold works in a linked home, and its way of keeping a damaged file goes on working there."""
    home = command_home
    commands._run(capsys, "prepare")
    assert commands._run(capsys, "heat", session_id="a")[0] == 0
    place = session_file.path_for(home, "a")
    os.truncate(place, place.stat().st_size // 2)
    mac._linked(home / "sessions", tmp_path / "outside")
    code, out = commands._run(capsys, "fold", session_id="a")
    assert code == 1 and "damaged" in out[-1] and commands._states(home)["a"] is None
    assert [path.name.endswith(".damaged") for path in (tmp_path / "outside" / ".trash").iterdir()] == [True]


@pytest.mark.parametrize("when", ["before the link", "as it is linked"])
def test_a_heat_never_publishes_a_link_put_in_the_place_of_its_own_file(when, command_home, tmp_path, monkeypatch, capsys):
    """The name a heat gives its file becomes a link to a database outside the home after the heat checked it."""
    home, outside = command_home, tmp_path / "outside.db"
    commands._run(capsys, "prepare")
    with closing(sqlite3.connect(outside)) as conn:
        conn.execute("CREATE TABLE notes (text)")
        conn.commit()
    place, real_publish, real_link, swapped = session_file.path_for(home, "a"), session_file.publish, os.link, []

    def swap(made: Path) -> None:
        made.rename(tmp_path / "parked")
        made.symlink_to(outside)
        swapped.append(made)

    def publish(made, *args, **kwargs):
        if when == "before the link" and not swapped:
            swap(made)
        return real_publish(made, *args, **kwargs)

    def link(src, dst, **kwargs):
        if when == "as it is linked" and not swapped:
            swap(place.parent / src)
        return real_link(src, dst, **kwargs)

    monkeypatch.setattr(session_file, "publish", publish)
    monkeypatch.setattr(os, "link", link)
    code, out = commands._run(capsys, "heat", session_id="a")
    assert swapped and outside.stat().st_nlink == 1  # no second name of it in the home
    assert code == 1 and "heat the session again" in out[-1]
    assert not os.path.lexists(place) and commands._states(home)["a"] is None
    assert commands._run(capsys, "heat", session_id="a")[0] == 0


def test_a_heat_leaves_a_file_restored_over_the_name_it_just_gave(command_home, tmp_path, monkeypatch, capsys):
    home = command_home
    commands._run(capsys, "prepare")
    place, real_link, restored = session_file.path_for(home, "a"), os.link, tmp_path / "restored"
    restored.write_bytes(b"the only copy")

    def link(src, dst, **kwargs):
        real_link(src, dst, **kwargs)
        restored.replace(place)

    monkeypatch.setattr(os, "link", link)
    code, out = commands._run(capsys, "heat", session_id="a")
    assert code == 1 and "heat the session again" in out[-1] and commands._states(home)["a"] is None
    assert place.read_bytes() == b"the only copy"


# 4. an export from a store that has no pooled reader to give


@pytest.fixture(params=["a read-only store", "no free reader"])
def no_pooled_reader(request, home, monkeypatch):
    """A store of ``home``, whose session has a turn only in its file, that has no pooled reader for an export."""
    _heated(home, "in the file")
    if request.param == "a read-only store":
        persistence_assembly.close_all_stores()
        with persistence_assembly.open_persistence_reader(home / "state.db") as store:
            yield store
    else:
        store, _door = _opened(home)
        monkeypatch.setattr(store.maintenance._store.holder(), "_checkout_read_conn", lambda: None)
        yield store


@pytest.fixture
def unpinned(no_pooled_reader, monkeypatch):
    """The same where the export can open no reader of its own either, so each of its reads stands alone."""
    monkeypatch.setattr(retirement, "_fd_headroom_ok", lambda **_kw: False)
    return no_pooled_reader


def _before_each_check(monkeypatch, then) -> None:
    """Have ``then`` run, in a thread of its own, after an export's reads and before its look for session files."""
    real = _portability.refuse_in_files

    def checked(holder, session_ids):
        (thread := threading.Thread(target=then)).start()
        thread.join()
        real(holder, session_ids)

    monkeypatch.setattr(_portability, "refuse_in_files", checked)


def _exported_texts(store, verb) -> list[str]:
    exported = getattr(store.maintenance, verb)(*(() if verb == "export_all" else ("one",)))
    return [message.content for message in (exported[0] if verb == "export_all" else exported).messages]


def _door(home):
    return persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False)


@pytest.mark.parametrize("verb", ["export_session", "export_session_lineage", "export_all"])
def test_an_export_on_its_own_reader_refuses_a_session_that_is_folded_meanwhile(verb, no_pooled_reader, home, monkeypatch):
    """The reads are from before the fold, and so is the look: it names the session. Read again, it is whole."""
    folded = []
    _before_each_check(monkeypatch, lambda: folded or folded.append(_door(home).fold_session("one").status))
    with pytest.raises(SessionFileRefused, match="hermes sessions fold one"):
        _exported_texts(no_pooled_reader, verb)
    assert folded == ["folded"]
    assert _exported_texts(no_pooled_reader, verb) == mac.ALL


@pytest.mark.parametrize("verb", ["export_session", "export_session_lineage", "export_all"])
def test_an_export_on_its_own_reader_holds_all_there_was_when_the_session_is_heated_meanwhile(
        verb, no_pooled_reader, home, monkeypatch):
    _door(home).fold_session("one")
    heated = []
    _before_each_check(monkeypatch, lambda: heated or heated.append(_door(home).heat_session("one").status))
    assert _exported_texts(no_pooled_reader, verb) == mac.ALL and len(heated) == 1
    with pytest.raises(SessionFileRefused, match="hermes sessions fold one"):
        _exported_texts(no_pooled_reader, verb)


def _turn_elsewhere(home, n: int) -> None:
    with closing(sqlite3.connect(home / "state.db", timeout=10)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('busy', 'user', ?, 9.0, ?)", (f"turn {n}", f"busy{n}"))
        conn.commit()


def test_an_export_on_its_own_reader_reads_once_however_often_another_session_is_written(
        no_pooled_reader, home, monkeypatch):
    _door(home).fold_session("one")
    with closing(sqlite3.connect(home / "state.db", timeout=10)) as conn:
        conn.execute("INSERT INTO sessions (id, source, started_at) VALUES ('busy', 'cli', 1.0)")
        conn.commit()
    checks = []
    _before_each_check(monkeypatch, lambda: (checks.append(1), _turn_elsewhere(home, len(checks))))
    exported = {entry.session.id: entry.messages for entry in no_pooled_reader.maintenance.export_all()}
    assert len(checks) == 1
    assert [message.content for message in exported["one"]] == mac.ALL and exported["busy"] == ()


def _display_texts(store) -> list[str]:
    return [message.content for message in store.maintenance.export_session("one", include_compacted=True).messages]


@pytest.mark.parametrize("reader", ["pooled", "its own"])
def test_an_export_in_one_read_transaction_holds_the_rows_that_have_no_display_slot_yet(reader, home, monkeypatch):
    """An older release's rows get their slots on the first display read; one written beside the open read
    transaction is not seen in it, so the export reads again. It holds what it holds of rows that had their slots."""
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.executemany("INSERT INTO messages (session_id, role, content, timestamp, message_uid, tool_call_id, active, "
                         "compacted) VALUES ('one', ?, ?, 9.0, ?, ?, ?, ?)",
                         [("tool", "the full output", "t", "call", 0, 1), ("tool", "short", "t", "call", 1, 0),
                          ("user", "last", "u", None, 1, 0)])
        conn.commit()
    store, _door_ = _opened(home)
    assert store.messages.ensure_display_index("one")
    slotted = _display_texts(store)
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE messages SET display_order = NULL, display_identity = NULL WHERE role = 'user'")
        conn.commit()
    if reader == "its own":
        monkeypatch.setattr(store.maintenance._store.holder(), "_checkout_read_conn", lambda: None)
    assert _display_texts(store) == slotted == ["before the heat", "the full output", "last"]


def test_the_command_exports_a_prepared_home_while_a_turn_lands_every_20th_of_a_second(command_home, tmp_path, capsys):
    """The rig of card t_30fae02f: 200 sessions, none in a file, and a writer that never rests."""
    home = command_home
    commands._run(capsys, "prepare")
    sessions, rows = [f"s{n}" for n in range(200)], 60
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.executemany("INSERT INTO sessions (id, source, started_at) VALUES (?, 'cli', 1.0)",
                         [(sid,) for sid in [*sessions, "busy"]])
        conn.executemany("INSERT INTO messages (session_id, role, content, timestamp, message_uid) VALUES (?, 'user', ?, 2.0, ?)",
                         [(sid, f"{sid} {n}", f"{sid}.{n}") for sid in sessions for n in range(rows)])
        conn.commit()
    stop, wrote = threading.Event(), threading.Event()

    def write() -> None:
        n = 0
        while not stop.wait(0.05):
            _turn_elsewhere(home, n := n + 1)
            wrote.set()

    (writer := threading.Thread(target=write, daemon=True)).start()
    try:
        assert wrote.wait(30)
        with closing(sqlite3.connect(home / "state.db")) as conn:
            began = {row[0] for row in conn.execute("SELECT message_uid FROM messages WHERE message_uid IS NOT NULL")}
        args = commands._parsed("export", str(tmp_path / "all.jsonl"))
        code = commands.cmd_sessions(args)
    finally:
        stop.set()
        writer.join(30)
    assert not code, capsys.readouterr().out
    lines = [json.loads(line) for line in (tmp_path / "all.jsonl").read_text(encoding="utf-8").splitlines()]
    held = {session["id"]: [message["content"] for message in session["messages"]] for session in lines}
    assert all(held[sid] == [f"{sid} {n}" for n in range(rows)] for sid in sessions)
    assert len(began) >= len(sessions) * rows + 1 and sum(map(len, held.values())) >= len(began)
    assert held["busy"] == [f"turn {n + 1}" for n in range(len(held["busy"]))]


def test_an_export_of_a_store_that_was_never_prepared_holds_no_read_transaction(tmp_path, monkeypatch):
    home = tmp_path / "plain"
    home.mkdir()
    with persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home)) as store:
        commands.seed_session(store, "one", "cli")
        commands.seed_messages(store, "one", {"role": "user", "content": "hello"})
    persistence_assembly.close_all_stores()
    with persistence_assembly.open_persistence_reader(home / "state.db") as store:
        holder = store.maintenance._store.holder()
        for opens in ("transcript_read_snapshot", "_connect_read_only"):
            monkeypatch.setattr(holder, opens, lambda *_a, **_kw: pytest.fail("the export pinned a reader"))
        for verb in ("export_session", "export_session_lineage", "export_all"):
            assert _exported_texts(store, verb) == ["hello"]
        assert not holder._conn.in_transaction


@pytest.mark.parametrize("verb", ["export_session", "export_session_lineage", "export_all"])
def test_an_export_that_pins_nothing_reads_again_when_the_session_is_folded_meanwhile(verb, unpinned, home, monkeypatch):
    folded = []

    def fold() -> None:
        if not folded:
            scope = persistence_assembly.profile_scope(home=home)
            folded.append(persistence_assembly.open_profile_repair(scope, read_only=False).fold_session("one").status)

    _before_each_check(monkeypatch, fold)
    exported = getattr(unpinned.maintenance, verb)(*(() if verb == "export_all" else ("one",)))
    assert folded == ["folded"]
    messages = exported[0].messages if verb == "export_all" else exported.messages
    assert [message.content for message in messages] == mac.ALL


def test_an_export_that_never_sees_one_generation_is_refused(unpinned, home, monkeypatch):
    persistence_assembly.open_profile_repair(persistence_assembly.profile_scope(home=home), read_only=False).fold_session("one")
    checks = []

    def write() -> None:
        checks.append(1)
        with closing(sqlite3.connect(home / "state.db", timeout=10)) as conn:
            conn.execute("INSERT INTO state_meta (key, value) VALUES (?, '')", (f"test.{len(checks)}",))
            conn.commit()

    _before_each_check(monkeypatch, write)
    with pytest.raises(SessionFileRefused, match="export again") as refused:
        unpinned.maintenance.export_session("one")
    assert refused.value.reason == "changed" and 1 < len(checks) < 20
