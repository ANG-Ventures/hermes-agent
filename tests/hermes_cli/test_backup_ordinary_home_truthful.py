"""Backup and restore say what they did on an ORDINARY home: no session file, no lab flag (card t_48c8f47d; four of
the findings an independent reader reproduced on hermes-agent#2277 and at its merge base).

- A new snapshot whose copy of a database fails the integrity check a restore makes does not count toward
  retention: the last restorable snapshot is not rotated out for it.
- A restore refuses, before it changes any file, a snapshot that lacks a file its manifest lists or holds a
  database that restore would refuse.
- A full backup of a home whose ``state.db`` is a symbolic link is incomplete and names the link.
- A profile export whose ``state.db`` is a link out of the profile is refused.

The same four by other doors (Prism on hermes-agent#2402): the cron store's database copy, a live ``state.db``
behind a link at restore, a home that holds nothing but a linked store, the automatic backup's salvage archive.
Second round: a listed file that is a link out of the snapshot or a folder, a damaged database not named ``*.db``.
Third round: the judge of a restore also judges a snapshot when it is made, and rotation counts by its record; an
``auth.json`` is judged by its place; a folder where a file is to be written.
Card t_ad0898ec: a full backup to a path that holds an archive replaces it only with one that is complete and reads
back; a database under any name whose header is damaged is refused at restore, and so is a damaged one at import.
"""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import zipfile
from argparse import Namespace
from contextlib import closing
from pathlib import Path

import pytest

import persistence_assembly
from persistence.sqlite.admin import _backup
from hermes_cli import backup, backup_integrity, profiles
from hermes_cli.backup import (
    _write_full_zip_backup, create_quick_snapshot, restore_quick_snapshot, run_backup, run_import)
from hermes_cli.backup_atomic import manual_backup_destination
from hermes_constants import get_default_hermes_root
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.persistence_sqlite.conftest import profile_home

TURNS = [f"turn {i}" for i in range(20)]


@pytest.fixture
def root(monkeypatch):
    """The root home with its default configuration, holding session ``one``, closed."""
    yield from _seeded(get_default_hermes_root(), monkeypatch)


@pytest.fixture
def profile(monkeypatch):
    """The same in a named profile, the kind ``export_profile`` archives ``state.db`` of."""
    yield from _seeded(profile_home("ordinary"), monkeypatch)


