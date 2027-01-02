"""What the last reader of session files found on a Mac (card t_42016ab3): an import that spelled a live session file
otherwise, the verbs that went through a symbolic link out of the home, an export that left the turns of a file out, and
what a repeated import or restore added to ``sessions/.trash``."""
from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import time
import zipfile
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

import persistence_assembly
from hermes_cli import backup_restore, backup_session_files
from hermes_cli.backup import create_quick_snapshot, restore_quick_snapshot
from hermes_cli.console_engine import HermesConsoleEngine
from hermes_cli.session_export import load_save_snapshot
from hermes_cli.sessions_cmd import cmd_sessions
from hermes_cli.sqlite_safe_read import same_content
from persistence.core.errors import SessionFileRefused
from persistence.sqlite.admin import session_file, session_move
from persistence.sqlite.admin._base import AdminFile
from tests.hermes_cli import test_backup_session_files as copied_out
from tests.hermes_cli import test_session_files_last_findings as last
from tests.hermes_cli import test_session_files_write_in as written_in
from tests.hermes_cli import test_sessions_cmd_files as commands
from tests.hermes_cli.test_session_files_moved_mid_run import _folded_and_swept
from tests.hermes_cli.test_session_files_write_in import (  # noqa: F401 -- fixtures, the lab among them
    _heated, _import, _no_real_gateway_service, _opened, _place, _texts, _written, session_files_lab)

home, command_home, snapshot_home = written_in.home, commands.home, copied_out.home
ALL = ["before the heat", "in the file"]


def _aside(home) -> list[str]:
    """The files of ``sessions/.trash``, without what SQLite keeps beside one."""
    return sorted(path.name for path in (home / "sessions" / ".trash").iterdir()
                  if not path.name.endswith(("-wal", "-shm", "-journal")))


# 1. an import that spells the place of a live session file otherwise


@pytest.mark.parametrize("rel", ["sessions/76/one.db", "Sessions/76/one.db", "SESSIONS/a1/one.db", "sessions/A1/one.db",
                                 "sessions/76/one.DB", "sessions/76/ONE.Db"])
def test_a_session_files_place_is_known_in_any_case(rel):
    assert backup_restore.is_session_file(rel) and backup_restore.session_file_place(Path(rel).parts)
    assert backup_restore.session_file_place(("Profiles", "named", *Path(rel).parts))
    assert not backup_restore.session_file_place(("other", "named", *Path(rel).parts))


def _opens_as(home, rel: str) -> None:
    """Have ``rel`` open the live file it spells otherwise, as a disk that ignores case does. On any other disk a link
    beside ``sessions/`` or a second name of the file stands in for that."""
    folder, shard, name = Path(rel).parts
    if not (home / folder).exists():
        (home / folder).symlink_to(home / "sessions")
    if not (home / rel).exists():
        os.link(_place(home), home / folder / shard / name)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("what", ["an older copy", "another program's database"])
@pytest.mark.parametrize("spelled", ["Sessions/{}/one.db", "SESSIONS/{}/one.db", "sessions/{}/one.DB", "sessions/{}/ONE.DB"])
def test_an_import_never_writes_over_a_live_session_file_it_spells_otherwise(spelled, what, home, tmp_path, capsys):
    _heated(home, "in the archive")
    member = tmp_path / "member.db"
    if what == "an older copy":
        written_in._copy(_place(home), member)
    else:
        with closing(sqlite3.connect(member)) as conn:
            conn.execute("CREATE TABLE notes (text)")
            conn.commit()
    _written(home, "only in the file")
    with closing(sqlite3.connect(_place(home))) as conn:  # the last connection of the home: no WAL is left
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    rel = spelled.format(_place(home).parent.name)
    _opens_as(home, rel)
    archive = tmp_path / "other spelling.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("config.yaml", "persistence:\n  provider: sqlite-sessions\n")
        zf.write(member, rel)
    code = _import(archive)
    with closing(sqlite3.connect(_place(home))) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "messages" in tables and _texts(_place(home)) == ["before the heat", "in the archive", "only in the file"]
    assert code == 1  # one member was not put in its place, and that is said
    assert "one.db" in capsys.readouterr().out.lower()


