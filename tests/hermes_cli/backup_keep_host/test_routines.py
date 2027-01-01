import contextlib
import json
import os
import sqlite3
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from .helpers import _backup, _import, _run, _tree, _undo_point, _write


def _jobs(home: Path) -> dict[str, dict]:
    from cron import jobs as cron_jobs
    with cron_jobs.use_cron_store(home):
        return {job["name"]: job for job in cron_jobs.list_jobs(include_disabled=True)}


@pytest.mark.parametrize("transfer", [True, False])
def test_a_transfer_brings_the_routines_paused_and_a_plain_keep_host_import_does_not(
        homes, monkeypatch, capsys, transfer):
    """``--routines-paused``: every job the backup brings, in the root and in a profile, arrives
    paused the way ``hermes cron pause`` pauses it, so it runs on one machine only; a profile only
    the cloud agent has keeps its jobs running, and the sender keeps its own as they were."""
    from cron import jobs as cron_jobs
    from hermes_cli.web_routers.actions import _import_report
    from hermes_cli.web_server_gateway import _ACTION_LOG_STARTS
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    _write(src, "profiles/writer/config.yaml", "display:\n  skin: ares\n")
    _write(dst, "profiles/cloud/config.yaml", "display:\n  skin: mono\n")
    for home, name in ((src, "Weekly report"), (src / "profiles/writer", "Writer digest"),
                       (dst / "profiles/cloud", "Cloud check")):
        with cron_jobs.use_cron_store(home):
            cron_jobs.create_job("Summarize the notes.", "every 1d", name=name)
    with cron_jobs.use_cron_store(src):
        cron_jobs.pause_job(cron_jobs.create_job("Collect links.", "every 2h", name="Research notes")["id"])
    sender = (src / "cron/jobs.json").read_bytes()
    capsys.readouterr()

    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True,
            messaging_off=transfer, routines_paused=transfer)

    root, writer = _jobs(dst), _jobs(dst / "profiles/writer")
    assert set(root) == {"Weekly report", "Research notes"} and set(writer) == {"Writer digest"}
    assert root["Weekly report"]["state"] == ("paused" if transfer else "scheduled")
    assert writer["Writer digest"]["state"] == ("paused" if transfer else "scheduled")
    assert root["Research notes"]["state"] == "paused"
    assert all(job["last_run_at"] is None for job in [*root.values(), *writer.values()])
    assert _jobs(dst / "profiles/cloud")["Cloud check"]["state"] == "scheduled"
    assert (src / "cron/jobs.json").read_bytes() == sender
    log = tmp / "import.log"
    log.write_text(capsys.readouterr().out)
    monkeypatch.setitem(_ACTION_LOG_STARTS, "import", (4242, 0))
    assert _import_report(log, 4242).get("routines_paused") == (2 if transfer else None)


@pytest.mark.parametrize("live_mode", [0o640, None])
def test_the_paused_routine_list_gets_the_owner_and_mode_a_plain_restore_gives_it(homes, monkeypatch, live_mode):
    """Pausing rewrites the job list in a staging store, but the published file still takes the
    live file's owner (no chown when there was none) and the store's own private mode."""
    import shutil
    import stat

    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    with cron_jobs.use_cron_store(src):
        cron_jobs.create_job("Summarize the notes.", "every 1d", name="Weekly report")
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    if live_mode is not None:
        _write(dst, "cron/jobs.json", json.dumps({"jobs": []}))
        os.chmod(dst / "cron/jobs.json", live_mode)
    plain = tmp / "plain"
    shutil.copytree(dst, plain)
    chowns = []
    real_chown = os.chown

    def chown(path, uid, gid, *args, **kwargs):
        chowns.append((Path(path), uid, gid))
        return real_chown(path, uid, gid, *args, **kwargs)

    monkeypatch.setattr(os, "chown", chown)
    _import(monkeypatch, plain, archive, keep_host=True)
    _import(monkeypatch, dst, archive, keep_host=True, messaging_off=True, routines_paused=True)

    def mode(home: Path) -> int:
        return stat.S_IMODE((home / "cron/jobs.json").stat().st_mode)

    def owner_calls(home: Path) -> list:
        target = (home / "cron/jobs.json").resolve()
        return [(uid, gid) for path, uid, gid in chowns if path.resolve() == target]

    assert _jobs(dst)["Weekly report"]["state"] == "paused"
    # Fork: the store pair publishes jobs.json owner-only, whatever mode the live file had.
    assert mode(dst) == mode(plain) == 0o600
    assert owner_calls(dst) == owner_calls(plain) == []  # an unprivileged writer already owns the file


