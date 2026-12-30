import contextlib
import json
import os
import sqlite3
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest

from .helpers import _backup, _import, _run, _write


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
def test_a_backup_without_routines_leaves_an_empty_store_that_works(homes, monkeypatch, retired, mirror_first):
    """The prune lists ``jobs.json`` and ``jobs.runtime.json``; removing the store takes both."""
    from cron import jobs as cron_jobs
    from hermes_cli.backup_keep_host import policy
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    archive = _backup(monkeypatch, src, tmp / "src.zip")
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


def test_a_backup_without_routines_removes_a_store_with_a_damaged_database(homes, monkeypatch):
    from cron import jobs as cron_jobs
    from cron import runtime_state
    src, dst, tmp = homes
    (src / "cron/jobs.json").unlink()
    archive = _backup(monkeypatch, src, tmp / "src.zip")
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
