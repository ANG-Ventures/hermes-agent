"""What the reviewer of session files found after the last fix had merged (card t_fd5a6b08): a WAL an import spelled
otherwise, a link in a folder that may not be listed, a file set aside as ``.DB``, an export that refused after it had
written, a home an import reserved twice, and an export whose session was folded under it.

Run on a disk that ignores case too (a Mac's, a tmpfs made with ``casefold``): there the spellings open the live files."""
from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from gateway import runtime_ownership
from persistence.core.errors import SessionFileRefused
from persistence.sqlite.admin import session_file, session_move
from persistence.sqlite.admin._base import AdminFile
from persistence.sqlite.housekeeping import _portability
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.hermes_cli import test_session_files_final_mac_read as mac
from tests.hermes_cli import test_session_files_write_in as written_in
from tests.hermes_cli import test_sessions_cmd_files as commands
from tests.hermes_cli.test_session_files_write_in import (  # noqa: F401 -- fixtures, the lab among them
    _heated, _import, _no_real_gateway_service, _opened, _place, _texts, session_files_lab)

home, command_home = written_in.home, commands.home
NOT_ROOT = pytest.mark.skipif(getattr(os, "geteuid", lambda: 1)() == 0, reason="root lists any folder")


def _ignores_case(folder: Path) -> bool:
    (folder / "Probe").touch()
    try:
        return (folder / "pROBE").exists()
    finally:
        (folder / "Probe").unlink()


# 1. an import that spells a live WAL otherwise