def test_an_import_puts_nothing_at_the_place_of_a_named_file_that_is_gone_however_it_is_spelled(home, tmp_path):
    _heated(home, "in the file")
    other, rel = tmp_path / "other.db", f"sessions/{_place(home).parent.name}/ONE.DB"
    with closing(sqlite3.connect(other)) as conn:
        conn.execute("CREATE TABLE notes (text)")
        conn.commit()
    _place(home).rename(tmp_path / "moved by hand.db")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", "persistence:\n  provider: sqlite-sessions\n")
        zf.write(other, rel)
    assert _import(tmp_path / "a.zip") == 1
    assert not (home / rel).exists()


# 2. a verb that would go through a link out of the home


def _linked(place: Path, outside: Path) -> dict[str, bytes]:
    """Move ``place`` out of the home and leave a link to it; what is outside now."""
    shutil.move(place, outside)
    place.symlink_to(outside)
    return _files_in(outside)


def _files_in(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*")
            if path.is_file() and not path.name.endswith("-shm")}


def _shard(home, session_id: str) -> str:
    return session_file.path_for(home, session_id).parent.relative_to(home).as_posix()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("verb, where", [
    ("heat", "sessions"), ("heat", "shard"), ("heat", "sessions/.trash"), ("release", "sessions/.trash"), ("release", "shard"),
    ("purge", "sessions"), ("purge", "sessions/.trash"), ("purge --dry-run", "sessions/.trash")])
def test_a_verb_writes_and_deletes_nothing_through_a_link(verb, where, command_home, tmp_path, capsys):
    home = command_home
    commands._run(capsys, "prepare")
    for session_id in ("a", "b"):
        assert commands._run(capsys, "heat", session_id=session_id)[0] == 0
    assert commands._run(capsys, "fold", session_id="b")[0] == 0
    _sweep(home)  # a file in .trash that a purge deletes
    persistence_assembly.close_all_stores()
    linked = _shard(home, "a" if verb == "release" else "c") if where == "shard" else where
    before = _linked(home / linked, tmp_path / "outside")
    states = commands._states(home)
    how = {"heat": {"session_id": "c"}, "release": {"session_id": "a", "discard_file": True, "accept_loss": True},
           "purge": {"dry_run": False}, "purge --dry-run": {"dry_run": True}}[verb]
    code, out = commands._run(capsys, verb.split()[0], **how)
    assert code == 1 and "is a symbolic link" in out[-1] and str(home / linked) in out[-1]
    assert _files_in(tmp_path / "outside") == before and commands._states(home) == states


def _sweep(home) -> dict[str, int]:
    return session_move.sweep(AdminFile(home / "state.db", read_only=False),
                              now=time.time() + session_file.TRASH_KEEP_S + 60)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("where", ["sessions", "sessions/.trash", "shard", "shard in capitals"])
def test_the_sweep_and_the_cleanup_after_a_delete_move_nothing_through_a_link(where, home, tmp_path):
    _heated(home, "in the file")
    _opened(home)[1].fold_session("one")  # a file the sweep moves
    persistence_assembly.close_all_stores()
    shard = home / _shard(home, "one")
    if where == "shard in capitals":  # a Mac opens it as the shard; the link is found by its name on any disk
        outside, before = tmp_path / "outside", {}
        outside.mkdir()
        free = next(path for path in sorted((home / "sessions").glob("[a-f][a-f]")) if path != shard)
        free.rmdir()
        free.with_name(free.name.upper()).symlink_to(outside)
    else:
        outside = tmp_path / "outside"
        before = _linked(shard if where == "shard" else home / where, outside)
    with pytest.raises(SessionFileRefused, match="symbolic link"):
        _sweep(home)
    assert session_move.trash_removed(AdminFile(home / "state.db", read_only=False), ["one"]) == 0
    assert _files_in(outside) == before and _place(home).exists()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("where", ["shard", "sessions/.trash", "file"])
def test_a_heat_makes_nothing_where_a_broken_link_leads(where, home, tmp_path):
    """A link to nothing is not refused as a link (the sweep and the other sessions go on); nothing goes through it."""
    place = {"shard": _place(home).parent, "file": _place(home)}.get(where, home / where)
    if where != "file":
        shutil.rmtree(place)
    place.symlink_to(tmp_path / "unmounted")
    needed = where != "sessions/.trash"  # a heat puts nothing there
    with pytest.raises((SessionFileRefused, OSError)) if needed else nullcontext():
        _opened(home)[1].heat_session("one")
    assert not (tmp_path / "unmounted").exists() and place.is_symlink()
    assert _opened(home)[1].sessions_in_files() == ([] if needed else ["one"])
    assert _texts(home / "state.db") == ["before the heat"]