def _seeded(home, monkeypatch):
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text("model: old\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    store = persistence_assembly.open_persistence(persistence_assembly.profile_scope(home=home))
    seed_session(store, "one", "telegram")
    seed_messages(store, "one", *({"role": "user", "content": text} for text in TURNS))
    persistence_assembly.close_all_stores()
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for side in ("-wal", "-shm"):
        (home / f"state.db{side}").unlink(missing_ok=True)
    yield home
    persistence_assembly.close_all_stores()


def _texts(db) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return [row[0] for row in conn.execute("SELECT content FROM messages WHERE session_id = 'one' ORDER BY id")]


def _zero_root_page(db, table: str) -> None:
    """Zero the root page of ``table``. The schema and the runtime epoch stay readable, and the backup API copies
    the page without an error."""
    with closing(sqlite3.connect(db)) as conn:
        (page,) = conn.execute("SELECT rootpage FROM sqlite_schema WHERE name = ?", (table,)).fetchone()
        (size,) = conn.execute("PRAGMA page_size").fetchone()
    with open(db, "r+b") as handle:
        handle.seek((page - 1) * size)
        handle.write(bytes(size))


def _only_a_linked_store(home, store) -> None:
    """``home`` holds nothing but ``state.db``, a link to ``store`` outside it."""
    (home / "state.db").rename(store)
    shutil.rmtree(home)
    home.mkdir()
    (home / "state.db").symlink_to(store)


def _live_edit(home) -> None:
    (home / "config.yaml").write_text("model: live\n", encoding="utf-8")


def test_a_snapshot_whose_copy_a_restore_would_refuse_does_not_rotate_the_last_good_one_out(root, capsys):
    good = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    _zero_root_page(root / "state.db", "messages")
    damaged = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    said = capsys.readouterr().out
    assert (root / "state-snapshots" / good / "state.db").exists()
    assert "state.db" in said and "older snapshots are kept" in said
    assert restore_quick_snapshot(damaged, hermes_home=root) is False
    assert restore_quick_snapshot(good, hermes_home=root) is True
    assert _texts(root / "state.db") == TURNS


def test_a_readable_snapshot_still_rotates_the_one_before_it_out(root):
    first = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    second = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    assert not (root / "state-snapshots" / first).exists()
    assert restore_quick_snapshot(second, hermes_home=root) is True


def test_a_restore_of_a_snapshot_that_lacks_its_listed_state_db_fails_and_changes_nothing(root, capsys):
    snapshot = create_quick_snapshot(hermes_home=root)
    (root / "state-snapshots" / snapshot / "state.db").unlink()
    _live_edit(root)
    assert restore_quick_snapshot(snapshot, hermes_home=root) is False
    assert (root / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    assert "state.db is listed in the snapshot's manifest and is not in the snapshot" in capsys.readouterr().out


@pytest.mark.parametrize("table", ["messages", "sessions"])
def test_a_restore_of_a_snapshot_with_a_damaged_state_db_fails_and_changes_nothing(root, capsys, table):
    snapshot = create_quick_snapshot(hermes_home=root)
    _zero_root_page(root / "state-snapshots" / snapshot / "state.db", table)
    _live_edit(root)
    assert restore_quick_snapshot(snapshot, hermes_home=root) is False
    assert (root / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    assert _texts(root / "state.db") == TURNS
    assert "nothing was restored" in capsys.readouterr().out


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("outside", [False, True])
def test_a_full_backup_of_a_home_whose_state_db_is_a_link_is_incomplete_and_names_the_link(root, tmp_path, capsys, outside):
    store = (tmp_path if outside else root) / "chat-store.db"
    (root / "state.db").rename(store)
    (root / "state.db").symlink_to(store if outside else "chat-store.db")
    out = tmp_path / "out.zip"
    assert run_backup(Namespace(output=str(out), quick=False, label=None, keep=0)) is False
    said = capsys.readouterr().out
    assert "Backup incomplete" in said and "state.db: is a symbolic link" in said
    with zipfile.ZipFile(out) as archive:
        assert "state.db" not in archive.namelist()  # the link is not followed
        assert ("chat-store.db" in archive.namelist()) is not outside


@pytest.mark.platforms("posix")
def test_an_export_of_a_profile_whose_state_db_is_a_link_out_of_it_is_refused(profile, tmp_path):
    (profile / "state.db").rename(tmp_path / "chat-store.db")
    (profile / "state.db").symlink_to(tmp_path / "chat-store.db")
    with pytest.raises(ValueError, match="refusing export: .*state.db is a symbolic link"):
        profiles.export_profile("ordinary", str(tmp_path / "export"))
    assert not list(tmp_path.glob("export*"))


def test_a_snapshot_with_a_damaged_cron_database_copy_does_not_rotate_the_last_good_one_out(root, capsys, monkeypatch):
    from cron import jobs, runtime_state

    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    job = jobs.create_job(prompt="p", schedule="every 5m", name="kept", repeat=100)["id"]
    jobs.mark_job_run(job, True)
    good = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    runtime_state.release_anchor(root / "cron")
    _zero_root_page(root / "cron" / "runtime_state.db", "occurrences")
    capsys.readouterr()
    damaged = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    said = capsys.readouterr().out
    assert (root / "state-snapshots" / good / "cron" / "runtime_state.db").exists()
    assert "runtime_state.db" in said and "older snapshots are kept" in said
    assert restore_quick_snapshot(damaged, hermes_home=root) is False


@pytest.mark.platforms("posix")
def test_a_restore_onto_a_state_db_that_is_a_link_out_of_the_home_fails_and_changes_nothing(root, tmp_path, capsys):
    snapshot = create_quick_snapshot(hermes_home=root)
    (root / "state.db").rename(tmp_path / "chat-store.db")
    (root / "state.db").symlink_to(tmp_path / "chat-store.db")
    _live_edit(root)
    assert restore_quick_snapshot(snapshot, hermes_home=root) is False
    assert (root / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    said = capsys.readouterr().out
    assert "state.db" in said and "symbolic link" in said and "nothing was restored" in said


@pytest.mark.platforms("posix")
def test_a_full_backup_of_a_home_that_holds_only_a_linked_state_db_is_incomplete(root, tmp_path, capsys):
    _only_a_linked_store(root, tmp_path / "chat-store.db")
    assert run_backup(Namespace(output=str(tmp_path / "out.zip"), quick=False, label=None, keep=0)) is False
    said = capsys.readouterr().out
    assert "Backup incomplete" in said and "state.db: is a symbolic link" in said


@pytest.mark.platforms("posix")
def test_an_automatic_backup_keeps_what_it_could_read_of_a_home_with_a_linked_state_db(root, tmp_path):
    _only_a_linked_store(root, tmp_path / "chat-store.db")
    (root / "config.yaml").write_text("model: old\n", encoding="utf-8")
    assert _write_full_zip_backup(tmp_path / "auto.zip", root) is None  # incomplete: not a backup of the conversations
    with zipfile.ZipFile(tmp_path / "auto.incomplete.zip") as archive:
        assert archive.namelist() == ["config.yaml"]


HISTORY = "kanban/boards/work/history.sqlite"  # a database of the home that is not named ``*.db``


def _moves(db) -> list[str]:
    with closing(sqlite3.connect(db)) as conn:
        return [row[0] for row in conn.execute("SELECT what FROM moves ORDER BY id")]


@pytest.fixture
def full(root):
    """``root`` with one file of every kind a snapshot lists: the store, a database under another name, the auth
    store, plain files."""
    (root / HISTORY).parent.mkdir(parents=True)
    with closing(sqlite3.connect(root / HISTORY)) as conn, conn:
        conn.execute("CREATE TABLE moves (id INTEGER PRIMARY KEY, what TEXT)")
        conn.executemany("INSERT INTO moves (what) VALUES (?)", [(f"move {i}",) for i in range(40)])
    (root / "auth.json").write_text('{"providers": {}, "at": "snapshot"}', encoding="utf-8")
    (root / ".env").write_text("AT=snapshot\n", encoding="utf-8")
    return root


def _live_state(home) -> dict:
    """What every listed file of the home holds now."""
    plain = {rel: (home / rel).read_text(encoding="utf-8") for rel in ("config.yaml", ".env") if (home / rel).is_file()}
    auth = home / "auth.json"  # a restore merges it and adds its own fields: what was put in it is the mark
    return {**plain, "auth.json": json.loads(auth.read_text(encoding="utf-8"))["at"] if auth.is_file() else None,
            "state.db": _texts(home / "state.db"),
            HISTORY: _moves(home / HISTORY) if (home / HISTORY).is_file() else None}


def _move_on(home) -> None:
    """Every listed file of the home is changed after the snapshot, so a restore of any of them shows."""
    _live_edit(home)
    for rel, text in (("auth.json", '{"providers": {}, "at": "live"}'), (".env", "AT=live\n")):
        if (home / rel).is_file():
            (home / rel).write_text(text, encoding="utf-8")
    with closing(sqlite3.connect(home / "state.db")) as conn, conn:
        conn.execute("DELETE FROM messages WHERE content = ?", (TURNS[-1],))
    if (home / HISTORY).is_file():
        with closing(sqlite3.connect(home / HISTORY)) as conn, conn:
            conn.execute("INSERT INTO moves (what) VALUES ('live')")


def _refused_whole(home, snapshot, capsys) -> str:
    """The restore of ``snapshot`` fails and no listed file of the home changed; what it printed."""
    _move_on(home)
    before = _live_state(home)
    assert restore_quick_snapshot(snapshot, hermes_home=home) is False
    assert _live_state(home) == before
    said = capsys.readouterr().out
    assert "nothing was restored" in said
    return said


def _absent(copy, tmp_path):
    copy.unlink()


def _a_folder(copy, tmp_path):
    copy.unlink()
    copy.mkdir()


def _a_link_to_nothing(copy, tmp_path):
    copy.unlink()
    copy.symlink_to(tmp_path / "gone")


def _a_link_out_of_the_snapshot(copy, tmp_path):
    copy.rename(tmp_path / "moved")
    copy.symlink_to(tmp_path / "moved")


def _damaged(copy, tmp_path):
    """The content a restore of that kind refuses: a table's root page, an auth store that is not JSON."""
    if copy.name == "auth.json":
        copy.write_text("{invalid-json", encoding="utf-8")
    else:
        _zero_root_page(copy, "moves" if copy.name == "history.sqlite" else "messages")


LISTED = ["state.db", HISTORY, "auth.json", "config.yaml", ".env"]
DAMAGE = [_absent, _a_folder, _a_link_to_nothing, _a_link_out_of_the_snapshot, _damaged]


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("damage", DAMAGE, ids=lambda fn: fn.__name__.strip("_"))
@pytest.mark.parametrize("rel", LISTED)
def test_a_restore_of_a_snapshot_with_one_listed_file_it_cannot_restore_changes_no_file(
        full, tmp_path, capsys, rel, damage):
    if damage is _damaged and rel in ("config.yaml", ".env"):
        pytest.skip("a plain file has no content a restore refuses")
    snapshot = create_quick_snapshot(hermes_home=full)
    damage(full / "state-snapshots" / snapshot / rel, tmp_path)
    assert rel in _refused_whole(full, snapshot, capsys)


def test_a_whole_snapshot_of_every_kind_of_file_is_restored(full):
    snapshot = create_quick_snapshot(hermes_home=full)
    before = _live_state(full)
    _move_on(full)
    assert restore_quick_snapshot(snapshot, hermes_home=full) is True
    assert _live_state(full) == before


@pytest.mark.platforms("posix")
def test_a_snapshot_auth_json_that_is_a_link_to_nothing_does_not_roll_config_back(root, tmp_path, capsys):
    (root / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
    snapshot = create_quick_snapshot(hermes_home=root)
    copy = root / "state-snapshots" / snapshot / "auth.json"
    copy.unlink()
    copy.symlink_to(tmp_path / "gone")
    _live_edit(root)
    assert restore_quick_snapshot(snapshot, hermes_home=root) is False
    assert (root / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    assert "auth.json is listed in the snapshot's manifest and is a link out of the snapshot" in capsys.readouterr().out


def test_a_damaged_database_not_named_db_is_not_a_restore_that_says_done(full, capsys):
    snapshot = create_quick_snapshot(hermes_home=full)
    _zero_root_page(full / "state-snapshots" / snapshot / HISTORY, "moves")
    _live_edit(full)
    assert restore_quick_snapshot(snapshot, hermes_home=full) is False
    assert (full / "config.yaml").read_text(encoding="utf-8") == "model: live\n"
    assert f"the snapshot's {HISTORY} cannot be restored" in capsys.readouterr().out


def test_a_folder_where_the_snapshot_listed_config_does_not_restore_state_db_and_say_done(root, capsys):
    snapshot = create_quick_snapshot(hermes_home=root)
    copy = root / "state-snapshots" / snapshot / "config.yaml"
    copy.unlink()
    copy.mkdir()
    with closing(sqlite3.connect(root / "state.db")) as conn, conn:
        conn.execute("DELETE FROM messages WHERE content = ?", (TURNS[-1],))
    assert restore_quick_snapshot(snapshot, hermes_home=root) is False
    assert _texts(root / "state.db") == TURNS[:-1]
    assert "config.yaml is listed in the snapshot's manifest and is not in the snapshot" in capsys.readouterr().out


@pytest.mark.platforms("posix")
def test_a_restore_onto_a_config_that_is_a_link_out_of_the_home_fails_and_changes_nothing(full, tmp_path, capsys):
    snapshot = create_quick_snapshot(hermes_home=full)
    (full / "config.yaml").rename(tmp_path / "dotfiles-config.yaml")
    (full / "config.yaml").symlink_to(tmp_path / "dotfiles-config.yaml")
    said = _refused_whole(full, snapshot, capsys)
    assert "config.yaml is a symbolic link to" in said


def _snapshots(home) -> set[str]:
    return {snap.name for snap in (home / "state-snapshots").iterdir()}


def test_a_snapshot_with_an_auth_store_a_restore_refuses_does_not_rotate_the_last_good_one_out(root, capsys):
    (root / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
    good = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    (root / "auth.json").write_text("{invalid-json", encoding="utf-8")
    bad = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    said = capsys.readouterr().out
    assert _snapshots(root) == {good, bad}
    assert "the snapshot's auth.json cannot be restored" in said and "older ones are kept" in said
    assert restore_quick_snapshot(bad, hermes_home=root) is False
    assert restore_quick_snapshot(good, hermes_home=root) is True


def test_a_failed_snapshot_does_not_take_the_slot_of_a_usable_one_at_a_later_rotation(root):
    healthy = create_quick_snapshot(label="pre-update", hermes_home=root, keep=2)
    _zero_root_page(root / "state.db", "messages")
    damaged = create_quick_snapshot(label="pre-update", hermes_home=root, keep=2)
    (root / "state.db").rename(root / "state.db.aside")
    config_only = create_quick_snapshot(label="pre-update", hermes_home=root, keep=2)
    assert _snapshots(root) == {healthy, damaged, config_only}
    assert _texts(root / "state-snapshots" / healthy / "state.db") == TURNS


def test_snapshots_no_restore_takes_are_kept_two_deep_and_the_last_good_one_outlives_them(root):
    (root / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
    good = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    (root / "auth.json").write_text("{invalid-json", encoding="utf-8")
    bad = [create_quick_snapshot(label="pre-update", hermes_home=root, keep=1) for _ in range(4)]
    assert _snapshots(root) == {good, *bad[-2:]}
    (root / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
    again = create_quick_snapshot(label="pre-update", hermes_home=root, keep=1)
    assert _snapshots(root) == {again, *bad[-2:]}  # a good one took the good one's slot, and only that


def test_a_snapshot_from_before_the_record_is_judged_when_an_update_rotates(root):
    (root / "auth.json").write_text('{"providers": {}}', encoding="utf-8")
    good = create_quick_snapshot(label="pre-update", hermes_home=root, keep=2)
    old = create_quick_snapshot(label="pre-update", hermes_home=root, keep=2)
    manifest = root / "state-snapshots" / old / "manifest.json"
    meta = json.loads(manifest.read_text(encoding="utf-8"))
    del meta["unrestorable"]  # as a version before the record wrote it, of a home whose auth.json no restore takes
    manifest.write_text(json.dumps(meta), encoding="utf-8")
    (root / "state-snapshots" / old / "auth.json").write_text("{invalid-json", encoding="utf-8")
    new = create_quick_snapshot(label="pre-update", hermes_home=root, keep=2)
    assert _snapshots(root) == {good, old, new}


def test_a_database_where_the_snapshot_listed_auth_json_is_refused_whole(full, capsys):
    snapshot = create_quick_snapshot(hermes_home=full)
    copy = full / "state-snapshots" / snapshot / "auth.json"
    copy.unlink()
    shutil.copyfile(full / HISTORY, copy)
    assert "the snapshot's auth.json cannot be restored" in _refused_whole(full, snapshot, capsys)


def _folder(place):
    place.unlink()
    place.mkdir()
    (place / place.name).write_text("inside", encoding="utf-8")  # where a copy "onto" the folder would land


def _pipe(place):
    place.unlink()
    os.mkfifo(place)


def _under_a_file(place):
    shutil.rmtree(place.parent)
    place.parent.write_text("not a folder", encoding="utf-8")


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("stands", [_folder, _pipe, _under_a_file], ids=lambda fn: fn.__name__.strip("_"))
@pytest.mark.parametrize("rel", LISTED)
def test_a_restore_onto_a_place_that_holds_no_regular_file_changes_no_file(full, capsys, rel, stands):
    if stands is _under_a_file and rel != HISTORY:
        pytest.skip("only a file in a folder of the home has a parent that can be a file")
    if stands is _pipe and rel == "config.yaml":
        pytest.skip("a pipe as config.yaml blocks every reader of the configuration, before any restore")
    snapshot = create_quick_snapshot(hermes_home=full)
    _move_on(full)
    stands(full / rel)
    others = [other for other in LISTED if other != rel]
    before = {other: (full / other).read_bytes() for other in others}
    assert restore_quick_snapshot(snapshot, hermes_home=full) is False
    assert {other: (full / other).read_bytes() for other in others} == before
    if stands is _folder:
        assert (full / rel / (full / rel).name).read_text(encoding="utf-8") == "inside"
    said = capsys.readouterr().out
    assert rel in said and "nothing was restored" in said


def _full_backup(out) -> bool:
    return run_backup(Namespace(output=str(out), quick=False, label=None, keep=0))


def _kept(out) -> list[Path]:
    return sorted(out.parent.glob(f"{out.stem}.incomplete-*.zip"))


def _import(archive):
    return run_import(Namespace(zipfile=str(archive), force=True))


def _no_header(db) -> None:
    with open(db, "r+b") as handle:
        handle.write(bytes(100))


def _rot(monkeypatch) -> None:
    """One byte of the archive's first member changes on disk after it was written."""
    write = backup._write_zip_entries

    def rotten(zf, *args, **kwargs):
        total = write(zf, *args, **kwargs)
        monkeypatch.setattr(backup, "_write_zip_entries", write)  # once: a second change would undo the first
        first, end = zf.filelist[0], zf.fp.tell()
        zf.fp.seek(first.header_offset + 30 + len(first.filename) + first.compress_size // 2)
        byte = zf.fp.read(1)
        zf.fp.seek(-1, os.SEEK_CUR)
        zf.fp.write(bytes([byte[0] ^ 0xFF]))
        zf.fp.seek(end)
        return total

    monkeypatch.setattr(backup, "_write_zip_entries", rotten)


@pytest.mark.parametrize("fault", ["incomplete", "unreadable"])
def test_a_backup_that_is_not_good_leaves_the_archive_at_its_path_and_is_kept_beside_it(
        root, tmp_path, capsys, monkeypatch, fault):
    out = tmp_path / "latest.zip"
    assert _full_backup(out) is True
    good = out.read_bytes()
    if fault == "incomplete":
        _zero_root_page(root / "state.db", "messages")
    else:
        _rot(monkeypatch)
    capsys.readouterr()
    assert _full_backup(out) is False
    assert out.read_bytes() == good
    said = capsys.readouterr().out
    (kept,) = _kept(out)
    assert f"Backup incomplete: {kept}" in said and f"{out} was left as it was" in said
    assert zipfile.is_zipfile(kept)


def test_a_good_backup_replaces_the_archive_at_its_path(root, tmp_path):
    out = tmp_path / "latest.zip"
    assert _full_backup(out) is True
    _live_edit(root)
    assert _full_backup(out) is True
    with zipfile.ZipFile(out) as archive:
        assert archive.read("config.yaml") == b"model: live\n"
    assert list(tmp_path.glob("*.zip")) == [out]


def test_an_incomplete_archive_never_replaces_a_users_zip_whatever_its_comment(root, tmp_path):
    out, users = tmp_path / "latest.zip", tmp_path / "latest.incomplete.zip"
    assert _full_backup(out) is True
    with zipfile.ZipFile(users, "w") as archive:
        archive.writestr("mine.txt", "mine")
        archive.comment = b"Export notes\nIncomplete backup"
    before = users.read_bytes()
    _zero_root_page(root / "state.db", "messages")
    assert _full_backup(out) is False and _full_backup(out) is False
    assert users.read_bytes() == before
    assert len(_kept(out)) == 2


def test_an_incomplete_archive_never_replaces_the_one_of_another_output(root, tmp_path):
    out, other = tmp_path / "latest.zip", tmp_path / "latest-2.zip"
    assert _full_backup(out) is True and _full_backup(other) is True
    (tmp_path / "latest.incomplete.zip").write_bytes(out.read_bytes())
    _zero_root_page(root / "state.db", "messages")
    assert _full_backup(other) is False
    before = {path: path.read_bytes() for path in tmp_path.glob("*.zip")}
    assert _full_backup(out) is False
    assert {path: path.read_bytes() for path in before} == before
    assert len(list(tmp_path.glob("*.zip"))) == len(before) + 1


def test_a_name_that_is_taken_is_passed_over(tmp_path):
    out, partial = tmp_path / "latest.zip", tmp_path / "partial"
    assert manual_backup_destination(partial, out, ["fault"]) == out  # free: nothing to lose
    names = {manual_backup_destination(partial, out, ["fault"]) for _ in range(20)}  # some within one second
    assert len(names) == 20 and names == set(_kept(out))


def test_more_than_three_kept_archives_are_listed_and_not_rotated(root, tmp_path, capsys):
    out = tmp_path / "hermes-backup-latest.zip"
    assert _full_backup(out) is True
    for number in range(3):
        (tmp_path / f"hermes-backup-latest.incomplete-20261230T00000{number}Z-7.zip").write_bytes(bytes(1_000_000))
    old = _kept(out)
    assert _full_backup(out) is True
    assert "incomplete archives" not in capsys.readouterr().out
    old.append(tmp_path / "hermes-backup-latest.incomplete-20261230T000003Z-7.zip")
    old[-1].write_bytes(bytes(1_000_000))
    assert run_backup(Namespace(output=str(out), quick=False, label=None, keep=1)) is True
    said = capsys.readouterr().out
    assert "4 incomplete archives" in said and "(4.0 MB)" in said and all(path.name in said for path in old)
    assert _kept(out) == old and out.exists()


def test_an_archive_kept_beside_the_good_one_inside_the_home_is_not_archived_again(root):
    out = root / "latest.zip"
    assert _full_backup(out) is True
    _zero_root_page(root / "state.db", "messages")
    assert _full_backup(out) is False and _full_backup(out) is False
    for kept in _kept(out):
        with zipfile.ZipFile(kept) as archive:
            assert not [name for name in archive.namelist() if name.endswith(".zip")]


@pytest.mark.parametrize("known_by", ["the manifest", "the live file"])
def test_a_snapshot_database_not_named_db_with_a_damaged_header_is_refused_whole(full, capsys, known_by):
    snapshot = create_quick_snapshot(hermes_home=full)
    _no_header(full / "state-snapshots" / snapshot / HISTORY)
    if known_by == "the manifest":
        (full / HISTORY).unlink()
    else:  # a snapshot of a release that recorded no databases
        manifest = full / "state-snapshots" / snapshot / "manifest.json"
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        meta.pop("databases", None)
        manifest.write_text(json.dumps(meta), encoding="utf-8")
    assert f"the snapshot's {HISTORY} cannot be restored" in _refused_whole(full, snapshot, capsys)


def test_an_import_does_not_put_a_file_without_a_header_over_a_database_not_named_db(full, tmp_path, capsys):
    healthy = (full / HISTORY).read_bytes()
    _no_header(full / HISTORY)
    assert _full_backup(tmp_path / "out.zip") is True  # nothing says that this file was a database
    (full / HISTORY).write_bytes(healthy)
    assert _import(tmp_path / "out.zip") == 1
    assert len(_moves(full / HISTORY)) == 40
    said = capsys.readouterr().out
    assert "Import incomplete" in said and f"{HISTORY}: the archived database failed its integrity check" in said


def test_an_import_does_not_put_a_file_without_a_header_over_a_memory_providers_database(
        full, tmp_path, capsys, monkeypatch, install_memory_provider):
    user = tmp_path / "user"
    (user / ".memstore").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: user)
    install_memory_provider(full, ".memstore")
    (full / "config.yaml").write_text("memory:\n  provider: declaring\n", encoding="utf-8")
    store, plain = user / ".memstore" / "history.sqlite", user / ".memstore" / "notes.db"
    healthy = (full / HISTORY).read_bytes()
    store.write_bytes(bytes(100) + healthy[100:])
    with zipfile.ZipFile(tmp_path / "out.zip", "w") as archive:
        archive.write(full / "config.yaml", "config.yaml")
        archive.write(store, "_external/.memstore/history.sqlite")
        archive.writestr("_external/.memstore/notes.db", "archived")
    store.write_bytes(healthy)
    plain.write_text("live", encoding="utf-8")  # a .db that is no SQLite database
    assert _import(tmp_path / "out.zip") == 1
    assert store.read_bytes() == healthy
    assert plain.read_text(encoding="utf-8") == "archived"
    said = capsys.readouterr().out
    assert "history.sqlite: the archived database failed its integrity check" in said


@pytest.mark.platforms("posix")
def test_an_import_does_not_put_a_file_without_a_header_over_a_database_it_cannot_read(full, tmp_path, capsys):
    if os.geteuid() == 0:
        pytest.skip("root reads every file")
    healthy = (full / HISTORY).read_bytes()
    _no_header(full / HISTORY)
    assert _full_backup(tmp_path / "out.zip") is True
    (full / HISTORY).write_bytes(healthy)
    (full / ".env").write_text("AT=live\n", encoding="utf-8")
    for rel in (HISTORY, ".env"):
        (full / rel).chmod(0)
    assert _import(tmp_path / "out.zip") == 1
    for rel in (HISTORY, ".env"):
        (full / rel).chmod(0o600)
    assert (full / HISTORY).read_bytes() == healthy
    assert (full / ".env").read_text(encoding="utf-8") == "AT=snapshot\n"  # no database has its size
    assert f"{HISTORY}: the file in its place cannot be read" in capsys.readouterr().out


@pytest.mark.parametrize(("rel", "table"), [(HISTORY, "moves"), ("state.db", "messages")])
def test_an_import_of_a_damaged_database_into_an_empty_home_fails_and_names_it(full, tmp_path, capsys, rel, table):
    _zero_root_page(full / rel, table)
    assert _full_backup(tmp_path / "out.zip") is False
    shutil.rmtree(full)
    full.mkdir()
    capsys.readouterr()
    assert _import(tmp_path / "out.zip") == 1
    said = capsys.readouterr().out
    assert "Import incomplete" in said and f"{rel}: the archived database failed its integrity check" in said
    assert not (full / rel).exists()
    assert (full / ".env").read_text(encoding="utf-8") == "AT=snapshot\n"  # the rest is restored
    assert not list(full.rglob("*.partial*"))


@pytest.mark.parametrize("live", [False, True])
@pytest.mark.parametrize(("rel", "table"), [(HISTORY, "moves"), ("state.db", "messages")])
def test_an_import_checks_every_page_of_a_database_too_large_for_the_update_check(
        full, tmp_path, capsys, monkeypatch, rel, table, live):
    healthy = (full / rel).read_bytes()
    _zero_root_page(full / rel, table)
    _full_backup(tmp_path / "out.zip")
    (full / rel).write_bytes(healthy) if live else (full / rel).unlink()
    for module in (backup_integrity, _backup):  # both sides of the check: every database here is over the limit
        monkeypatch.setitem(module.verify_sqlite_integrity.__kwdefaults__, "max_bytes", 1)
    monkeypatch.setattr(backup_integrity, "DEFAULT_INTEGRITY_CHECK_MAX_BYTES", 1)
    capsys.readouterr()
    assert _import(tmp_path / "out.zip") == 1
    said = capsys.readouterr().out
    assert f"{rel}: the archived database failed its integrity check" in said
    assert f"Checking every page of {rel} (" in said and "can take minutes" in said
    assert (full / rel).read_bytes() == healthy if live else not (full / rel).exists()