def _due_watch(monkeypatch, home: Path, witness: Path) -> None:
    """A script-only job, already due, that appends to ``witness`` each time it runs."""
    from datetime import UTC, datetime, timedelta

    from cron import jobs as cron_jobs
    _write(home, "scripts/probe.sh", f"printf 'fired\\n' >> '{witness}'\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    with cron_jobs.use_cron_store(home):
        cron_jobs.create_job("Watch.", "every 1h", name="Watch", no_agent=True, script="probe.sh")
        rows = cron_jobs.load_jobs()
        for row in rows:
            row["next_run_at"] = (datetime.now(UTC) - timedelta(seconds=4)).isoformat()
        cron_jobs.save_jobs(rows)


def _tick(monkeypatch, home: Path) -> None:
    """The tick a system crontab runs (``hermes cron tick``): no gateway."""
    from cron.scheduler import tick
    monkeypatch.setenv("HERMES_HOME", str(home))
    tick(verbose=False, headless=True)


def _fired(witness: Path) -> int:
    return len(witness.read_text().splitlines()) if witness.exists() else 0


@pytest.mark.parametrize("transfer", [True, False])
def test_a_tick_at_any_point_of_a_transfer_never_runs_a_copied_routine(homes, monkeypatch, transfer):
    """A tick from outside the gateway between any two restored files, and at the end, finds no
    runnable copy (control: without the transfer's options the same ticks run it)."""
    from hermes_cli.backup_keep_host.policy import KeepHostImport
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    witness = tmp / "fired.txt"
    _due_watch(monkeypatch, src, witness)
    # The receiver already has the script, so a tick can fire the copy whichever of the job list
    # and the script the restore writes first (the backup's member order follows the filesystem).
    _write(dst, "scripts/probe.sh", (src / "scripts/probe.sh").read_text())
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    publish, finish = KeepHostImport.publish, KeepHostImport.finish

    def ticking(original):
        def run(self, *args):
            _tick(monkeypatch, dst)
            return original(self, *args)
        return run

    monkeypatch.setattr(KeepHostImport, "publish", ticking(publish))
    monkeypatch.setattr(KeepHostImport, "finish", ticking(finish))
    _import(monkeypatch, dst, archive, keep_host=True, messaging_off=transfer, routines_paused=transfer)
    _tick(monkeypatch, dst)

    assert _fired(witness) == (0 if transfer else 1)


def test_a_job_an_older_writer_saved_without_an_id_arrives_paused(homes, monkeypatch):
    """Older writers saved ``job_id`` instead of ``id`` (the due scan repairs it); the transfer
    repairs it the same way before pausing, instead of failing the restore."""
    from datetime import UTC, datetime, timedelta
    src, dst, tmp = homes
    (src / "cron/jobs.json").write_text(json.dumps({"jobs": [{
        "job_id": "legacy01", "name": "Legacy", "prompt": "Collect links.",
        "schedule": {"kind": "interval", "minutes": 60, "display": "every 60m"}, "enabled": True,
        "state": "scheduled", "next_run_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}]}))

    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True,
            messaging_off=True, routines_paused=True)

    legacy = _jobs(dst)["Legacy"]
    assert legacy["id"] == "legacy01" and legacy["state"] == "paused"


def test_a_recurring_job_left_in_state_error_arrives_paused(homes, monkeypatch):
    """``mark_job_run`` leaves a recurring job whose next run it could not compute enabled in
    ``state: error``, and the due scan still fires it once it heals: it is a copy that could run."""
    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    with cron_jobs.use_cron_store(src):
        job = cron_jobs.create_job("Summarize the notes.", "every 1d", name="Stuck")
        rows = cron_jobs.load_jobs()
        next(r for r in rows if r["id"] == job["id"]).update(state="error", next_run_at=None)
        cron_jobs.save_jobs(rows)

    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True,
            messaging_off=True, routines_paused=True)

    assert not cron_jobs.is_job_runnable(_jobs(dst)["Stuck"])


def test_moving_a_transferred_routine_over_runs_each_occurrence_once(homes, monkeypatch):
    """Pause there, resume here: the receiver's copy starts at its next future run, so the occurrence
    the sender already ran is not run again. A job the user had paused keeps its own resume."""
    from datetime import UTC, datetime

    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    witness = tmp / "fired.txt"
    _due_watch(monkeypatch, src, witness)
    with cron_jobs.use_cron_store(src):
        held = cron_jobs.create_job("Collect links.", "every 2h", name="Held")
        cron_jobs.pause_job(held["id"], reason="user reason")
        rows = cron_jobs.load_jobs()
        next(r for r in rows if r["id"] == held["id"])["next_run_at"] = "2026-01-05T09:00:00+00:00"
        cron_jobs.save_jobs(rows)
    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True,
            messaging_off=True, routines_paused=True)

    _tick(monkeypatch, src)
    with cron_jobs.use_cron_store(src):
        cron_jobs.pause_job("Watch")
    with cron_jobs.use_cron_store(dst):
        resumed = cron_jobs.resume_job("Watch")
        assert cron_jobs.get_job(held["id"])["paused_reason"] == "user reason"
        held_slot = cron_jobs.get_job(held["id"])["next_run_at"]
        assert cron_jobs.resume_job(held["id"])["next_run_at"] == held_slot
    _tick(monkeypatch, dst)

    assert _fired(witness) == 1
    assert datetime.fromisoformat(resumed["next_run_at"]) > datetime.now(UTC)


@pytest.mark.parametrize("retired", [False, True])
@pytest.mark.parametrize("mirror_first", [False, True])
def test_an_undo_to_no_routines_leaves_an_empty_store_that_works(homes, monkeypatch, retired, mirror_first):
    """The prune lists ``jobs.json`` and ``jobs.runtime.json``; removing the store takes both."""
    from cron import jobs as cron_jobs
    from hermes_cli.backup_keep_host import policy
    src, dst, tmp = homes
    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True)
    archive = _undo_point(dst)  # of an agent that had no jobs
    settings = {"HERMES_CRON_DEFINITIONS_ONLY": "1", "HERMES_CRON_OVERRIDES": "only"}
    with (dst / ".env").open("a") as env:
        env.writelines(f"{key}={value}\n" for key, value in settings.items())
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HERMES_HOME", str(dst))
    old, gone = (cron_jobs.create_job("Check.", "every 1h", name=name)["id"] for name in ("Old", "Gone"))
    if retired:
        cron_jobs.remove_job(gone)
    cron_jobs.mark_job_run(old, True)
    cron_jobs.maybe_flush_runtime_mirror(force=True)
    assert (dst / "cron/jobs.runtime.json").exists()
    walk = policy._iter_backup_files
    monkeypatch.setattr(policy, "_iter_backup_files",
                        lambda *a: sorted(walk(*a), key=lambda item: item[1].as_posix(), reverse=mirror_first))

    _import(monkeypatch, dst, archive, keep_host=True)

    assert _jobs(dst) == {}
    cron_jobs.create_job("Check.", "every 1h", name="New")
    assert set(_jobs(dst)) == {"New"}


def test_an_undo_to_no_routines_removes_a_store_with_a_damaged_database(homes, monkeypatch):
    from cron import jobs as cron_jobs
    from cron import runtime_state
    src, dst, tmp = homes
    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True)
    archive = _undo_point(dst)  # of an agent that had no jobs
    monkeypatch.setenv("HERMES_HOME", str(dst))
    cron_jobs.mark_job_run(cron_jobs.create_job("Check.", "every 1h", name="Old")["id"], True)
    runtime_state.release_anchor(dst / "cron")
    database = dst / "cron/runtime_state.db"
    image = database.read_bytes()
    database.write_bytes(image[:4096] + b"\xff" * (len(image) - 4096))

    _import(monkeypatch, dst, archive, keep_host=True)

    assert _jobs(dst) == {}
    cron_jobs.create_job("Check.", "every 1h", name="New")
    assert set(_jobs(dst)) == {"New"}


def _records_on(monkeypatch, *homes_with_env: Path) -> None:
    settings = {"HERMES_CRON_DEFINITIONS_ONLY": "1", "HERMES_CRON_OVERRIDES": "both"}
    for home in homes_with_env:
        with (home / ".env").open("a") as env:
            env.writelines(f"{key}={value}\n" for key, value in settings.items())
    for key, value in settings.items():
        monkeypatch.setenv(key, value)


def _cleared_job(monkeypatch, home: Path) -> str:
    """A job ``retired.json`` lists and only the clear in the database keeps running."""
    from cron import jobs as cron_jobs
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "cron/jobs.json").unlink()
    jid = cron_jobs.create_job("Check.", "every 1h", name="Back")["id"]
    _write(home, "cron/retired.json", json.dumps([{"id": jid, "retired_at": "2026-12-25T10:00:00Z"}]))
    assert cron_jobs.load_jobs() == [] and cron_jobs.clear_retired_job(jid, by="ace", why="needed")
    assert [job["id"] for job in cron_jobs.load_jobs()] == [jid]
    return jid