def _killed_writer(path: Path, text: str) -> None:
    """Commit ``text`` to ``path`` and leave it in the WAL alone, as a writer that was killed does."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(written_in.INSERT, (text, text))
        conn.commit()
        sides = {side: Path(f"{path}{side}").read_bytes() for side in ("", "-wal")}
    for side, held in sides.items():
        Path(f"{path}{side}").write_bytes(held)


@pytest.mark.parametrize("spelled", ["sessions/{}/one.DB-WAL", "sessions/{}/one.db-WAL", "sessions/{}/one.DB-wal",
                                     "Sessions/{}/ONE.DB-WAL", "sessions/{}/one.db-SHM", "sessions/{}/one.Db-Journal",
                                     "state.db-WAL", "STATE.DB-Wal"])
def test_an_import_writes_no_file_sqlite_keeps_beside_a_database_however_it_is_spelled(spelled, home, tmp_path):
    _heated(home, "in the file")
    _killed_writer(_place(home), "only in the WAL")
    rel = spelled.format(_place(home).parent.name)
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", "persistence:\n  provider: sqlite-sessions\n")
        zf.writestr(rel, b"")
    assert _import(tmp_path / "a.zip") is None
    assert _texts(_place(home)) == ["before the heat", "in the file", "only in the WAL"]
    assert Path(rel).name not in os.listdir((home / rel).parent if (home / rel).parent.is_dir() else home)


# 2. a link in a folder that may not be listed


@pytest.mark.platforms("posix")
@NOT_ROOT
@pytest.mark.parametrize("verb, where", [
    ("purge", "sessions/.trash"), ("release", "sessions/.trash"), ("heat", "shard"), ("release", "shard"),
    ("heat", "file"), ("release", "file")])
def test_a_link_is_found_in_a_folder_that_may_not_be_listed(verb, where, command_home, tmp_path, capsys):
    home = command_home
    commands._run(capsys, "prepare")
    for session_id in ("a", "b"):
        assert commands._run(capsys, "heat", session_id=session_id)[0] == 0
    assert commands._run(capsys, "fold", session_id="b")[0] == 0
    mac._sweep(home)  # a file in .trash that a purge deletes
    persistence_assembly.close_all_stores()
    about = "a" if verb == "release" else "c"
    place, outside = session_file.path_for(home, about), tmp_path / "outside"
    if where == "file":
        linked, unlisted = place, place.parent
        if verb == "heat":
            shutil.copy(session_file.path_for(home, "a"), place)
        outside.mkdir()
        shutil.move(place, outside / place.name)
        place.symlink_to(outside / place.name)
        before = mac._files_in(outside)
    else:
        linked, unlisted = place.parent if where == "shard" else home / where, home / "sessions"
        before = mac._linked(linked, outside)
    states = commands._states(home)
    unlisted.chmod(0o311)
    try:
        how = {"heat": {"session_id": "c"}, "purge": {"dry_run": False},
               "release": {"session_id": "a", "discard_file": True, "accept_loss": True}}[verb]
        code, out = commands._run(capsys, verb, **how)
        cleaned = session_move.trash_removed(AdminFile(home / "state.db", read_only=False), ["a", "c"])
    finally:
        unlisted.chmod(0o700)
    assert code == 1 and f"{linked} is a symbolic link" in out[-1]
    assert mac._files_in(outside) == before and commands._states(home) == states and linked.is_symlink()
    assert cleaned == 0


@pytest.mark.platforms("posix")
@NOT_ROOT
def test_a_purge_takes_no_other_homes_file_for_the_live_one(command_home, tmp_path, capsys):
    """The live file is a link to an equal file elsewhere, in a shard that may not be listed: what it holds is no reason
    to delete the last copy this home has."""
    home = command_home
    commands._run(capsys, "prepare")
    assert commands._run(capsys, "heat", session_id="a")[0] == 0
    place = session_file.path_for(home, "a")
    with closing(sqlite3.connect(place)) as conn:
        conn.execute("INSERT INTO messages (session_id, role, content, timestamp, message_uid) "
                     "VALUES ('a', 'user', 'only in the file', 9.0, 'u1')")
        conn.commit()
    kept = home / "sessions" / ".trash" / "a.db.1234567890123456789.replaced"
    written_in._copy(place, kept)
    shutil.move(place, tmp_path / "a.db")
    place.symlink_to(tmp_path / "a.db")
    place.parent.chmod(0o311)
    try:
        code, out = commands._run(capsys, "purge", dry_run=False)
    finally:
        place.parent.chmod(0o700)
    assert kept.exists() and code == 1 and f"{place} is a symbolic link" in out[-1]


# 3. a session's file an archive spells ``.DB``


def test_a_file_the_archive_spells_in_capitals_is_set_aside_once_and_can_be_restored(home, tmp_path, capsys):
    _heated(home, "in the file")
    other = tmp_path / "other"
    other.mkdir()
    shutil.copy(home / "config.yaml", other / "config.yaml")
    _opened(other)
    persistence_assembly.close_all_stores()
    written_in._copy(_place(home), tmp_path / "member.db")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", "persistence:\n  provider: sqlite-sessions\n")
        written_in._copy(other / "state.db", tmp_path / "state.db")
        zf.write(tmp_path / "state.db", "state.db")
        zf.write(tmp_path / "member.db", f"sessions/{_place(home).parent.name}/one.DB")
    shutil.rmtree(home / "sessions")
    (home / "state.db").unlink()
    for _again in range(3):
        assert _import(tmp_path / "a.zip") is None
        (kept,) = mac._aside(home)
        assert kept in capsys.readouterr().out  # each run says where it is
    assert kept.startswith("one.db.")
    _store, door = _opened(home)
    assert [(path.name, session_id) for path, session_id in door.carried_session_files()] == [(kept, "one")]
    assert door.restore_session_file(str(home / "sessions" / ".trash" / kept)).messages == 2
    persistence_assembly.close_all_stores()
    assert _texts(home / "state.db") == mac.ALL


# 4. an export that reads a session it was not asked for


def _lineage(home) -> None:
    """``plain`` ended first; ``tip`` goes on from ``one``, which was compressed and is in a file of its own."""
    store, _door = _opened(home)
    for session_id, fields in (("plain", {}), ("tip", {"parent_session_id": "one"})):
        seed_session(store, session_id, "telegram", **fields)
        seed_messages(store, session_id, {"role": "user", "content": f"said in {session_id}"})
    persistence_assembly.close_all_stores()
    with closing(sqlite3.connect(home / "state.db")) as conn:
        for at, (session_id, why) in enumerate([("one", "compression"), ("plain", "done"), ("tip", "done")]):
            conn.execute("UPDATE sessions SET started_at = ?1, ended_at = ?1, last_activity_at = ?1, "
                         "effective_last_active = ?1, end_reason = ?2 WHERE id = ?3", (10.0 + at, why, session_id))
            conn.execute("UPDATE messages SET timestamp = ? WHERE session_id = ?", (10.0 + at, session_id))
        conn.commit()


@pytest.mark.parametrize("force", [False, True])
def test_a_bulk_export_refuses_a_heated_ancestor_before_it_writes_anything(force, home, tmp_path, capsys):
    _lineage(home)
    out, how = tmp_path / "out", ("--format", "md", "--lineage", "logical", "--end-reason", "done")
    if force:
        assert not mac._export(home, capsys, str(out), *how)[0]
        for path in out.rglob("*.md"):
            path.write_text("from before", encoding="utf-8")
        how = (*how, "--force")
    before = mac._files_in(out)
    assert len(before) == (3 if force else 0)  # two sessions and the manifest
    _heated(home, "in the file")
    code, said = mac._export(home, capsys, str(out), *how)
    assert code == 1 and "`hermes sessions fold one`" in said
    assert mac._files_in(out) == before
    _opened(home)[1].fold_session("one")
    code, said = mac._export(home, capsys, str(out), *how)
    assert not code and "Exported 2 session(s)" in said
    assert "in the file" in "".join(path.read_text(encoding="utf-8") for path in out.rglob("*.md"))


def test_an_export_to_delete_refuses_a_heated_delegate_before_it_writes_anything(home, tmp_path, capsys):
    store, _door = _opened(home)
    seed_session(store, "parent", "telegram")
    seed_messages(store, "parent", {"role": "user", "content": "said in the parent"})
    persistence_assembly.close_all_stores()
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("UPDATE sessions SET parent_session_id = 'parent', model_config = '{\"_delegate_from\": \"parent\"}' "
                     "WHERE id = 'one'")
        conn.commit()
    _heated(home, "in the file")
    code, said = mac._export(home, capsys, str(tmp_path / "out"), "--format", "md", "--session-id", "parent",
                             "--delete-after-verified", "--yes")
    assert code == 1 and "`hermes sessions fold one`" in said
    assert mac._files_in(tmp_path / "out") == {} and set(commands._states(home)) == {"one", "parent"}


# 5. one home under two spellings


@pytest.fixture
def two_spellings(home, monkeypatch) -> Path:
    """``profiles/lab`` that ``Profiles/lab`` opens too. A disk that keeps the two apart gets a link for it, and
    ``canonical_home`` keeps the spelling it was given, as ``resolve()`` does where the disk ignores case."""
    (home / "profiles" / "lab").mkdir(parents=True)
    if not _ignores_case(home):
        (home / "Profiles").symlink_to(home / "profiles")
        monkeypatch.setattr(runtime_ownership, "canonical_home", lambda path: Path(os.path.abspath(path)))
    return home


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("made", [True, False], ids=["there", "made by the import"])
def test_an_import_reserves_a_home_it_spells_two_ways_once(made, two_spellings, tmp_path, capsys):
    home = two_spellings
    if not made:
        (home / "profiles" / "lab").rmdir()
    _opened(home)
    persistence_assembly.close_all_stores()
    written_in._copy(home / "state.db", tmp_path / "state.db")
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as zf:
        zf.writestr("config.yaml", "persistence:\n  provider: sqlite-sessions\n")
        zf.writestr("profiles/lab/config.yaml", "model: lower\n")
        zf.writestr("Profiles/lab/SOUL.md", "upper")
        zf.write(tmp_path / "state.db", "Profiles/lab/state.db")  # reserved again, inside, when it is put in
    assert _import(tmp_path / "a.zip") is None, capsys.readouterr().out
    lab = home / "profiles" / "lab"
    assert (lab / "config.yaml").read_text(encoding="utf-8") == "model: lower\n"
    assert (lab / "SOUL.md").read_text(encoding="utf-8") == "upper" and _texts(lab / "state.db") == ["before the heat"]


@pytest.mark.platforms("posix")
def test_a_second_spelling_is_held_with_the_first_and_still_refused_to_anyone_else(two_spellings):
    lower, upper = two_spellings / "profiles" / "lab", two_spellings / "Profiles" / "lab"
    owner, other = runtime_ownership.ProfileOwnership(), runtime_ownership.ProfileOwnership()
    owner.reserve([lower, upper])
    try:
        assert len(owner.homes) == 1 and owner.owns(lower) and owner.owns(upper)
        assert runtime_ownership.held_by_this_process(lower) and runtime_ownership.held_by_this_process(upper)
        for spelled in (lower, upper):
            with pytest.raises(runtime_ownership.OwnershipConflict):
                other.reserve([spelled])
    finally:
        owner.close()
    other.reserve([upper])
    other.close()


@pytest.mark.platforms("posix")
def test_a_folder_put_in_the_place_of_a_held_home_is_not_held_under_its_second_spelling(two_spellings):
    lower, upper = two_spellings / "profiles" / "lab", two_spellings / "Profiles" / "lab"
    owner, other = runtime_ownership.ProfileOwnership(), runtime_ownership.ProfileOwnership()
    owner.reserve([lower])
    try:
        lower.rename(lower.with_name("aside"))
        other.reserve([upper])
        assert not owner.owns(upper)
        with pytest.raises(runtime_ownership.OwnershipConflict):
            owner.reserve([upper])
    finally:
        owner.close()
        other.close()


def test_two_folders_that_differ_in_case_only_stay_two_homes(tmp_path):
    if _ignores_case(tmp_path):
        pytest.skip("this disk has one folder for both names")
    homes = [tmp_path / "profiles" / "lab", tmp_path / "Profiles" / "lab"]
    owner = runtime_ownership.ProfileOwnership()
    owner.reserve(homes)
    try:
        assert len(owner.homes) == 2 and all((path / "gateway.lock").exists() for path in homes)
    finally:
        owner.close()


# 6. a fold that commits while an export reads


@pytest.mark.parametrize("verb", ["export_session", "export_session_lineage", "export_all"])
def test_an_export_refuses_a_session_that_is_folded_while_it_reads(verb, home, monkeypatch):
    _heated(home, "in the file")
    store, _door = _opened(home)
    real, folded = _portability.refuse_in_files, []

    def fold() -> None:
        scope = persistence_assembly.profile_scope(home=home)
        folded.append(persistence_assembly.open_profile_repair(scope, read_only=False).fold_session("one").status)

    def after_a_fold(holder, session_ids):
        if not folded:
            (thread := threading.Thread(target=fold)).start()
            thread.join()
        real(holder, session_ids)

    monkeypatch.setattr(_portability, "refuse_in_files", after_a_fold)
    args = () if verb == "export_all" else ("one",)
    with pytest.raises(SessionFileRefused, match="hermes sessions fold one"):
        getattr(store.maintenance, verb)(*args)
    assert folded == ["folded"]
    exported = getattr(store.maintenance, verb)(*args)  # read again, it is whole
    messages = exported[0].messages if verb == "export_all" else exported.messages
    assert [message.content for message in messages] == mac.ALL