@pytest.mark.platforms("posix")
def test_a_fold_is_the_way_back_from_a_linked_shard(home, tmp_path):
    _heated(home, "in the file")
    _linked(home / _shard(home, "one"), tmp_path / "outside")
    assert _opened(home)[1].fold_session("one").status == "folded"
    persistence_assembly.close_all_stores()
    assert _texts(home / "state.db") == ALL


# 3. an export of a session that is in a file


def _export(home, capsys, *argv) -> tuple[int | None, str]:
    persistence_assembly.close_all_stores()
    code = cmd_sessions(commands._parsed("export", *argv))
    persistence_assembly.close_all_stores()
    return code, capsys.readouterr().out


EXPORTS = {
    "md": ("--format", "md", "--session-id", "one"), "md lineage": ("--format", "md", "--session-id", "one", "--lineage", "logical"),
    "md bulk": ("--format", "md", "--source", "telegram"), "qmd": ("--format", "qmd", "--session-id", "one"),
    "jsonl": ("--session-id", "one"), "jsonl bulk": ("--source", "telegram"), "jsonl bare": (),
    "html": ("--format", "html", "--session-id", "one"), "only": ("--only", "user-prompts", "--session-id", "one"),
    "trace": ("--format", "trace", "--session-id", "one"), "trace latest": ("--format", "trace"),
    "delete": ("--format", "md", "--session-id", "one", "--delete-after-verified", "--yes")}


@pytest.mark.parametrize("how", EXPORTS)
def test_an_export_of_a_session_in_a_file_is_refused_until_it_is_folded(how, home, tmp_path, capsys):
    _heated(home, "in the file")
    with closing(sqlite3.connect(home / "state.db")) as conn:  # a bulk export takes ended sessions
        conn.execute("UPDATE sessions SET ended_at = 2.0, end_reason = 'done'")
        conn.commit()
    out = tmp_path / "exported"
    out.mkdir()
    target = str(out) if how.startswith(("md", "qmd", "delete")) else str(out / "export.txt")
    code, said = _export(home, capsys, target, *EXPORTS[how])
    assert code == 1 and "`hermes sessions fold one`" in said and "one" in said
    assert list(out.rglob("*")) == [] and _texts(_place(home)) == ALL
    assert _opened(home)[1].sessions_in_files() == ["one"]

    _opened(home)[1].fold_session("one")
    code, said = _export(home, capsys, target, *EXPORTS[how])
    assert not code, said
    assert "in the file" in "".join(path.read_text(encoding="utf-8") for path in out.rglob("*") if path.is_file())


def test_a_session_heated_between_the_verified_export_and_its_delete_is_not_deleted(home, tmp_path, capsys, monkeypatch):
    from hermes_cli import session_export_md

    verify = session_export_md.verify_export_file

    def heated_meanwhile(*args):
        _opened(home)[1].heat_session("one")
        with closing(sqlite3.connect(_place(home))) as conn:
            conn.execute(written_in.INSERT, ("in the file", "u"))
            conn.commit()
        return verify(*args)

    monkeypatch.setattr(session_export_md, "verify_export_file", heated_meanwhile)
    code, said = _export(home, capsys, str(tmp_path / "out"), *EXPORTS["delete"])
    assert code == 1 and "was not deleted" in said
    # The delete folds the session first, and then finds more in it than was exported.
    assert _texts(home / "state.db") == ALL and _opened(home)[1].sessions_in_files() == []


def test_the_consoles_export_says_why_it_refuses(home):
    _heated(home, "in the file")
    result = HermesConsoleEngine().execute("sessions export - --session-id one", confirmed=True)
    assert result.status == "error" and "hermes sessions fold one" in result.output


def test_the_dashboards_export_refuses_a_session_in_a_file(home):
    pytest.importorskip("fastapi")
    from starlette.testclient import TestClient
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    _heated(home, "in the file")
    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    refused = client.get("/api/sessions/one/export")
    assert refused.status_code == 409 and "hermes sessions fold one" in refused.json()["detail"]
    _opened(home)[1].fold_session("one")
    persistence_assembly.close_all_stores()
    assert [row["content"] for row in client.get("/api/sessions/one/export").json()["messages"]] == ALL