@pytest.mark.parametrize("removed", [False, True])
def test_a_paused_import_keeps_the_clear_its_retired_json_needs(homes, monkeypatch, removed):
    """cfbc6c1900a2: the paused copy lost the clear, and the first load retired the job again."""
    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    _records_on(monkeypatch, src, dst)
    jid = _cleared_job(monkeypatch, src)
    if removed:  # another job, whose kept definition a fold cannot place either
        gone = cron_jobs.create_job("Check.", "every 1h", name="Gone")["id"]
        cron_jobs.remove_job(gone)

    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True, routines_paused=True)

    assert json.loads((dst / "cron/retired.json").read_text())[0]["id"] == jid
    assert [(job["id"], job["state"]) for job in cron_jobs.load_jobs()] == [(jid, "paused")]
    cron_jobs.resume_job(jid)
    assert [(job["id"], job["state"]) for job in cron_jobs.load_jobs()] == [(jid, "scheduled")]
    if removed:
        assert cron_jobs.clear_retired_job(gone, by="ace", why="needed"), "the removed job came with its definition"


@pytest.mark.parametrize("damaged", [False, True])
def test_a_paused_import_pauses_a_job_only_the_clear_here_brings_back(homes, monkeypatch, capsys, damaged):
    """f76dcfd13d78: retired in the backup, cleared on this agent: it ran here as soon as the import was done."""
    from cron import jobs as cron_jobs
    from cron import runtime_state
    src, dst, tmp = homes
    _records_on(monkeypatch, src, dst)
    monkeypatch.setenv("HERMES_HOME", str(src))
    (src / "cron/jobs.json").unlink()
    gone, live = (cron_jobs.create_job("Check.", "every 1h", name=name)["id"] for name in ("Gone", "Live"))
    cron_jobs.remove_job(gone)
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    _import(monkeypatch, dst, archive, keep_host=True)
    assert cron_jobs.clear_retired_job(gone, by="ace", why="needed")
    assert {job["id"]: job["state"] for job in cron_jobs.load_jobs()} == {gone: "scheduled", live: "scheduled"}
    if damaged:  # the clear can still be read; the import repairs the rest
        runtime_state.release_anchor(dst / "cron")
        database = dst / "cron/runtime_state.db"
        with contextlib.closing(sqlite3.connect(database)) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            size = conn.execute("PRAGMA page_size").fetchone()[0]
            page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='job_runtime'").fetchone()[0]
        raw = bytearray(database.read_bytes())
        raw[(page - 1) * size:page * size] = b"\xff" * size
        database.write_bytes(raw)
    capsys.readouterr()

    _import(monkeypatch, dst, archive, keep_host=True, routines_paused=True)

    assert {job["id"]: job["state"] for job in cron_jobs.load_jobs()} == {gone: "paused", live: "paused"}
    assert "Gone" in capsys.readouterr().out


