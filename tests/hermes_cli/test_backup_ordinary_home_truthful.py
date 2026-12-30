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
"""
from __future__ import annotations

import shutil
import sqlite3
import zipfile
from argparse import Namespace
from contextlib import closing

import pytest

import persistence_assembly
from hermes_cli import profiles
from hermes_cli.backup import _write_full_zip_backup, create_quick_snapshot, restore_quick_snapshot, run_backup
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