@pytest.mark.parametrize("fmt", ["json", "md", "html"])
def test_a_save_of_a_session_in_a_file_is_refused(fmt, home):
    """Every ``/save`` reads through this one helper; each of its callers names the refusal."""
    _heated(home, "in the file")
    store, _door = _opened(home)
    with pytest.raises(SessionFileRefused, match="hermes sessions fold one"):
        load_save_snapshot(store, "one", fmt, persistence=store)


def test_the_terminals_save_says_why_and_writes_nothing(home, capsys, monkeypatch):
    import hermes_cli.gateway_tools_notify as notify
    from hermes_cli.cli_session_mixin import CLISessionMixin

    _heated(home, "in the file")
    store, _door = _opened(home)
    monkeypatch.setattr(notify, "gateway_store", lambda _cli: None)
    cli = SimpleNamespace(_session_db=SimpleNamespace(persistence=store), session_id="one",
                          conversation_history=[{"role": "user", "content": "before the heat"}])
    CLISessionMixin.save_conversation(cli, "/save json")
    assert "hermes sessions fold one" in capsys.readouterr().out
    assert not list((home / "sessions").glob("saved/*"))


# 4. a preview


@pytest.mark.parametrize("preview", ["release", "purge"])
def test_a_preview_adds_no_index_that_is_missing(preview, command_home, capsys):
    commands._back_to_sqlite(command_home, capsys)
    with closing(sqlite3.connect(command_home / "state.db")) as conn:
        (index,) = conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL "
                                "AND tbl_name = 'messages' ORDER BY name LIMIT 1").fetchone()
        conn.execute(f"DROP INDEX {index}")
        conn.commit()
    before = last._schema(command_home / "state.db")
    code, out = (commands._run(capsys, "release", session_id="a", discard_file=True) if preview == "release"
                 else commands._run(capsys, "purge", dry_run=True))
    assert code == (1 if preview == "release" else 0), out
    assert last._schema(command_home / "state.db") == before


# 5. and 7. the look in sessions/.trash before an import writes


def _trash_archive(home, tmp_path, count: int) -> Path:
    """An archive of ``count`` files of ``.trash`` whose names are taken in the home by other files."""
    trash = home / "sessions" / ".trash"
    with zipfile.ZipFile(tmp_path / "many.zip", "w") as zf:
        zf.writestr("config.yaml", "model: test\n")
        for index in range(count):
            name = f"s{index}.db.{1_700_000_000_000_000_000 + index}"
            (trash / name).write_bytes(b"live %d" % index)
            zf.writestr(f"sessions/.trash/{name}", b"archived %d" % index)
        zf.writestr("zz-last.txt", "the last member")
    return tmp_path / "many.zip"


def test_an_import_lists_the_trash_once(home, tmp_path, monkeypatch):
    archive, trash, listed = _trash_archive(home, tmp_path, 20), home / "sessions" / ".trash", []
    for call in ("listdir", "scandir"):
        real = getattr(os, call)
        monkeypatch.setattr(os, call, lambda path=".", real=real: listed.append(Path(path)) or real(path))
    with zipfile.ZipFile(archive) as zf:
        assert len(list(backup_session_files.not_in_trash_yet(zf, zf.namelist(), "", home))) == 22
    assert listed.count(trash) == 1


@pytest.mark.platforms("posix")
@pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root lists any folder")
def test_an_import_goes_on_when_the_trash_cannot_be_listed(home, tmp_path, capsys):
    archive, trash = _trash_archive(home, tmp_path, 3), home / "sessions" / ".trash"
    trash.chmod(0o300)
    try:
        assert _import(archive) is None
    finally:
        trash.chmod(0o700)
    assert (home / "zz-last.txt").exists() and capsys.readouterr().out.count("cannot be listed") == 1
    held = {path.read_bytes() for path in trash.iterdir()}
    assert held >= {b"%s %d" % (whose, index) for whose in (b"live", b"archived") for index in range(3)}


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("same", [True, False])
def test_an_import_compares_nothing_with_a_file_outside_the_home(same, home, tmp_path, monkeypatch, capsys):
    (home / "config.yaml").write_text("model: test\n", encoding="utf-8")  # a home that keeps no session files
    outside, compared = tmp_path / "outside", []
    outside.mkdir()
    (outside / "note.txt").write_text("private", encoding="utf-8")
    shutil.rmtree(home / "sessions" / ".trash")
    (home / "sessions" / ".trash").symlink_to(outside)
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", "model: test\n")
        zf.writestr("sessions/.trash/note.txt", "private" if same else "another")
    monkeypatch.setattr(backup_session_files, "_same_bytes", lambda path, *_args: compared.append(path))
    assert _import(tmp_path / "a.zip") == 1
    said = capsys.readouterr().out
    assert compared == [] and "path traversal blocked" in said and "were not written again" not in said
    assert [path.name for path in outside.iterdir()] == ["note.txt"]