@pytest.mark.parametrize("listed", [False, True])
def test_a_paused_import_refuses_a_store_that_would_not_load(homes, monkeypatch, capsys, listed):
    """f76dcfd13d78: a row whose job is gone from jobs.json replaced a working store with one no load accepts."""
    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    with cron_jobs.use_cron_store(src):  # records still off: only the file defines these two
        gone = [cron_jobs.create_job("Check.", "every 1h", name=name)["id"] for name in ("Kept", "Gone")][1]
        cron_jobs.mark_job_run(gone, True)
    doc = json.loads((src / "cron/jobs.json").read_text())
    doc["jobs"] = [job for job in doc["jobs"] if job["id"] != gone]  # a PR deleted it: its row stays
    (src / "cron/jobs.json").write_text(json.dumps(doc))
    _records_on(monkeypatch, src, dst)
    monkeypatch.setenv("HERMES_HOME", str(dst))
    cron_jobs.create_job("Check.", "every 1h", name="Mine")
    if listed:
        _write(src, "cron/retired.json", json.dumps([{"id": gone, "retired_at": "2026-12-25T10:00:00Z"}]))
    before = (dst / "cron/jobs.json").read_bytes()
    archive = _backup(monkeypatch, src, tmp / "src.zip")

    if listed:
        _import(monkeypatch, dst, archive, keep_host=True, routines_paused=True)
        assert {name: job["state"] for name, job in _jobs(dst).items()} == {"Kept": "paused"}
        return
    assert _run(monkeypatch, dst, archive, keep_host=True, routines_paused=True) is not None
    assert (dst / "cron/jobs.json").read_bytes() == before
    assert f"has job(s) {gone}, which its jobs.json does not define" in capsys.readouterr().out
    assert {name: job["state"] for name, job in _jobs(dst).items()} == {"Mine": "scheduled"}


def test_a_paused_backup_refuses_to_drop_a_clear_its_retired_json_needs(homes, monkeypatch, capsys):
    """cfbc6c1900a2: the archive had ``retired.json`` and jobs.json, and not the clear between them."""
    from cron import jobs as cron_jobs
    from hermes_cli.backup import run_backup
    src, dst, tmp = homes
    _records_on(monkeypatch, src, dst)
    jid = _cleared_job(monkeypatch, src)
    capsys.readouterr()

    assert not run_backup(Namespace(output=str(tmp / "refused.zip"), routines_paused=True))

    assert f"retired.json lists job(s) {jid}" in capsys.readouterr().out
    assert [(job["id"], job["state"]) for job in cron_jobs.load_jobs()] == [(jid, "scheduled")]
    (src / "cron/retired.json").write_text("[]")
    assert run_backup(Namespace(output=str(tmp / "paused.zip"), routines_paused=True))
    with zipfile.ZipFile(tmp / "paused.zip") as archive:
        assert not [name for name in archive.namelist() if "runtime_state" in name]
    _import(monkeypatch, dst, tmp / "paused.zip")
    assert [(job["id"], job["state"]) for job in cron_jobs.load_jobs()] == [(jid, "paused")]


def _refused(monkeypatch, capsys, home: Path, archive: Path, **flags) -> str:
    """The import stopped before its first write; what it printed."""
    def files() -> dict[str, str]:  # a reader maps SQLite's shared-memory file and may leave an empty log
        return {rel: digest for rel, digest in _tree(home).items() if not rel.endswith("-shm")
                and not (rel.endswith("-wal") and not (home / rel).stat().st_size)}

    before = files()
    capsys.readouterr()
    with pytest.raises(SystemExit) as stop:
        _run(monkeypatch, home, archive, keep_host=True, **flags)
    assert stop.value.code == 1 and files() == before
    out = capsys.readouterr().out
    assert "Import refused; no files restored" in out
    return out


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "from-an-older-release"])
def test_an_incomplete_paused_backup_does_not_empty_the_job_list_here(homes, monkeypatch, capsys, marked):
    """t_7fa25a0d: with records on, a removed job makes ``--routines-paused`` leave the job list out. The kept
    archive, imported by hand, removed every job here and ended with status 0."""
    from cron import jobs as cron_jobs
    from hermes_cli.backup import run_backup
    src, dst, tmp = homes
    _records_on(monkeypatch, src, dst)
    monkeypatch.setenv("HERMES_HOME", str(dst))
    cron_jobs.create_job("Check.", "every 1h", name="Mine")
    monkeypatch.setenv("HERMES_HOME", str(src))
    (src / "cron/jobs.json").unlink()
    gone = [cron_jobs.create_job("Check.", "every 1h", name=name)["id"] for name in ("Live", "Gone")][1]
    cron_jobs.remove_job(gone)
    archive = tmp / "kept.zip"
    assert not run_backup(Namespace(output=str(archive), routines_paused=True))
    with zipfile.ZipFile(archive, "a") as zf:
        assert "cron/jobs.json" not in zf.namelist()
        if not marked:
            zf.comment = b""

    out = _refused(monkeypatch, capsys, dst, archive, routines_paused=True)

    assert ("Incomplete backup: 1 file(s)" if marked else "has no cron/jobs.json") in out
    assert ("Checking archive integrity" in out) is not marked  # the mark is enough: no member is read
    assert {name: job["state"] for name, job in _jobs(dst).items()} == {"Mine": "scheduled"}
    # Without --keep-host nothing is removed: the rest of such an archive can still be restored, and says so.
    _import(monkeypatch, dst, archive)
    assert set(_jobs(dst)) == {"Mine"} and (dst / "SOUL.md").read_text() == "source persona\n"
    assert ("Incomplete backup: 1 file(s)" in capsys.readouterr().out) is marked


@pytest.mark.parametrize("home", ["", "profiles/writer"])
def test_a_backup_without_a_job_list_is_refused_only_where_there_are_jobs(homes, monkeypatch, capsys, home):
    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    _write(src, "profiles/writer/config.yaml", "display:\n  skin: ares\n")
    _write(dst, "profiles/writer/config.yaml", "display:\n  skin: mono\n")
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    with cron_jobs.use_cron_store(dst / home):
        job = cron_jobs.create_job("Check.", "every 1h", name="Mine")

    out = _refused(monkeypatch, capsys, dst, archive)

    assert f"has no {home + '/' if home else ''}cron/jobs.json" in out
    with cron_jobs.use_cron_store(dst / home):
        cron_jobs.remove_job(job["id"])
    _import(monkeypatch, dst, archive, keep_host=True)
    assert (dst / "SOUL.md").read_text() == "source persona\n"