# 6. an import or a restore run again


def test_two_databases_that_differ_in_the_headers_counters_only_hold_the_same():
    def database(at: int = 0, byte: int = 0, magic: bytes = b"SQLite format 3\0") -> io.BytesIO:
        held = bytearray(magic + bytes(8176))
        held[at] ^= byte
        return io.BytesIO(bytes(held))

    for at in (24, 27, 40, 43, 92, 95, 99):
        assert same_content(database(), database(at, 1)) and not same_content(database(magic=b"x" * 16), database(at, 1, b"x" * 16))
    for at in (0, 18, 23, 28, 39, 44, 91, 100, 8000):
        assert not same_content(database(), database(at, 1))
    assert not same_content(io.BytesIO(b"one"), io.BytesIO(b"one more"))


def _with_a_late_turn(home) -> None:
    """A fold's leftover that was written since: ``state.db`` does not name it and lacks its last turn."""
    _heated(home, "in the file")
    _opened(home)[1].fold_session("one")
    _written(home, "late")


def test_the_first_import_and_each_later_one_add_no_copy_and_no_lock_to_the_trash(home, tmp_path, capsys):
    _heated(home, "in the file")
    _folded_and_swept(home)
    persistence_assembly.close_all_stores()
    _complete, archive = copied_out._backup(home, tmp_path)
    archive.close()
    before = _aside(home)
    assert len(before) == 1
    for _again in range(3):
        assert _import(archive.filename) is None
        assert _aside(home) == before
    with closing(sqlite3.connect(home / "sessions" / ".trash" / before[0])) as conn:  # now the archive's goes beside it
        conn.execute("UPDATE messages SET content = 'since the backup' WHERE content = 'in the file'")
        conn.commit()
    assert _import(archive.filename) is None
    assert len(_aside(home)) == 2 and "gateway.lock" not in _aside(home)


def test_an_import_run_again_keeps_one_copy_of_a_file_its_state_db_does_not_name(home, tmp_path, capsys):
    _with_a_late_turn(home)
    _complete, archive = copied_out._backup(home, tmp_path)
    archive.close()
    for _again in range(3):
        assert _import(archive.filename) is None
        (kept,) = _aside(home)
        assert kept in capsys.readouterr().out  # each run says where it is
    assert _texts(home / "sessions" / ".trash" / kept) == [*ALL, "late"]


@pytest.mark.parametrize("moved", [False, True], ids=["in its shard", "moved into .trash meanwhile"])
def test_a_snapshot_restored_again_keeps_one_copy_of_a_file_its_state_db_does_not_name(
        moved, snapshot_home, tmp_path, monkeypatch):
    home = snapshot_home
    _with_a_late_turn(home)
    if moved:
        last._before_the_second_look(monkeypatch, lambda: None)
        look = backup_session_files.SessionFiles.carry

        def moving(self, path):
            if path == _place(home) and path.exists():
                session_file.to_trash(path, suffix=".kept")
            return look(self, path)

        monkeypatch.setattr(backup_session_files.SessionFiles, "carry", moving)
    snapshot = create_quick_snapshot(hermes_home=home)
    listed = json.loads((home / "state-snapshots" / snapshot / "manifest.json").read_text(encoding="utf-8"))["files"]
    assert any(name.startswith("sessions/.trash/" if moved else "sessions/") for name in listed)
    for _again in range(3):
        assert restore_quick_snapshot(snapshot, hermes_home=home) is True
        persistence_assembly.close_all_stores()
        (kept,) = _aside(home)
        assert _texts(home / "sessions" / ".trash" / kept) == [*ALL, "late"]


def test_a_lock_an_earlier_import_left_in_the_trash_is_no_set_aside_file(command_home, capsys):
    commands._run(capsys, "prepare")
    (command_home / "sessions" / ".trash" / "gateway.lock").write_text("{}", encoding="utf-8")
    assert "set aside in sessions/.trash: 0 file(s)" in commands._run(capsys, "status")[1][1]
    assert commands._run(capsys, "purge", dry_run=False)[1][-1].startswith("0 file(s) set aside")