def test_a_job_list_that_cannot_be_read_counts_as_jobs(homes, monkeypatch, capsys):
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    _write(dst, "cron/jobs.json", '{"jobs": [{"id": "a"')
    assert "has no cron/jobs.json" in _refused(monkeypatch, capsys, dst, _backup(monkeypatch, src, tmp / "src.zip"))


def test_an_incomplete_backup_is_no_replacement_for_an_agent(homes, monkeypatch, capsys):
    """What it could not add would be removed here, whatever file that is."""
    from hermes_cli import backup
    src, dst, tmp = homes
    real = backup._write_zip_file

    def failing(zf, path, arcname):
        if arcname == "memories/MEMORY.md":
            raise OSError("unreadable")
        return real(zf, path, arcname)

    monkeypatch.setattr(backup, "_write_zip_file", failing)
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    monkeypatch.setattr(backup, "_write_zip_file", real)

    assert "Incomplete backup: 1 file(s)" in _refused(monkeypatch, capsys, dst, archive)


def _entry_by_the_printed_commands(message: str, home: Path, job_id: str) -> dict:
    """The job's entry, found by running the git commands of *message* in *home*, in the order they are given."""
    import re
    import shlex
    import subprocess

    def jobs(command: str) -> list[dict]:
        return json.loads(run(command))["jobs"]

    def run(command: str) -> str:
        return subprocess.run(shlex.split(command), cwd=home, check=True, capture_output=True, encoding="utf-8").stdout

    head, find, show = re.findall(r"`(git [^`]+)`", message)
    listed = [job for job in jobs(head) if job["id"] == job_id]
    if not listed:
        listed = [job for job in jobs(show.replace("<commit>", run(find).strip())) if job["id"] == job_id]
    return listed[0]


@pytest.mark.parametrize("home", ["", "dotfiles/.hermes"], ids=["home-is-the-repository", "home-inside-one"])
@pytest.mark.parametrize("committed", [True, False], ids=["removal-committed", "removal-not-committed"])
@pytest.mark.parametrize("job_id", ["a1b2c3", "ace's nightly; check"])
def test_the_printed_git_commands_find_the_entry(tmp_path, home, committed, job_id):
    import subprocess

    from cron.runtime_state import no_definition_message

    def commit() -> None:
        for args in (["add", "-f", "."], ["commit", "-qm", "jobs"]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path, check=True)

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    kept, gone = {"id": "kept"}, {"id": job_id, "prompt": "Check."}
    for jobs, commits in (([kept], True), ([kept, gone], True), ([kept], committed)):
        _write(tmp_path / home, "cron/jobs.json", json.dumps({"jobs": jobs}))
        if commits:
            commit()
    message = no_definition_message(job_id, tmp_path / home / "cron/jobs.json")
    assert _entry_by_the_printed_commands(message, tmp_path / home, job_id) == gone


def test_an_import_job_whose_definition_is_only_in_git_says_how_to_get_it_back(homes, monkeypatch):
    """Prism 9ecacc46087e: a sender with records off has it in ``jobs.runtime.json`` alone, which no import
    brings. The commands the refusal names work as printed."""
    import subprocess

    from cron import jobs as cron_jobs
    src, dst, tmp = homes

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(src), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              check=True, capture_output=True, encoding="utf-8").stdout

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_HOME", str(src))
    (src / "cron/jobs.json").unlink()
    gone = [cron_jobs.create_job("Check.", "every 1h", name=name)["id"] for name in ("Kept", "Gone")][1]
    cron_jobs.mark_job_run(gone, True)
    cron_jobs.maybe_flush_runtime_mirror(force=True)
    git("init", "-q")
    git("add", "-f", "cron/jobs.json")
    git("commit", "-qm", "jobs")
    doc = json.loads((src / "cron/jobs.json").read_text())
    doc["jobs"] = [job for job in doc["jobs"] if job["id"] != gone]
    (src / "cron/jobs.json").write_text(json.dumps(doc))
    _write(src, "cron/retired.json", json.dumps([{"id": gone, "retired_at": "2026-12-25T10:00:00Z"}]))
    git("commit", "-qam", "retire")
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    _records_on(monkeypatch, dst)
    _import(monkeypatch, dst, archive, keep_host=True, routines_paused=True)

    with pytest.raises(RuntimeError, match="nothing to restore") as refusal:
        cron_jobs.clear_retired_job(gone, by="ace", why="needed")

    entry = _entry_by_the_printed_commands(str(refusal.value), src, gone)
    assert str(dst / "cron/jobs.json") in str(refusal.value)
    doc = json.loads((dst / "cron/jobs.json").read_text())
    doc["jobs"].append(entry)
    (dst / "cron/jobs.json").write_text(json.dumps(doc))
    assert cron_jobs.clear_retired_job(gone, by="ace", why="needed")
    assert {job["name"] for job in cron_jobs.load_jobs()} == {"Kept", "Gone"}


def test_a_backup_of_a_home_an_undo_point_was_restored_into_is_no_undo_point(homes, monkeypatch, capsys):
    """Its list of profiles exempts an undo point from the refusal, so it must not reach another backup."""
    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    (dst / "cron/jobs.json").unlink(missing_ok=True)
    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True)
    third = tmp / "third"
    third.mkdir()
    _import(monkeypatch, third, _undo_point(dst))
    assert not (third / ".keep-host-profiles.json").exists()
    _write(third, ".keep-host-profiles.json", "[]")  # where an older release restored it
    _write(third, "skills/x/.keep-host-profiles.json", "mine")
    archive = _backup(monkeypatch, third, tmp / "third.zip")
    with zipfile.ZipFile(archive) as zf:
        assert [n for n in zf.namelist() if "keep-host" in n] == ["skills/x/.keep-host-profiles.json"]
    monkeypatch.setenv("HERMES_HOME", str(dst))
    cron_jobs.create_job("Check.", "every 1h", name="Mine")

    assert "has no cron/jobs.json" in _refused(monkeypatch, capsys, dst, archive)


@pytest.mark.parametrize("name", ["hermes-backup-older.zip", "pre-transfer-x.zip.bak",
                                  "pre-transfer-2026-12-30-123456-a1b2c3.incomplete.zip"])
def test_an_older_backup_that_holds_an_undo_points_profile_list_is_no_undo_point(homes, monkeypatch, capsys, name):
    """An older release restored that list into a home and backed it up from there. The name tells the two apart."""
    from cron import jobs as cron_jobs
    src, dst, tmp = homes
    (dst / "cron/jobs.json").unlink(missing_ok=True)
    _import(monkeypatch, dst, _backup(monkeypatch, src, tmp / "src.zip"), keep_host=True)
    undo = _undo_point(dst)
    older = tmp / name
    older.write_bytes(undo.read_bytes())
    monkeypatch.setenv("HERMES_HOME", str(dst))
    cron_jobs.create_job("Check.", "every 1h", name="Mine")

    out = _refused(monkeypatch, capsys, dst, older)

    assert "has no cron/jobs.json" in out and "pre-transfer-" in out
    _import(monkeypatch, dst, undo, keep_host=True)
    assert not _jobs(dst)


def test_a_job_only_the_runtime_mirror_still_names_counts_as_a_job(homes, monkeypatch, capsys):
    """With records on a load refuses such a store, so that the job can be put back; the import removed the mirror."""
    from cron import jobs as cron_jobs
    from cron import runtime_state
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    _records_on(monkeypatch, dst)
    monkeypatch.setenv("HERMES_HOME", str(dst))
    jid = cron_jobs.create_job("Check.", "every 1h", name="Mine")["id"]
    cron_jobs.mark_job_run(jid, True)
    cron_jobs.maybe_flush_runtime_mirror(force=True)
    listed = (dst / "cron/jobs.json").read_text()
    runtime_state.drop_database(dst / "cron")
    _write(dst, "cron/jobs.json", '{"jobs": []}')

    assert "has no cron/jobs.json" in _refused(monkeypatch, capsys, dst, archive)

    assert jid in (dst / "cron/jobs.runtime.json").read_text()
    _write(dst, "cron/jobs.json", listed)
    cron_jobs.remove_job(jid)  # a job that was removed is not one the mirror still knows
    _import(monkeypatch, dst, archive, keep_host=True)


def test_a_job_only_an_interrupted_restore_still_holds_counts_as_a_job(homes, monkeypatch, capsys):
    """The published list names the generation its job is in; the next load applies it."""
    import shutil

    from cron import jobs as cron_jobs
    from cron import runtime_state, store_pair
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    _records_on(monkeypatch, src, dst)
    for home in (src, dst):
        env = home / ".env"
        env.write_text(env.read_text().replace("HERMES_CRON_OVERRIDES=both", "HERMES_CRON_OVERRIDES=only"))
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    monkeypatch.setenv("HERMES_HOME", str(src))
    jid = cron_jobs.create_job("Check.", "every 1h", name="Mine")["id"]
    pair = tmp / "pair"
    pair.mkdir()
    store_pair.capture(src, pair)
    real = runtime_state.apply_pending

    def stopped(conn, gen):
        if gen in (dst / "cron/jobs.json").read_text() and not (tmp / "stopped").exists():
            shutil.copytree(dst / "cron", tmp / "stopped")
        return real(conn, gen)

    monkeypatch.setattr(runtime_state, "apply_pending", stopped)
    store_pair.restore(pair, dst)
    monkeypatch.setattr(runtime_state, "apply_pending", real)
    runtime_state.drop_database(dst / "cron")
    shutil.rmtree(dst / "cron")
    shutil.copytree(tmp / "stopped", dst / "cron")
    assert json.loads((dst / "cron/jobs.json").read_text())["jobs"] == []

    assert "has no cron/jobs.json" in _refused(monkeypatch, capsys, dst, archive)

    monkeypatch.setenv("HERMES_HOME", str(dst))
    assert [job["id"] for job in cron_jobs.load_jobs()] == [jid]


def test_an_agent_without_a_cron_store_has_no_jobs_whatever_its_settings(homes, monkeypatch):
    """The records settings reach a named agent's store from the process, where its own ``.env`` lacks them."""
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    assert not (dst / "cron/runtime_state.db").exists()
    _import(monkeypatch, dst, archive, keep_host=True)


def test_only_an_undo_point_removes_the_agents_its_profile_list_names(homes, monkeypatch):
    """The same leaked list named an agent the transfer had brought; an ordinary backup must not delete it here."""
    src, dst, tmp = homes
    _write(dst, "profiles/writer/SOUL.md", "independent")
    archive = _backup(monkeypatch, src, tmp / "older.zip")
    with zipfile.ZipFile(archive, "a") as zf:
        zf.writestr(".keep-host-profiles.json", json.dumps({"before": [], "published": ["writer"]}))
    _import(monkeypatch, dst, archive, keep_host=True)
    assert (dst / "profiles/writer/SOUL.md").read_text() == "independent"
    _import(monkeypatch, dst, archive.rename(tmp / "pre-transfer-x.zip"), keep_host=True)
    assert not (dst / "profiles/writer").exists()


@pytest.mark.parametrize("keep_host", [False, True])
def test_a_restore_keeps_the_run_history_only_the_runtime_mirror_has(homes, monkeypatch, keep_host):
    """The mirror itself stays out: it names jobs that are not in the job list, which a load here would refuse."""
    from cron import jobs as cron_jobs
    from cron import runtime_state
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    _records_on(monkeypatch, src, dst)
    monkeypatch.setenv("HERMES_HOME", str(src))
    jid = cron_jobs.create_job("Check.", "every 1h", name="Ran")["id"]
    cron_jobs.mark_job_run(jid, True)
    cron_jobs.maybe_flush_runtime_mirror(force=True)
    ran = cron_jobs.get_job(jid)
    runtime_state.drop_database(src / "cron")
    mirror = src / "cron/jobs.runtime.json"
    listed = json.loads(mirror.read_text())
    listed["jobs"].append({**listed["jobs"][0], "id": "elsewhere"})
    mirror.write_text(json.dumps(listed))
    _write(src, "skills/x/jobs.runtime.json", "mine")
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    with zipfile.ZipFile(archive) as zf:
        assert "cron/jobs.runtime.json" in zf.namelist() and "cron/runtime_state.db" not in zf.namelist()

    _import(monkeypatch, dst, archive, keep_host=keep_host, routines_paused=keep_host)

    here = dst / "cron/jobs.runtime.json"  # written by the store here, if at all
    assert not here.exists() or "elsewhere" not in here.read_text()
    assert (dst / "skills/x/jobs.runtime.json").read_text() == "mine"
    [job] = _jobs(dst).values()
    assert ran["last_run_at"] and ran["repeat"]["completed"] == 1
    assert (job["last_run_at"], job["last_status"], job["repeat"]) == (ran["last_run_at"], "ok", ran["repeat"])
    assert job["state"] == ("paused" if keep_host else "scheduled")


def test_the_refusal_leaves_an_older_cron_database_as_it_is(homes, monkeypatch, capsys):
    from cron import jobs as cron_jobs
    from cron import runtime_state
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    archive = _backup(monkeypatch, src, tmp / "src.zip")
    monkeypatch.setenv("HERMES_HOME", str(dst))
    cron_jobs.mark_job_run(cron_jobs.create_job("Check.", "every 1h", name="Mine")["id"], True)
    runtime_state.release_anchor(dst / "cron")
    with contextlib.closing(sqlite3.connect(dst / "cron/runtime_state.db")) as conn:
        conn.execute("DROP TABLE job_retired")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    assert "has no cron/jobs.json" in _refused(monkeypatch, capsys, dst, archive)
