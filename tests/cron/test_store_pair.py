"""I4 (t_82c613d9): a cron store is the pair (jobs.json, runtime_state.db [+ pending generations]).
Every leg that copies, restores, imports or exports one half does the other in the same
operation, under the cron store lock, and no exported archive carries ``runtime_state.db*``.

One test per leg, driven only through each leg's public entry point (no store_pair import), on a
real store under a temp HERMES_HOME. ``tests/cron/test_store_pair_lint.py`` is the static half.
"""

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
import zipfile
from argparse import Namespace
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _env_file_carries_the_settings(monkeypatch):
    """These tests set the switches with ``setenv``; test_restore_leftovers.py has the ``.env`` rule."""
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home"
    (h / "cron").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(h))
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    monkeypatch.delenv("HERMES_CRON_MIRROR_INTERVAL_S", raising=False)
    return h


def _rows(cron_dir):
    """Runtime rows read straight from the db file (empty when there is none)."""
    db = Path(cron_dir) / "runtime_state.db"
    if not db.exists():
        return {}
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return {jid: json.loads(f) for jid, f in con.execute("SELECT job_id, fields FROM job_runtime")}
    finally:
        con.close()


def _completed(rows, jid):
    return (rows.get(jid) or {}).get("repeat.completed")


def _job(cj, name, runs):
    jid = cj.create_job(prompt="p", schedule="every 5m", name=name, repeat=100)["id"]
    for _ in range(runs):
        cj.mark_job_run(jid, True)
    return jid


def _pair_consistent(jobs_doc, rows):
    """The two halves describe the same set of jobs."""
    ids = {j["id"] for j in jobs_doc["jobs"]}
    return set(rows) == ids  # every scheduled job carries a row (next_run_at) from create_job


def _no_db_names(names):
    return [n for n in names if Path(n).name.startswith("runtime_state.db")]


# --- leg: capture (quick snapshot, `hermes backup`, automatic full backup) ------------------

def _capture_with_sibling_create(home, monkeypatch, capture, *, zip_leg):
    """Run *capture* while a sibling thread creates a job right after the FIRST pair member was
    captured (quick snapshot: as the db half is copied; zip legs: after the first of the two
    halves is archived, whichever comes first). Inside one lock section the sibling waits and
    lands in neither half; two independent copies pair a definition with no row or the reverse."""
    from cron import jobs as cj
    from hermes_cli import backup, backup_sqlite

    done, errors = [], []

    def sibling():
        try:
            _job(cj, "sibling", 1)
        except BaseException as exc:  # surfaced below: a sibling that never ran proves nothing
            errors.append(exc)

    def fire():
        if not done:
            t = threading.Thread(target=sibling, daemon=True)
            done.append(t)
            t.start()
            t.join(0.5)  # finishes at once without the lock; blocks while capture holds it

    if zip_leg:
        real_zip = backup._write_zip_file

        def write_zip_file(zf, path, arcname):
            real_zip(zf, path, arcname)
            if Path(arcname).name in ("jobs.json", "runtime_state.db"):
                fire()

        monkeypatch.setattr(backup, "_write_zip_file", write_zip_file)
    else:
        real_db = backup_sqlite._safe_copy_db

        def copy_db(src, dst, **kw):
            if Path(src).name == "runtime_state.db":
                fire()
            return real_db(src, dst, **kw)

        monkeypatch.setattr(backup_sqlite, "_safe_copy_db", copy_db)
        monkeypatch.setattr(backup, "_safe_copy_db", copy_db)
    try:
        result = capture()
    finally:
        if done:
            done[0].join(10)
    assert done and not errors, (done, errors)
    assert any(j["name"] == "sibling" for j in cj.load_jobs())
    return result


@pytest.mark.parametrize("leg", ["quick_snapshot", "hermes_backup", "automatic_full_backup"])
def test_capture_takes_the_pair_in_one_lock_section(home, tmp_path, monkeypatch, leg):
    """Prism 30138fa3c582 / 4c96c12e94f2 / 5ba6308fb494 / e615d634eba2 / 277467fde015."""
    from cron import jobs as cj
    from hermes_cli import backup

    _job(cj, "a", 2)
    out = tmp_path / "out"
    out.mkdir()
    if leg == "quick_snapshot":
        snap = _capture_with_sibling_create(
            home, monkeypatch, lambda: backup.create_quick_snapshot(hermes_home=home),
            zip_leg=False)
        d = backup._quick_snapshot_root(home) / snap / "cron"
        doc, rows = json.loads((d / "jobs.json").read_text()), _rows(d)
    else:
        zpath = out / "b.zip"
        if leg == "hermes_backup":
            _capture_with_sibling_create(home, monkeypatch, lambda: backup.run_backup(
                Namespace(output=str(zpath), census_out=None, keep=0)), zip_leg=True)
        else:
            _capture_with_sibling_create(
                home, monkeypatch, lambda: backup._write_full_zip_backup(zpath, home),
                zip_leg=True)
        with zipfile.ZipFile(zpath) as zf:
            names = zf.namelist()
            doc = json.loads(zf.read("cron/jobs.json"))
            assert "cron/runtime_state.db" in names
            (out / "x").mkdir()
            (out / "x" / "runtime_state.db").write_bytes(zf.read("cron/runtime_state.db"))
        rows = _rows(out / "x")
    assert rows and _pair_consistent(doc, rows), (sorted(rows), [j["id"] for j in doc["jobs"]])


# --- leg: restore (quick snapshot) ----------------------------------------------------------

@pytest.mark.parametrize("shape", ["pair", "json_only", "live_db_lost"])
def test_quick_snapshot_restore_moves_the_pair(home, shape):
    """Prism 731075bc7763 / b5190aaf4349 (pair), 68eae47a394e / b493dcb2080d (json-only snapshot
    with a live db), 8f1196456086 (live db lost), e3dd44d3f3ec (no pre-restore copy in cron/)."""
    from cron import jobs as cj
    from hermes_cli import backup

    jid = _job(cj, "snap", 3)
    snap = backup.create_quick_snapshot(hermes_home=home)
    sdir = backup._quick_snapshot_root(home) / snap
    if shape == "json_only":
        # A snapshot taken before #2287: jobs.json carries the runtime, there is no db.
        data = json.loads((sdir / "cron" / "jobs.json").read_text())
        data["jobs"][0]["repeat"]["completed"] = 3
        data["jobs"][0]["last_status"] = "from-snapshot"
        (sdir / "cron" / "jobs.json").write_text(json.dumps(data))
        (sdir / "cron" / "runtime_state.db").unlink()
        meta = json.loads((sdir / "manifest.json").read_text())
        meta["files"].pop("cron/runtime_state.db")
        (sdir / "manifest.json").write_text(json.dumps(meta))
    for _ in range(4):
        cj.mark_job_run(jid, True)
    cj.update_job(jid, {"name": "renamed"})
    if shape == "live_db_lost":
        for p in (home / "cron").glob("runtime_state.db*"):
            p.unlink()

    assert backup.restore_quick_snapshot(snap, hermes_home=home)
    job = cj.get_job(jid)
    assert job["name"] == "snap"
    assert job["repeat"]["completed"] == 3  # runtime from the snapshot, not the live db
    if shape == "json_only":
        assert job["last_status"] == "from-snapshot"
    else:
        assert _completed(_rows(home / "cron"), jid) == 3
    assert sorted(p.name for p in (home / "cron").iterdir()
                  if p.name.startswith("runtime_state.db")) in ([], ["runtime_state.db"],
                                                                ["runtime_state.db",
                                                                 "runtime_state.db-shm",
                                                                 "runtime_state.db-wal"])


# --- leg: cron-loss auto-restore ------------------------------------------------------------

def test_cron_loss_auto_restore_restores_the_pair(home):
    """Prism 10c3c30e47f6: the post-update net restored jobs.json only, so the restored jobs had
    no runtime rows (or the rows of the jobs that replaced them)."""
    from cron import jobs as cj
    from hermes_cli import backup

    a, b = _job(cj, "a", 2), _job(cj, "b", 5)
    snap = backup.create_quick_snapshot(hermes_home=home)
    cj.remove_job(a)
    cj.remove_job(b)
    _job(cj, "desktop-only", 1)

    assert backup.restore_cron_jobs_if_emptied(snap, hermes_home=home)
    rows = _rows(home / "cron")
    assert _completed(rows, a) == 2 and _completed(rows, b) == 5
    doc = json.loads((home / "cron" / "jobs.json").read_text())
    assert _pair_consistent(doc, rows)
    assert {j["id"]: j["repeat"]["completed"] for j in cj.load_jobs()} == {a: 2, b: 5}


# --- leg: full import (`hermes import`) ----------------------------------------------------

def _archive(path, members):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)


def _db_bytes(tmp_path, rows):
    from cron import runtime_state as rs

    d = tmp_path / "srcdb"
    d.mkdir(exist_ok=True)
    rs.write_rows(d, rows)
    con = sqlite3.connect(d / "runtime_state.db")
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    return (d / "runtime_state.db").read_bytes()


@pytest.mark.parametrize("shape", ["json_only", "db_only", "pair", "stray_copy"])
def test_full_import_restores_the_pair_or_nothing(home, tmp_path, monkeypatch, shape):
    """Prism d9d06b40ad21 / 43dce05aba1d: a JSON-only (legacy) archive kept the live rows, which
    then won over the imported runtime. A db-only archive must not install rows with no
    definitions; a stray ``runtime_state.db.*`` copy is never installed."""
    import hermes_cli.gateway as gw
    from cron import jobs as cj
    from hermes_cli.backup import run_import

    monkeypatch.setattr("hermes_cli.gateway_setup_service.ensure_gateway_service", lambda **kw: True)
    monkeypatch.setattr(gw, "_is_service_running", lambda: True)
    jid = _job(cj, "live", 7)
    definition = {k: v for k, v in cj.get_job(jid).items()}
    definition["name"] = "imported"
    definition["repeat"] = {"times": 100, "completed": 2}
    definition["last_status"] = "from-archive"
    members = {"config.yaml": "model: x\n"}
    if shape != "db_only":
        members["cron/jobs.json"] = json.dumps({"jobs": [definition]})
    if shape in ("db_only", "pair"):
        members["cron/runtime_state.db"] = _db_bytes(
            tmp_path, {jid: {"repeat.completed": 2, "last_status": "from-archive"}})
    if shape == "stray_copy":
        members["cron/runtime_state.db.pre-restore-x"] = b"SQLite format 3\x00junk"
    _archive(tmp_path / "b.zip", members)
    before = (home / "cron" / "jobs.json").read_bytes()

    rc = run_import(Namespace(zipfile=str(tmp_path / "b.zip"), force=True))
    assert not (home / "cron" / "runtime_state.db.pre-restore-x").exists()
    if shape == "db_only":
        assert rc == 1
        assert (home / "cron" / "jobs.json").read_bytes() == before
        assert _completed(_rows(home / "cron"), jid) == 7
        return
    job = cj.get_job(jid)
    assert job["name"] == "imported"
    assert job["repeat"]["completed"] == 2 and job["last_status"] == "from-archive"


# --- leg: profile export ---------------------------------------------------------------------

def _profile(tmp_path, monkeypatch):
    from hermes_cli import profiles

    pdir = tmp_path / "profiles" / "p"
    (pdir / "cron").mkdir(parents=True)
    (pdir / "config.yaml").write_text("model: x\n")
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: tmp_path / "profiles")
    monkeypatch.setattr(profiles, "get_profile_dir", lambda n: pdir)
    monkeypatch.setattr(profiles, "validate_profile_name", lambda n: None)
    return profiles, pdir


@pytest.mark.parametrize("stray", ["runtime_state.db.pre-restore-20261025", "runtime_state.db.bak"])
def test_profile_export_ships_no_runtime_db_copy(tmp_path, monkeypatch, stray):
    """Prism 0191332b0702: a pre-restore (or any other) copy of runtime_state.db in cron/ shipped
    unscrubbed in the archive. Walk the whole archive: no ``runtime_state.db*`` member at all, and
    the rows ride folded inside the scrubbed jobs.json."""
    from cron import jobs as cj
    from cron import runtime_state as rs

    profiles, pdir = _profile(tmp_path, monkeypatch)
    with cj.use_cron_store(pdir):
        jid = _job(cj, "exp", 2)
    rs.write_rows(tmp_path / "copy", {jid: {"last_error": "sk-ant-api03-" + "A" * 40}})
    (pdir / "cron" / stray).write_bytes((tmp_path / "copy" / "runtime_state.db").read_bytes())
    out = profiles.export_profile("p", str(tmp_path / "export.tar.gz"))
    with tarfile.open(out) as tf:
        names = tf.getnames()
        doc = json.loads(tf.extractfile(next(m for m in tf.getmembers()
                                             if m.name.endswith("cron/jobs.json"))).read())
    assert _no_db_names(names) == []
    assert doc["jobs"][0]["repeat"]["completed"] == 2


# --- leg: profile import --------------------------------------------------------------------

@pytest.mark.parametrize("shape", ["pair", "stray_copy", "db_only"])
def test_profile_import_installs_no_unpaired_runtime_db(tmp_path, monkeypatch, shape):
    """A hand-built / older archive carrying cron/runtime_state.db (or a copy of it): the db is
    folded into the archive's jobs.json, or the import refuses; it is never installed beside a
    jobs.json from another moment, and a db-only store is never installed."""
    from hermes_cli import profiles

    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: tmp_path / "profiles")
    monkeypatch.setattr(profiles, "get_profile_dir", lambda n: tmp_path / "profiles" / n)
    src = tmp_path / "src" / "q" / "cron"
    src.mkdir(parents=True)
    (src.parent / "config.yaml").write_text("model: x\n")
    if shape != "db_only":
        (src / "jobs.json").write_text(json.dumps({"jobs": [{"id": "j1", "name": "n"}]}))
    db = _db_bytes(tmp_path, {"j1": {"last_status": "ok"}})
    (src / ("runtime_state.db.pre-restore-1" if shape == "stray_copy" else "runtime_state.db")) \
        .write_bytes(db)
    archive = tmp_path / "q.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        tf.add(src.parent, arcname="q")

    if shape == "db_only":
        with pytest.raises(ValueError):
            profiles.import_profile(str(archive))
        assert not (tmp_path / "profiles" / "q").exists()
        return
    pdir = profiles.import_profile(str(archive))
    assert _no_db_names(p.name for p in (pdir / "cron").iterdir()) == []
    job = json.loads((pdir / "cron" / "jobs.json").read_text())["jobs"][0]
    assert job.get("last_status") == ("ok" if shape == "pair" else None)


# --- leg: `hermes cron runtime-export` -----------------------------------------------------

def test_runtime_export_folds_the_pair_and_writes_no_side_file(home, capsys):
    """36c93ec4f5fd: runtime-export never writes a side file (the orphans file was dropped from
    #2287); --retire folds every row into jobs.json and removes the db and its sidecars together;
    an orphan row refuses the retire and leaves both halves as they were."""
    from cron import jobs as cj
    from cron import runtime_state as rs
    from hermes_cli.cron import cron_runtime_export

    jid = _job(cj, "x", 4)
    rs.write_rows(home / "cron", {"orphan": {"last_status": "ok"}})
    before = (home / "cron" / "jobs.json").read_bytes()
    assert cron_runtime_export(Namespace(retire=True, drop_orphans=False)) == 2
    assert (home / "cron" / "jobs.json").read_bytes() == before
    assert set(_rows(home / "cron")) == {jid, "orphan"}

    assert cron_runtime_export(Namespace(retire=True, drop_orphans=True)) == 0
    names = sorted(p.name for p in (home / "cron").iterdir())
    assert [n for n in names if n.startswith("runtime_state") or "orphan" in n] == [], names
    doc = json.loads((home / "cron" / "jobs.json").read_text())
    assert doc["jobs"][0]["repeat"]["completed"] == 4



# --- Prism round 1 on #2331 (round-2 send-back) ----------------------------------------------

def _fail_runtime_db_copy(monkeypatch, how):
    """Make the SQLite capture of the LIVE runtime_state.db fail: ``refused`` returns False (the
    store_pair capture refuses), ``oserror`` raises."""
    from hermes_cli import backup, backup_sqlite

    real = backup_sqlite._safe_copy_db

    def copy_db(src, dst, **kw):
        if Path(src).name == "runtime_state.db" and Path(src).parent.parent.name == "home":
            if how == "oserror":
                raise OSError("simulated read failure")
            return False
        return real(src, dst, **kw)

    monkeypatch.setattr(backup_sqlite, "_safe_copy_db", copy_db)
    monkeypatch.setattr(backup, "_safe_copy_db", copy_db)


@pytest.mark.parametrize("leg", ["quick_snapshot", "hermes_backup"])
def test_capture_refuses_a_symlinked_pair_member(home, tmp_path, monkeypatch, leg):
    """Prism 8661dfe2d768: the backup walkers never follow a link, but the pair capture reopened
    ``cron/jobs.json`` through one and archived a file outside the home."""
    from cron import jobs as cj
    from hermes_cli import backup

    _job(cj, "a", 1)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps({"jobs": [{"id": "SECRET-OUTSIDE", "name": "x"}]}))
    (home / "cron" / "jobs.json").unlink()
    (home / "cron" / "jobs.json").symlink_to(outside)
    if leg == "quick_snapshot":
        snap = backup.create_quick_snapshot(hermes_home=home)
        sdir = backup._quick_snapshot_root(home) / (snap or "none")
        assert not (sdir / "cron" / "jobs.json").exists()
        if snap:
            meta = json.loads((sdir / "manifest.json").read_text())
            assert "cron/runtime_state.db" in meta["failed_dbs"]
            assert "cron/jobs.json" not in meta["files"]
    else:
        zpath = tmp_path / "out" / "b.zip"
        zpath.parent.mkdir()
        assert backup.run_backup(Namespace(output=str(zpath), census_out=None, keep=0)) is False
        with zipfile.ZipFile(zpath) as zf:
            names = zf.namelist()
            assert not {"cron/jobs.json", "cron/runtime_state.db"} & set(names), names
            assert not any(b"SECRET-OUTSIDE" in zf.read(n) for n in names)


def test_import_refuses_a_cron_dir_linked_outside_the_home(home, tmp_path, monkeypatch):
    """Prism dbf3e89fdfa5: the pair branch of `hermes import` skipped the per-file containment
    check, so a ``cron`` dir symlinked outside HERMES_HOME was written through."""
    import hermes_cli.gateway as gw
    from hermes_cli.backup import run_import

    monkeypatch.setattr("hermes_cli.gateway_setup_service.ensure_gateway_service", lambda **kw: True)
    monkeypatch.setattr(gw, "_is_service_running", lambda: True)
    outside = tmp_path / "outside-cron"
    outside.mkdir()
    (home / "cron").rmdir()
    (home / "cron").symlink_to(outside)
    _archive(tmp_path / "b.zip", {"config.yaml": "model: x\n",
                                  "cron/jobs.json": json.dumps({"jobs": [{"id": "j", "name": "n"}]})})
    rc = run_import(Namespace(zipfile=str(tmp_path / "b.zip"), force=True))
    assert rc == 1
    assert list(outside.iterdir()) == []


def test_failed_restore_keeps_a_db_backup_beside_the_live_store(home, monkeypatch):
    """Prism daf60a454f51: the failed-restore cleanup removed every ``runtime_state.db*`` in the
    LIVE cron dir, including an operator's ``runtime_state.db.bak``."""
    from cron import jobs as cj
    from hermes_cli import backup, backup_sqlite

    _job(cj, "a", 2)
    snap = backup.create_quick_snapshot(hermes_home=home)
    for p in (home / "cron").glob("runtime_state.db*"):
        p.unlink()
    (home / "cron" / "runtime_state.db.bak").write_bytes(b"operator copy")
    real = backup_sqlite._safe_copy_db

    def copy_db(src, dst, **kw):
        if snap in str(src):  # the snapshot db cannot be installed
            Path(dst).write_bytes(b"half-written")
            return False
        return real(src, dst, **kw)

    monkeypatch.setattr(backup_sqlite, "_safe_copy_db", copy_db)
    backup.restore_quick_snapshot(snap, hermes_home=home)
    assert (home / "cron" / "runtime_state.db.bak").read_bytes() == b"operator copy"
    assert not (home / "cron" / "runtime_state.db").exists()


@pytest.mark.parametrize("how", ["refused", "oserror"])
def test_quick_snapshot_keeps_jobs_json_when_the_db_capture_fails(home, monkeypatch, how):
    """Prism 5aa2d785f5af: a refused pair capture dropped jobs.json from the snapshot (the file
    the cron-loss net restores from), and an OSError aborted the whole snapshot."""
    from cron import jobs as cj
    from hermes_cli import backup

    _job(cj, "a", 2)
    _fail_runtime_db_copy(monkeypatch, how)
    snap = backup.create_quick_snapshot(hermes_home=home)
    assert snap
    sdir = backup._quick_snapshot_root(home) / snap
    meta = json.loads((sdir / "manifest.json").read_text())
    assert "cron/jobs.json" in meta["files"] and (sdir / "cron" / "jobs.json").is_file()
    assert "cron/runtime_state.db" in meta["failed_dbs"]
    assert not (sdir / "cron" / "runtime_state.db").exists()


@pytest.mark.parametrize("leg", ["restore", "auto_restore"])
def test_snapshot_with_a_failed_db_keeps_the_live_rows(home, leg):
    """Prism 72fe227c70de: a snapshot whose runtime db failed (or was skipped) was read as a
    pre-#2287 json-only snapshot, and its restore wiped every live runtime row."""
    from cron import jobs as cj
    from hermes_cli import backup

    a, b = _job(cj, "a", 2), _job(cj, "b", 3)
    snap = backup.create_quick_snapshot(hermes_home=home)
    # The shape a failed db capture leaves: jobs.json kept, the db absent and named in failed_dbs.
    sdir = backup._quick_snapshot_root(home) / snap
    (sdir / "cron" / "runtime_state.db").unlink()
    meta = json.loads((sdir / "manifest.json").read_text())
    meta["files"].pop("cron/runtime_state.db")
    meta["failed_dbs"] = ["cron/runtime_state.db"]
    (sdir / "manifest.json").write_text(json.dumps(meta))
    for _ in range(4):
        cj.mark_job_run(a, True)
    if leg == "restore":
        cj.update_job(a, {"name": "renamed"})
        assert backup.restore_quick_snapshot(snap, hermes_home=home)
        assert cj.get_job(a)["name"] == "a"
    else:
        cj.remove_job(b)
        assert backup.restore_cron_jobs_if_emptied(snap, hermes_home=home)
    rows = _rows(home / "cron")
    assert _completed(rows, a) == 6  # live runtime kept, not cleared
    assert cj.get_job(a)["repeat"]["completed"] == 6


@pytest.mark.parametrize("leg", ["hermes_backup", "automatic_full_backup"])
def test_zip_never_publishes_a_half_pair(home, tmp_path, monkeypatch, leg):
    """Prism 077416e0ccaf: a write failure between the two halves left cron/jobs.json in the
    archive without its db, and the archive was published."""
    from cron import jobs as cj
    from hermes_cli import backup

    _job(cj, "a", 2)
    real = backup._write_zip_file

    def write_zip_file(zf, path, arcname):
        if arcname.endswith("cron/runtime_state.db"):
            raise OSError("simulated write failure")
        return real(zf, path, arcname)

    monkeypatch.setattr(backup, "_write_zip_file", write_zip_file)
    out = tmp_path / "out"
    out.mkdir()
    zpath = out / "b.zip"
    if leg == "hermes_backup":
        with pytest.raises(SystemExit) as ei:
            backup.run_backup(Namespace(output=str(zpath), census_out=None, keep=0))
        assert ei.value.code == 1
    else:
        assert backup._write_full_zip_backup(zpath, home) is None
    assert [p.name for p in out.iterdir() if p.suffix == ".zip"] == []


# --- Prism post-merge review of #2331 @739fe4e9 (t_9d1a7eb0) -----------------------------------

def test_interrupted_publish_rolls_back_both_halves(home, monkeypatch):
    """Prism 21c9d75bea4a: an interrupt after ``_publish_jobs_json`` replaced jobs.json but before
    ``_publish_jobs`` returned rolled back only the db, leaving the snapshot's definitions paired
    with the live rows."""
    from cron import jobs as cj
    from hermes_cli import backup

    jid = _job(cj, "snap", 3)
    snap = backup.create_quick_snapshot(hermes_home=home)
    cj.update_job(jid, {"name": "live"})
    _job(cj, "live-only", 1)
    for _ in range(4):
        cj.mark_job_run(jid, True)
    before_json = (home / "cron" / "jobs.json").read_bytes()
    before_rows = _rows(home / "cron")
    real, fired = cj._record_load_stamp, []

    def interrupt(stamp):
        if not fired:
            fired.append(1)
            raise KeyboardInterrupt
        return real(stamp)

    monkeypatch.setattr(cj, "_record_load_stamp", interrupt)
    with pytest.raises(KeyboardInterrupt):
        backup.restore_quick_snapshot(snap, hermes_home=home)
    assert fired
    assert (home / "cron" / "jobs.json").read_bytes() == before_json
    assert _rows(home / "cron") == before_rows
    monkeypatch.setattr(cj, "_record_load_stamp", real)
    assert cj.get_job(jid)["name"] == "live"
    assert cj.get_job(jid)["repeat"]["completed"] == 7


def test_backup_rescan_archives_the_pair_of_a_renamed_profile(home, tmp_path, monkeypatch):
    """Prism 3c9a7b0dc534: the rename-recovery rescan dropped the cron homes it found, so a profile
    renamed during the backup lost its jobs.json + runtime_state.db from the archive."""
    from cron import jobs as cj
    from hermes_cli import backup

    pa = home / "profiles" / "a"
    (pa / "cron").mkdir(parents=True)
    (pa / "config.yaml").write_text("model: x\n")
    with cj.use_cron_store(pa):
        _job(cj, "pj", 2)
    real, renamed = backup._write_zip_entries, []

    def write_entries(zf, files, *a, **kw):
        if not renamed:
            renamed.append(1)
            (home / "profiles" / "a").rename(home / "profiles" / "b")
        return real(zf, files, *a, **kw)

    monkeypatch.setattr(backup, "_write_zip_entries", write_entries)
    zpath = tmp_path / "out" / "b.zip"
    zpath.parent.mkdir()
    backup.run_backup(Namespace(output=str(zpath), census_out=None, keep=0))
    with zipfile.ZipFile(zpath) as zf:
        names = set(zf.namelist())
    assert "profiles/b/config.yaml" in names
    assert {"profiles/b/cron/jobs.json", "profiles/b/cron/runtime_state.db"} <= names, names


def test_backup_rescan_does_not_archive_an_already_captured_store_twice(home, tmp_path, monkeypatch):
    """Prism dafc6732ca54: the rescan deduped homes by path only, so a profile renamed AFTER its
    pair was archived was archived again at the new path; import then ran the same schedules in
    two stores. An unrelated vanished file is what triggers the rescan."""
    from cron import jobs as cj
    from hermes_cli import backup

    pa = home / "profiles" / "a"
    (pa / "cron").mkdir(parents=True)
    (pa / "config.yaml").write_text("model: x\n")
    with cj.use_cron_store(pa):
        _job(cj, "pj", 2)
    tmpfile = home / "skills" / "temporary.md"
    tmpfile.parent.mkdir(parents=True, exist_ok=True)
    tmpfile.write_text("gone soon\n")
    real_entries, real_pairs, calls = backup._write_zip_entries, backup._zip_cron_pairs, []

    def write_entries(zf, files, *a, **kw):
        tmpfile.unlink(missing_ok=True)  # vanishes before the first pass writes it
        return real_entries(zf, files, *a, **kw)

    def zip_pairs(*a, **kw):
        out = real_pairs(*a, **kw)
        if not calls:  # pass 1 archived profiles/a's pair; now the profile is renamed
            pa.rename(home / "profiles" / "b")
        calls.append(1)
        return out

    monkeypatch.setattr(backup, "_write_zip_entries", write_entries)
    monkeypatch.setattr(backup, "_zip_cron_pairs", zip_pairs)
    zpath = tmp_path / "out" / "b.zip"
    zpath.parent.mkdir()
    backup.run_backup(Namespace(output=str(zpath), census_out=None, keep=0))
    assert len(calls) == 2, "the rescan did not run"
    with zipfile.ZipFile(zpath) as zf:
        names = set(zf.namelist())
    profile_pairs = sorted(n for n in names if n.startswith("profiles/") and n.endswith("cron/jobs.json"))
    assert profile_pairs == ["profiles/a/cron/jobs.json"], names


def test_backup_rescan_skips_a_renamed_json_mode_store_edited_after_pass_1(home, tmp_path, monkeypatch):
    """Prism 1ac2e940806c: in JSON-only mode (HERMES_CRON_RUNTIME_STATE=json) the only member
    identity was jobs.json's inode, and every job save atomically REPLACES jobs.json. An edit after
    pass 1 plus a rename made the rescan miss the match and archive the same schedules twice. A
    store is identified by its cron DIRECTORY, which neither the rename nor the save replaces."""
    from cron import jobs as cj
    from hermes_cli import backup

    monkeypatch.setenv("HERMES_CRON_RUNTIME_STATE", "json")
    pa = home / "profiles" / "a"
    (pa / "cron").mkdir(parents=True)
    (pa / "config.yaml").write_text("model: x\n")
    with cj.use_cron_store(pa):
        jid = _job(cj, "pj", 1)
    assert not (pa / "cron" / "runtime_state.db").exists()
    tmpfile = home / "skills" / "temporary.md"
    tmpfile.parent.mkdir(parents=True, exist_ok=True)
    tmpfile.write_text("gone soon\n")
    real_entries, real_pairs, calls = backup._write_zip_entries, backup._zip_cron_pairs, []

    def write_entries(zf, files, *a, **kw):
        tmpfile.unlink(missing_ok=True)  # vanishes before the first pass writes it
        return real_entries(zf, files, *a, **kw)

    def zip_pairs(*a, **kw):
        out = real_pairs(*a, **kw)
        if not calls:  # pass 1 archived profiles/a; a job save replaces jobs.json, then a rename
            ino = (pa / "cron" / "jobs.json").stat().st_ino
            with cj.use_cron_store(pa):
                cj.update_job(jid, {"name": "pj-edited"})
            assert (pa / "cron" / "jobs.json").stat().st_ino != ino, "save did not replace jobs.json"
            pa.rename(home / "profiles" / "b")
        calls.append(1)
        return out

    monkeypatch.setattr(backup, "_write_zip_entries", write_entries)
    monkeypatch.setattr(backup, "_zip_cron_pairs", zip_pairs)
    zpath = tmp_path / "out" / "b.zip"
    zpath.parent.mkdir()
    backup.run_backup(Namespace(output=str(zpath), census_out=None, keep=0))
    assert len(calls) == 2, "the rescan did not run"
    with zipfile.ZipFile(zpath) as zf:
        names = set(zf.namelist())
    profile_pairs = sorted(n for n in names if n.startswith("profiles/") and n.endswith("cron/jobs.json"))
    assert profile_pairs == ["profiles/a/cron/jobs.json"], names


@pytest.mark.parametrize("linked", [("jobs.json",), ("jobs.json", "runtime_state.db")])
def test_zip_pairs_archives_two_stores_sharing_a_hard_linked_jobs_json(home, tmp_path, linked):
    """Prism fd3e5e76e488: the rename skip matched ONE shared member identity, so a second store
    whose jobs.json is hard-linked to the first's (distinct runtime_state.db) was dropped from the
    backup in the first pass, with both stores still in place and no error. Even when both members
    are linked, the first store has not moved, so the second path is archived too."""
    import os
    from cron import jobs as cj
    from hermes_cli import backup

    for name in ("a", "b"):
        (home / name / "cron").mkdir(parents=True)
        with cj.use_cron_store(home / name):
            _job(cj, f"j{name}", 1)
    for member in linked:
        (home / "b" / "cron" / member).unlink()
        os.link(home / "a" / "cron" / member, home / "b" / "cron" / member)
    errors, out = [], tmp_path / "out"
    out.mkdir()
    with zipfile.ZipFile(out / "p.zip", "w") as zf:
        backup._zip_cron_pairs(zf, home, [("a",), ("b",)], out / "p.zip",
                               lambda rel, exc: errors.append((rel, exc)), {})
        names = set(zf.namelist())
    assert not errors, errors
    assert {"a/cron/jobs.json", "a/cron/runtime_state.db",
            "b/cron/jobs.json", "b/cron/runtime_state.db"} <= names, names


def _other_store(tmp_path):
    """A populated cron store OUTSIDE the home under test: (cron dir, jobs bytes, rows)."""
    from cron import jobs as cj

    other = tmp_path / "other-home"
    (other / "cron").mkdir(parents=True)
    with cj.use_cron_store(other):
        _job(cj, "outside", 5)
    return other / "cron", (other / "cron" / "jobs.json").read_bytes(), _rows(other / "cron")


def test_import_refuses_a_live_runtime_db_linked_outside_the_home(home, tmp_path, monkeypatch):
    """Prism 4c71a06241bb: a JSON-only archive passed the containment check (only the members in
    the archive were checked) and the json-only branch cleared the rows of the db the live
    runtime_state.db symlink pointed at, in another home."""
    import hermes_cli.gateway as gw
    from hermes_cli.backup import run_import

    monkeypatch.setattr("hermes_cli.gateway_setup_service.ensure_gateway_service", lambda **kw: True)
    monkeypatch.setattr(gw, "_is_service_running", lambda: True)
    ocron, ojson, orows = _other_store(tmp_path)
    assert orows
    for p in (home / "cron").glob("runtime_state.db*"):
        p.unlink()
    (home / "cron" / "runtime_state.db").symlink_to(ocron / "runtime_state.db")
    _archive(tmp_path / "b.zip", {"config.yaml": "model: x\n",
                                  "cron/jobs.json": json.dumps({"jobs": [{"id": "j", "name": "n"}]})})
    rc = run_import(Namespace(zipfile=str(tmp_path / "b.zip"), force=True))
    assert rc == 1
    assert _rows(ocron) == orows
    assert (ocron / "jobs.json").read_bytes() == ojson


@pytest.mark.parametrize("leg", ["restore", "auto_restore"])
@pytest.mark.parametrize("link", ["live_cron_dir", "live_db", "live_db_hardlink", "snapshot_member"])
def test_snapshot_pair_restore_never_writes_through_a_link(home, tmp_path, leg, link):
    """Prism dd8a638040cd / 4c71a06241bb: the quick-snapshot pair branch ran before the per-file
    containment checks, so a live ``cron/`` (or member) symlinked outside the home was written
    through, and a snapshot member linked outside the snapshot was read. Prism 6245695b492f: a
    live db HARD-linked to another home's db is a regular file, and was restored in place."""
    import os

    from cron import jobs as cj
    from hermes_cli import backup

    a, b = _job(cj, "a", 2), _job(cj, "b", 3)
    snap = backup.create_quick_snapshot(hermes_home=home)
    sdir = backup._quick_snapshot_root(home) / snap
    ocron, ojson, orows = _other_store(tmp_path)
    if leg == "auto_restore":
        cj.remove_job(b)
    if link == "live_cron_dir":
        (home / "cron").rename(home / "cron-real")
        (home / "cron").symlink_to(ocron)
    elif link == "live_db":
        for p in (home / "cron").glob("runtime_state.db*"):
            p.unlink()
        (home / "cron" / "runtime_state.db").symlink_to(ocron / "runtime_state.db")
    elif link == "live_db_hardlink":
        for p in (home / "cron").glob("runtime_state.db*"):
            p.unlink()
        os.link(ocron / "runtime_state.db", home / "cron" / "runtime_state.db")
    else:
        (sdir / "cron" / "runtime_state.db").unlink()
        (sdir / "cron" / "runtime_state.db").symlink_to(ocron / "runtime_state.db")
    live_json = (home / "cron" / "jobs.json").read_bytes()

    if leg == "restore":
        backup.restore_quick_snapshot(snap, hermes_home=home)
    else:
        if link == "live_cron_dir":
            # the live count is read through the link; make it lower than the snapshot's
            (ocron / "jobs.json").write_bytes(json.dumps({"jobs": []}).encode())
            ojson = (ocron / "jobs.json").read_bytes()
        assert backup.restore_cron_jobs_if_emptied(snap, hermes_home=home)["restored"] is False
    assert (ocron / "jobs.json").read_bytes() == ojson
    assert _rows(ocron) == orows
    if link != "live_cron_dir":
        assert (home / "cron" / "jobs.json").read_bytes() == live_json  # nothing half-restored


def test_auto_restore_refuses_a_symlinked_snapshot_cron_dir(home, tmp_path):
    """Prism 17c97989d85c: restore() lstat()ed only the two source members, so a snapshot whose
    ``cron/`` DIRECTORY is a symlink into another home passed, and the post-update auto-restore
    (no containment check of its own) restored that home's pair here."""
    from cron import jobs as cj
    from hermes_cli import backup

    a, b = _job(cj, "a", 2), _job(cj, "b", 3)
    snap = backup.create_quick_snapshot(hermes_home=home)
    sdir = backup._quick_snapshot_root(home) / snap
    other = tmp_path / "other-home"
    (other / "cron").mkdir(parents=True)
    with cj.use_cron_store(other):
        _job(cj, "o1", 1), _job(cj, "o2", 1)
    cj.remove_job(b)
    (sdir / "cron").rename(sdir / "cron-real")
    (sdir / "cron").symlink_to(other / "cron")
    live_json, live_rows = (home / "cron" / "jobs.json").read_bytes(), _rows(home / "cron")
    assert backup.restore_cron_jobs_if_emptied(snap, hermes_home=home)["restored"] is False
    assert (home / "cron" / "jobs.json").read_bytes() == live_json
    assert _rows(home / "cron") == live_rows and a in live_rows


def test_zip_pairs_records_the_identity_it_captured_not_the_one_sampled_before(home, tmp_path,
                                                                                monkeypatch):
    """Prism 268968d0f1f5: the store identity was sampled BEFORE capture() took its lock. A rename
    plus a replacement store at the old path in between archived the replacement under the moved
    store's identity, and the rescan then skipped the moved store: its pair was never archived."""
    from cron import jobs as cj
    from cron import store_pair
    from hermes_cli import backup

    pa, pb = home / "profiles" / "a", home / "profiles" / "b"
    (pa / "cron").mkdir(parents=True)
    with cj.use_cron_store(pa):
        _job(cj, "moved", 2)
    real, raced = store_pair.capture, []

    def capture(h, dest, **kw):
        if not raced:
            raced.append(1)
            pa.rename(pb)
            (pa / "cron").mkdir(parents=True)
            with cj.use_cron_store(pa):
                _job(cj, "replacement", 1)
        return real(h, dest, **kw)

    monkeypatch.setattr(store_pair, "capture", capture)
    out, errors, captured = tmp_path / "out", [], {}
    out.mkdir()
    with zipfile.ZipFile(out / "p.zip", "w") as zf:
        for homes in ([("profiles", "a")], [("profiles", "b")]):  # pass 1, then the rescan
            backup._zip_cron_pairs(zf, home, homes, out / "p.zip",
                                   lambda rel, exc: errors.append((rel, exc)), captured)
        names = set(zf.namelist())
    assert raced and not errors, errors
    assert {"profiles/a/cron/jobs.json", "profiles/b/cron/jobs.json"} <= names, names


def test_zip_pairs_records_the_captured_store_not_the_path_after_the_zip_writes(home, tmp_path,
                                                                                monkeypatch):
    """Prism a398ca30beda: the identity was re-read from the live path AFTER the members were
    written into the zip. A rename + a replacement store at the path while the members were being
    written recorded the REPLACEMENT as archived; once it moved too, the rescan skipped it and its
    pair was never archived (and the store that WAS archived was archived a second time)."""
    from cron import jobs as cj
    from hermes_cli import backup

    pa, pb, pc = (home / "profiles" / n for n in ("a", "b", "c"))
    (pa / "cron").mkdir(parents=True)
    with cj.use_cron_store(pa):
        _job(cj, "archived", 2)
    real, raced = backup._write_zip_file, []

    def write_zip_file(zf, path, arcname):
        real(zf, path, arcname)
        if not raced:  # A captured; while its members are zipped, A -> b and C appears at a
            raced.append(1)
            pa.rename(pb)
            (pa / "cron").mkdir(parents=True)
            with cj.use_cron_store(pa):
                _job(cj, "replacement", 1)

    monkeypatch.setattr(backup, "_write_zip_file", write_zip_file)
    out, errors, captured = tmp_path / "out", [], {}
    out.mkdir()
    with zipfile.ZipFile(out / "p.zip", "w") as zf:
        backup._zip_cron_pairs(zf, home, [("profiles", "a")], out / "p.zip",
                               lambda rel, exc: errors.append((rel, exc)), captured)
        pa.rename(pc)  # C moves away before the rescan
        backup._zip_cron_pairs(zf, home, [("profiles", "b"), ("profiles", "c")], out / "p.zip",
                               lambda rel, exc: errors.append((rel, exc)), captured)
        names = set(zf.namelist())
    assert raced and not errors, errors
    assert "profiles/c/cron/jobs.json" in names, names  # C's pair is in the archive
    assert "profiles/b/cron/jobs.json" not in names, names  # A is archived once, as profiles/a


def test_capture_refuses_when_the_store_is_replaced_while_it_is_read(home, tmp_path, monkeypatch):
    """Prism a398ca30beda (class): capture() reports the identity of the cron directory it read.
    A rename + replacement between its member reads would pair one store's jobs.json with another
    store's db under an identity that names neither, so it refuses instead."""
    from cron import jobs as cj
    from cron import store_pair

    pa = home / "profiles" / "a"
    (pa / "cron").mkdir(parents=True)
    with cj.use_cron_store(pa):
        _job(cj, "a", 1)
    real = store_pair._copy_db

    def copy_db(src, dst):
        pa.rename(home / "profiles" / "b")
        (pa / "cron").mkdir(parents=True)
        with cj.use_cron_store(pa):
            _job(cj, "c", 1)
        return real(src, dst)

    monkeypatch.setattr(store_pair, "_copy_db", copy_db)
    ident = []
    with pytest.raises(store_pair.PairRefused, match="replaced while"):
        store_pair.capture(pa, tmp_path / "dest", identity=ident)
    assert ident == []
    assert not (tmp_path / "dest" / "jobs.json").exists()


def test_capture_reports_the_identity_of_the_directory_it_read(home, tmp_path):
    import os

    from cron import jobs as cj
    from cron import store_pair

    _job(cj, "a", 1)
    ident = []
    assert store_pair.capture(home, tmp_path / "dest", identity=ident)
    st = os.lstat(home / "cron")
    assert ident == [(st.st_dev, st.st_ino)]


@pytest.mark.parametrize("leg", ["hermes_backup", "automatic_full_backup"])
def test_zip_stat_failure_after_a_written_member_aborts(home, tmp_path, monkeypatch, leg):
    """Prism 7edcf5c778ea: the member count was bumped only after the size stat(), so a stat
    failure after jobs.json was already WRITTEN into the zip took the first-member path (skip the
    pair as one error) and published an archive holding jobs.json without its db."""
    import pathlib

    from cron import jobs as cj
    from hermes_cli import backup

    _job(cj, "a", 2)
    real_write, real_stat, written = backup._write_zip_file, pathlib.Path.stat, []

    def write_zip_file(zf, path, arcname):
        real_write(zf, path, arcname)
        if Path(arcname).parent.name == "cron" and Path(arcname).name in ("jobs.json",
                                                                         "runtime_state.db"):
            written.append(Path(path))

    def stat(self, *a, **kw):
        if written and self == written[0]:
            raise OSError("simulated stat failure")
        return real_stat(self, *a, **kw)

    monkeypatch.setattr(backup, "_write_zip_file", write_zip_file)
    monkeypatch.setattr(pathlib.Path, "stat", stat)
    out = tmp_path / "out"
    out.mkdir()
    zpath = out / "b.zip"
    if leg == "hermes_backup":
        with pytest.raises(SystemExit) as ei:
            backup.run_backup(Namespace(output=str(zpath), census_out=None, keep=0))
        assert ei.value.code == 1
    else:
        assert backup._write_full_zip_backup(zpath, home) is None
    assert written
    assert [p.name for p in out.iterdir() if p.suffix == ".zip"] == []


def test_prompt_restore_keeps_a_job_created_before_the_publish(home):
    """Prism 643fd504e41a: restore_cron_prompt_fields_if_degraded read the live jobs.json outside
    the store lock and published that stale document, dropping a job created in between."""
    from cron import jobs as cj
    from hermes_cli import backup

    jid = _job(cj, "brief", 1)
    snap = backup.create_quick_snapshot(hermes_home=home)
    cj.update_job(jid, {"prompt": "brief"})  # degraded: prompt collapsed to the name
    from hermes_cli import backup_cron_prompts
    real, created = backup_cron_prompts._load_cron_jobs_doc, []

    def load(path):
        doc = real(path)
        if not created and backup._quick_snapshot_root(home) in Path(path).parents:
            created.append(_job(cj, "late", 1))  # a sibling create between read and write
        return doc

    backup_cron_prompts._load_cron_jobs_doc = load
    try:
        result = backup_cron_prompts.restore_cron_prompt_fields_if_degraded(snap, hermes_home=home)
    finally:
        backup_cron_prompts._load_cron_jobs_doc = real
    assert created and result and result["prompts"] == 1
    assert cj.get_job(jid)["prompt"] == "p"
    assert cj.get_job(created[0]) is not None
    on_disk = {j["id"] for j in json.loads((home / "cron" / "jobs.json").read_text())["jobs"]}
    assert created[0] in on_disk


# --- the definition records (D5 C1.4) ---------------------------------------------------------

@pytest.fixture
def records_home(home, monkeypatch):
    from cron import jobs as cj
    from cron import runtime_state as rs

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setattr(rs, "overrides_mode", lambda: "only")
    return home, cj, rs


def _store_bytes(cron_dir):
    from cron import runtime_state as rs

    with rs.connect(cron_dir) as con:
        return ([con.execute(f"SELECT * FROM {t}").fetchall() for t in ("job_runtime", "mirror_state", *rs._RECORD_TABLES)],
                {p.name: p.read_bytes() for p in cron_dir.glob("*.json")})


@pytest.mark.parametrize("leg", ["capture", "capture_definitions"])
def test_a_capture_writes_nothing_into_the_store_it_copies(records_home, tmp_path, monkeypatch, leg):
    """A backup of another profile ran that store's mirror flush, in the mode of the process that copies."""
    from cron import store_pair

    home, cj, rs = records_home
    jid = _job(cj, "a", 1)
    cj.pause_job(jid)
    monkeypatch.setattr(rs, "overrides_mode", lambda: "0")
    rs.write_rows(home / "cron", {jid: {"last_status": "newer"}})  # the mirror is behind
    monkeypatch.setenv("HERMES_CRON_MIRROR_INTERVAL_S", "0")
    before = _store_bytes(home / "cron")
    getattr(store_pair, leg)(home, tmp_path / "snap")
    assert _store_bytes(home / "cron") == before


def test_a_paused_copy_holds_the_effective_jobs_all_paused(records_home, tmp_path, monkeypatch):
    """304602b6dc02"""
    from cron import store_pair
    from hermes_cli.backup_keep_host.policy import pause_staged_pair

    home, cj, rs = records_home
    with monkeypatch.context() as m:
        m.setattr(rs, "overrides_mode", lambda: "0")
        a = _job(cj, "a", 1)
    b = _job(cj, "b", 1)  # only in the database
    cj.update_job(a, {"model": "m2", "provider": "p2", "prompt": "v2"})
    (home / "cron" / "retired.json").write_text(json.dumps([{"id": "gone", "retired_at": "2026-12-25T10:00:00Z"}]))
    want = {j["id"]: (j["prompt"], j["model"]) for j in cj.load_jobs()}
    assert set(want) == {a, b}
    stage = tmp_path / "stage"
    store_pair.capture(home, stage / "cron")
    doc = json.loads((stage / "cron" / "jobs.json").read_text())
    doc["jobs"][0]["model"] = "from a PR"  # the override still wins, and its mark stays out of the copy
    doc["jobs"].append({**cj.get_job(a), "id": "gone", "name": "gone"})  # an older file still lists it
    (stage / "cron" / "jobs.json").write_text(json.dumps(doc))
    names = []
    assert pause_staged_pair(stage, names) == ["jobs.json"] and sorted(names) == ["a", "b"]
    copied = json.loads((stage / "cron" / "jobs.json").read_text())["jobs"]
    assert {j["id"]: (j["prompt"], j["model"]) for j in copied} == want
    assert not any(j["enabled"] or rs.STALE_KEY in j for j in copied) and not (stage / "cron" / "runtime_state.db").exists()


@pytest.mark.parametrize("leg", ["export", "capture_fold", "paused_copy"])
def test_a_portable_copy_that_would_lose_a_kept_definition_refuses(records_home, tmp_path, monkeypatch, leg):
    from cron import store_pair
    from hermes_cli.backup_keep_host.policy import pause_staged_pair

    _, cj, _rs = records_home
    profiles, pdir = _profile(tmp_path, monkeypatch)
    with cj.use_cron_store(pdir):
        _job(cj, "stays", 1)
        gone = _job(cj, "gone", 1)
        cj.remove_job(gone)
    before, out = _store_bytes(pdir / "cron"), tmp_path / "out"
    with pytest.raises(ValueError, match=gone):
        if leg == "export":
            profiles.export_profile("p", str(out / "export.tar.gz"))
        elif leg == "capture_fold":
            store_pair.capture(pdir, out, fold=True)
        else:
            store_pair.capture(pdir, out / "cron")
            pause_staged_pair(out, [])
    if leg != "paused_copy":
        assert not out.exists() or not list(out.iterdir())
    assert _store_bytes(pdir / "cron") == before


def test_a_profile_export_ships_no_retirement_and_no_clearance(records_home, tmp_path, monkeypatch):
    """c19b23111b64: neither the records nor a retired.json someone edited ``cleared_at`` into."""
    _, cj, _rs = records_home
    profiles, pdir = _profile(tmp_path, monkeypatch)
    at = "2026-12-25T10:00:00Z"
    with cj.use_cron_store(pdir):
        back = _job(cj, "back", 1)
        listed = pdir / "cron" / "retired.json"
        listed.write_text(json.dumps([{"id": back, "retired_at": at}, {"id": "gone", "retired_at": at, "cleared_at": at}]))
        assert cj.load_jobs() == []
        cj.clear_retired_job(back, by="ace", why="needed")
        kept = listed.read_bytes()
        out = profiles.export_profile("p", str(tmp_path / "export.tar.gz"))
        assert listed.read_bytes() == kept, "only the staged copy is touched"
    with tarfile.open(out) as tf:
        members = {Path(m.name).name: m for m in tf.getmembers() if "/cron/" in m.name}
        jobs = json.loads(tf.extractfile(members["jobs.json"]).read())["jobs"]
    assert [j["id"] for j in jobs] == [back]
    assert "retired.json" not in members and "runtime_state.db" not in members


@pytest.mark.parametrize("mode", ["only", "both", "0"])
@pytest.mark.parametrize("database,id_map", [(True, False), (False, False), (False, True)])
def test_an_export_refuses_an_entry_no_load_has_recorded(records_home, tmp_path, monkeypatch, mode, database, id_map):
    """6a26076408a6: the archive had the job and not the entry that retires it. Mode ``0`` runs the job."""
    _, cj, rs = records_home
    profiles, pdir = _profile(tmp_path, monkeypatch)
    monkeypatch.setattr(rs, "overrides_mode", lambda: "0")
    with cj.use_cron_store(pdir):
        jid = _job(cj, "listed", 1)
    if not database:
        rs.drop_database(pdir / "cron")
    if id_map:  # ffcdc0fabd69: load_jobs reads this shape too
        jobs_json = pdir / "cron" / "jobs.json"
        jobs_json.write_text(json.dumps({"jobs": {j.pop("id"): j for j in json.loads(jobs_json.read_text())["jobs"]}}))
    (pdir / "cron" / "retired.json").write_text(json.dumps([{"id": jid, "retired_at": "2036-12-25T10:00:00Z"}]))
    monkeypatch.setattr(rs, "overrides_mode", lambda: mode)
    before, out = {p.name: p.read_bytes() for p in (pdir / "cron").glob("*.json")}, tmp_path / "export.tar.gz"
    if mode == "0":
        profiles.export_profile("p", str(out))
        with tarfile.open(out) as tf:
            member = next(m for m in tf.getmembers() if m.name.endswith("cron/jobs.json"))
            jobs = json.loads(tf.extractfile(member).read())["jobs"]
            assert (list(jobs) if id_map else [j["id"] for j in jobs]) == [jid]
        return
    with pytest.raises(ValueError, match=f"retires job.*{jid}"):
        profiles.export_profile("p", str(out))
    assert not out.exists() and {p.name: p.read_bytes() for p in (pdir / "cron").glob("*.json")} == before


@pytest.mark.parametrize("mode", ["both", "0"])
def test_an_import_refuses_to_drop_a_clear_its_retired_json_needs(records_home, tmp_path, monkeypatch, mode):
    """ffcdc0fabd69: the first load of the imported profile retired the job again."""
    _, cj, rs = records_home
    profiles, _ = _profile(tmp_path, monkeypatch)
    monkeypatch.setattr(profiles, "get_profile_dir", lambda n: tmp_path / "profiles" / n)
    src = tmp_path / "src" / "q"
    (src / "cron").mkdir(parents=True)
    listed = src / "cron" / "retired.json"
    with cj.use_cron_store(src):
        monkeypatch.setattr(rs, "overrides_mode", lambda: "both")
        jid = _job(cj, "back", 1)
        cj.load_jobs()
        listed.write_text(json.dumps([{"id": jid, "retired_at": "2026-12-25T10:00:00Z"}]))
        assert cj.load_jobs() == [] and cj.clear_retired_job(jid, by="ace", why="w")
        assert [j["id"] for j in cj.load_jobs()] == [jid]

    def archive():
        with tarfile.open(tmp_path / "q.tar.gz", "w:gz") as tf:
            tf.add(src, "q")
        return str(tmp_path / "q.tar.gz")
    monkeypatch.setattr(rs, "overrides_mode", lambda: mode)
    with pytest.raises(ValueError, match=f"lists job.*{jid}"):
        profiles.import_profile(archive())
    assert not profiles.get_profile_dir("q").exists()
    listed.write_text("[]")
    imported = profiles.import_profile(archive())
    monkeypatch.setattr(rs, "overrides_mode", lambda: "both")
    with cj.use_cron_store(imported):
        assert [j["id"] for j in cj.load_jobs()] == [jid]

def _records(cron_dir):
    con = sqlite3.connect(f"{(Path(cron_dir) / 'runtime_state.db').resolve().as_uri()}?mode=ro", uri=True)
    try:
        return {t: sorted(con.execute(f"SELECT * FROM {t}").fetchall(), key=str)
                for t in ("job_override", "job_local", "job_retired")}
    finally:
        con.close()


def test_override_records_are_in_the_backup_and_the_restore(home, tmp_path, monkeypatch):
    """t_a2471a11: overrides, local jobs and retirements live only in the database in mode ``only``."""
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    a, b, c = (_job(cj, n, 1) for n in "abc")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    cj.pause_job(a, reason="r")
    cj.remove_job(b)
    _job(cj, "local", 0)
    want, shown = _records(home / "cron"), cj.load_jobs()
    assert all(want.values())
    store_pair.capture(home, tmp_path / "snap")
    assert _records(tmp_path / "snap") == want
    cj.resume_job(a)
    store_pair.restore(tmp_path / "snap", home)
    assert _records(home / "cron") == want and cj.load_jobs() == shown

    # a json-only copy replaces what the database said, except that a retired job stays retired
    (tmp_path / "snap" / "runtime_state.db").unlink()
    store_pair.restore(tmp_path / "snap", home)
    assert {j["id"]: j["enabled"] for j in cj.load_jobs()} == {a: True, c: True}
    after = _records(home / "cron")
    assert after["job_override"] == [] and after["job_retired"] == want["job_retired"]
    assert [r[0] for r in after["job_local"]] == [b], "a clear can still bring the retired job back"
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "0")
    doc = {"jobs": [j for j in json.loads((home / "cron" / "jobs.json").read_text())["jobs"] if j["id"] != b]}
    (tmp_path / "snap" / "jobs.json").write_text(json.dumps(doc))
    store_pair.restore(tmp_path / "snap", home)
    assert cj.get_job(b) is None
    assert cj.clear_retired_job(b, by="ace", why="w") and cj.get_job(b)["name"] == "b"


_ONLY_ENV = "HERMES_CRON_DEFINITIONS_ONLY=1\nHERMES_CRON_OVERRIDES=only\n"


# No dashboard case without the switch: that store is in mode 0, where a load folds the records.
@pytest.mark.parametrize(
    ("leg", "env"),
    [
        ("capture", _ONLY_ENV),
        ("capture", ""),
        ("capture_definitions", _ONLY_ENV),
        ("capture_definitions", ""),
        ("dashboard", _ONLY_ENV),
    ],
)
def test_another_profiles_process_leaves_its_records_alone(tmp_path, monkeypatch, env, leg):
    """t_a2471a11: profile p runs in ``only``; this process belongs to the default profile, switch unset."""
    from cron import jobs as cj
    from cron import store_pair

    _, pdir = _profile(tmp_path, monkeypatch)
    launch = os.environ["HERMES_HOME"]
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_HOME", str(pdir))
    with cj.use_cron_store(pdir):
        jid = _job(cj, "a", 1)
        monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
        cj.pause_job(jid, reason="r")
        cj.maybe_flush_runtime_mirror(force=True)
    monkeypatch.setenv("HERMES_HOME", launch)
    monkeypatch.delenv("HERMES_CRON_OVERRIDES")
    monkeypatch.delenv("HERMES_CRON_DEFINITIONS_ONLY")
    (pdir / ".env").write_text(env)
    files = {n: (pdir / "cron" / n).read_bytes() for n in ("jobs.json", "jobs.runtime.json")}
    want = _records(pdir / "cron")
    assert want["job_override"]

    if leg == "dashboard":
        with cj.use_cron_store(pdir):
            assert [j["enabled"] for j in cj.load_jobs()] == [False]
    else:
        getattr(store_pair, leg)(pdir, tmp_path / "snap")
    assert _records(pdir / "cron") == want
    assert {n: (pdir / "cron" / n).read_bytes() for n in files} == files


@pytest.mark.parametrize("leg", ["pair", "remove"])
@pytest.mark.parametrize("value", ["only", "0"])
def test_no_restore_brings_back_a_job_retired_since(home, tmp_path, monkeypatch, leg, value):
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    gone, back, stays = (_job(cj, n, 1) for n in ("gone", "back", "stays"))
    cj.remove_job(back)
    cj.pause_job(gone, reason="only in the older copy")
    store_pair.capture(home, tmp_path / "snap")
    cj.resume_job(gone)
    cj.clear_retired_job(back, by="ace", why="w")
    cj.update_job(gone, {"prompt": "v2"})
    cj.remove_job(gone)
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", value)
    if leg == "remove":
        store_pair.remove(home)
        assert cj.load_jobs() == []
    store_pair.restore(tmp_path / "snap", home)
    assert {j["id"] for j in cj.load_jobs()} == {back, stays} and cj.get_job(gone) is None
    cj.clear_retired_job(gone, by="ace", why="w")
    assert (cj.get_job(gone)["prompt"], cj.get_job(gone)["enabled"]) == ("v2", True)


def test_remove_without_a_retirement_deletes_both_halves(home):
    from cron import jobs as cj
    from cron import store_pair

    _job(cj, "a", 1)
    assert (home / "cron" / "runtime_state.db").exists()
    store_pair.remove(home)
    assert not (home / "cron" / "runtime_state.db").exists() and not (home / "cron" / "jobs.json").exists()


@pytest.mark.parametrize("mode", ["0", "both", "only"])
def test_a_removed_store_loads_empty_and_takes_a_new_job(home, monkeypatch, mode):
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
    _job(cj, "old", 1)
    cj.maybe_flush_runtime_mirror(force=True)
    assert (home / "cron" / "jobs.runtime.json").exists()
    store_pair.remove(home)
    assert cj.load_jobs() == []
    _job(cj, "new", 0)
    assert [j["name"] for j in cj.load_jobs()] == ["new"]


@pytest.mark.parametrize("journal", ["wal", "delete"])
def test_remove_refuses_locked_database(home, journal):
    from cron import store_pair

    db = home / "cron/runtime_state.db"
    jobs = home / "cron/jobs.json"
    jobs.write_text('{"jobs": []}')
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(f"PRAGMA journal_mode={journal}").fetchone()[0] == journal
        conn.execute("CREATE TABLE sample(x)")
        conn.execute("BEGIN EXCLUSIVE")
        with pytest.raises(store_pair.PairRefused):
            store_pair.remove(home)
        assert db.exists() and jobs.exists()
    finally:
        conn.close()
    db.write_bytes(b"not a database")
    store_pair.remove(home)
    assert not db.exists() and not jobs.exists()


@contextlib.contextmanager
def _held_by_another_process(db, journal, begin):
    from cron import runtime_state as rs

    rs.release_anchor(db.parent)
    code = ("import sqlite3, sys\n"
            "con = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "assert con.execute(f'PRAGMA journal_mode={sys.argv[2]}').fetchone()[0] == sys.argv[2]\n"
            "con.execute(sys.argv[3])\n"
            "con.execute('SELECT * FROM job_runtime').fetchall()\n"
            "print('held', flush=True)\n"
            "sys.stdin.read()\n")
    proc = subprocess.Popen([sys.executable, "-c", code, str(db), journal, begin],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline() == "held\n"
        yield proc.pid
    finally:
        proc.kill()
        proc.communicate()


@pytest.mark.parametrize("locked", ["before", "after_the_check"])
@pytest.mark.parametrize("with_db", [True, False])
@pytest.mark.parametrize("journal,begin", [("delete", "BEGIN"), ("wal", "BEGIN IMMEDIATE")])
def test_a_restore_refuses_a_database_another_process_keeps_locked(home, tmp_path, monkeypatch, caplog, journal, begin,
                                                                   with_db, locked):
    """The page copy retried a locked database for ever, and so did the roll back after it."""
    from cron import jobs as cj
    from cron import runtime_state as rs
    from cron import store_pair

    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 1.0, raising=False)
    if locked == "after_the_check":
        monkeypatch.setattr(store_pair, "_refuse_held_db", lambda *_: None, raising=False)
    jid = _job(cj, "a", 1)
    store_pair.capture(home, tmp_path / "snap")
    if not with_db:
        (tmp_path / "snap/runtime_state.db").unlink()
    cj.mark_job_run(jid, True)
    raised = []

    def run():
        try:
            store_pair.restore(tmp_path / "snap", home)
        except Exception as exc:
            raised.append(exc)

    db, jobs = home / "cron/runtime_state.db", home / "cron/jobs.json"
    with _held_by_another_process(db, journal, begin) as pid:
        before = jobs.read_bytes(), _rows(home / "cron")
        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(60)
        assert not thread.is_alive(), "still waiting for the lock"
        assert isinstance(raised[0], store_pair.PairRefused)
        assert f"PID {pid} " in (str(raised[0]) if locked == "before" else caplog.text)
        assert (jobs.read_bytes(), _rows(home / "cron")) == before
    assert cj.get_job(jid)["repeat"]["completed"] == 2
    store_pair.restore(tmp_path / "snap", home)
    assert cj.get_job(jid)["name"] == "a"


def _stage(db, entries, gen="torn", published=1.0):
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.executemany("INSERT INTO pending_runtime(gen, job_id, fields, staged_at, published_at)"
                        " VALUES (?,?,CAST(? AS TEXT),1.0,?)",
                        [(gen, jid, text, published) for jid, text in entries.items()])
        con.commit()


def test_a_lock_refusal_does_not_need_the_name_of_the_holder(home, tmp_path, monkeypatch):
    from cron import jobs as cj
    from cron import runtime_state as rs
    from cron import store_pair

    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 0.2)
    _job(cj, "a", 1)
    store_pair.capture(home, tmp_path / "snap")
    (home / "config.yaml").write_text("persistence:\n  provider: nope\n")
    with _held_by_another_process(home / "cron/runtime_state.db", "wal", "BEGIN IMMEDIATE"):
        with pytest.raises(store_pair.PairRefused, match="could not be named"):
            store_pair.restore(tmp_path / "snap", home)


@pytest.mark.parametrize("text", ["{bad", "[1]", b"\xff", '{"a":' * 200_000], ids=["bad", "list", "not_utf8", "deep"])
@pytest.mark.parametrize("leg", ["restore", "json_only", "db_failed", "backup_too", "paused_import", "remove"])
def test_an_unreadable_staged_row_is_dropped_alone(home, tmp_path, monkeypatch, caplog, leg, text):
    from cron import jobs as cj
    from cron import store_pair
    from hermes_cli.backup_keep_host.policy import pause_staged_pair

    torn, good = _job(cj, "torn", 1), _job(cj, "good", 1)
    cj.maybe_flush_runtime_mirror(force=True)  # a json-only copy has the counts
    db, snap = home / "cron/runtime_state.db", tmp_path / "snap"
    if leg not in ("backup_too", "paused_import"):
        store_pair.capture(home, snap)
    row = {**_rows(home / "cron")[good], "repeat.completed": 7}
    _stage(db, {torn: text, good: json.dumps(row)})
    if leg in ("backup_too", "paused_import"):
        store_pair.capture(home, snap)
    if leg in ("json_only", "db_failed"):
        (snap / "runtime_state.db").unlink()

    if leg == "remove":
        store_pair.remove(home)
        assert cj.load_jobs() == [] and not db.exists()
    elif leg == "paused_import":
        store_pair.restore_members({n: (lambda n=n: open(snap / n, "rb")) for n in store_pair.PAIR_NAMES}, home,
                                   prepare=lambda stage: pause_staged_pair(stage, []))
    else:
        store_pair.restore(snap, home, db_failed=leg == "db_failed")
    assert f"left out the unreadable staged row of cron job {torn}" in caplog.text
    want = {"remove": {}, **dict.fromkeys(("restore", "json_only"), {"torn": 1, "good": 1})}
    assert {j["name"]: j["repeat"]["completed"] for j in cj.load_jobs()} == want.get(leg, {"torn": 1, "good": 7})


def _pending(db):
    with contextlib.closing(sqlite3.connect(db)) as con:
        return sorted(con.execute("SELECT gen, job_id, fields, published_at FROM pending_runtime"))


@pytest.mark.parametrize("fails", ["copy", "publish"])
@pytest.mark.parametrize("leg", ["restore", "json_only", "db_failed", "remove"])
def test_a_refused_restore_keeps_the_unreadable_staged_entry(home, tmp_path, monkeypatch, leg, fails):
    """The entry is what makes a load refuse the store: a pause or a removal can be behind it."""
    from cron import jobs as cj
    from cron import store_pair

    jid = _job(cj, "a", 1)
    db, jobs, snap = home / "cron/runtime_state.db", home / "cron/jobs.json", tmp_path / "snap"
    store_pair.capture(home, snap)
    if leg != "restore":
        (snap / "runtime_state.db").unlink()
    _stage(db, {"": "{bad", jid: json.dumps(_rows(home / "cron")[jid])})
    with contextlib.closing(sqlite3.connect(db)) as con:  # what makes a removal go through a restore
        con.execute("INSERT INTO job_retired(job_id, actor, at, reason) VALUES ('gone', 'ace', '2026-12-29', 'w')")
        con.commit()
    jobs.write_text(json.dumps({**json.loads(jobs.read_text()), "runtime_gen": "torn"}))
    before = _pending(db), jobs.read_bytes()

    def refuse(*_a):
        raise PermissionError("read-only")

    with monkeypatch.context() as m:
        if fails == "copy":
            m.setattr(store_pair, "_copy_db", lambda *_a: False)
        else:
            m.setattr(store_pair, "_publish_jobs", refuse)
        with pytest.raises((store_pair.PairRefused, PermissionError)):
            store_pair.remove(home) if leg == "remove" else store_pair.restore(snap, home, db_failed=leg == "db_failed")
    assert (_pending(db), jobs.read_bytes()) == before


@pytest.mark.parametrize("text", ["{bad", b"\xff"])
@pytest.mark.parametrize("leg", ["restore", "json_only", "db_failed"])
def test_a_restore_killed_before_the_rename_leaves_a_store_a_load_refuses(home, tmp_path, monkeypatch, leg, text):
    """Without the entry a load would run the old jobs.json with half of the save it names."""
    from cron import jobs as cj
    from cron import store_pair

    jid = _job(cj, "a", 1)
    db, jobs, snap = home / "cron/runtime_state.db", home / "cron/jobs.json", tmp_path / "snap"
    store_pair.capture(home, snap)
    if leg != "restore":
        (snap / "runtime_state.db").unlink()
    _stage(db, {"": text, jid: json.dumps(_rows(home / "cron")[jid])})
    jobs.write_text(json.dumps({**json.loads(jobs.read_text()), "runtime_gen": "torn"}))

    def killed(*_a, **_k):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(store_pair, "_publish_jobs", killed)
        m.setattr(store_pair, "_roll_back", lambda *_a, **_k: None)
        with pytest.raises(KeyboardInterrupt):
            store_pair.restore(snap, home, db_failed=leg == "db_failed")
    with pytest.raises((ValueError, sqlite3.Error)):
        cj.load_jobs()
    store_pair.restore(snap, home, db_failed=leg == "db_failed")
    assert [j["id"] for j in cj.load_jobs()] == [jid] and _pending(db) == []


def test_a_busy_first_look_does_not_drop_entries_without_a_copy(home, tmp_path, monkeypatch):
    from cron import jobs as cj
    from cron import runtime_state as rs
    from cron import store_pair

    jid = _job(cj, "a", 1)
    db = home / "cron/runtime_state.db"
    store_pair.capture_definitions(home, tmp_path / "snap")
    _stage(db, {jid: "{bad"})
    before, real, looks = _pending(db), rs.has_unreadable_pending, []

    def look(path):
        looks.append(path)
        return len(looks) > 1 and real(path)

    def refuse(*_a):
        raise PermissionError("read-only")

    monkeypatch.setattr(rs, "has_unreadable_pending", look)
    monkeypatch.setattr(store_pair, "_publish_jobs", refuse)
    with pytest.raises(PermissionError):
        store_pair.restore(tmp_path / "snap", home, db_failed=True)
    assert _pending(db) == before


def test_a_utf16_backup_keeps_its_staged_rows(home, tmp_path, caplog):
    from cron import jobs as cj
    from cron import store_pair

    jid = _job(cj, "a", 1)
    snap = tmp_path / "snap"
    store_pair.capture(home, snap)
    _stage(snap / "runtime_state.db", {jid: json.dumps({**_rows(home / "cron")[jid], "repeat.completed": 7})})
    with contextlib.closing(sqlite3.connect(snap / "runtime_state.db")) as con:
        script = "\n".join(con.iterdump())
    (snap / "runtime_state.db").unlink()
    with contextlib.closing(sqlite3.connect(snap / "runtime_state.db")) as con:
        con.execute("PRAGMA encoding='UTF-16le'")
        con.executescript(script)
        assert con.execute("PRAGMA encoding").fetchone() == ("UTF-16le",)
    store_pair.restore(snap, home)
    assert cj.get_job(jid)["repeat"]["completed"] == 7 and "unreadable" not in caplog.text


def test_an_unreadable_base_nobody_reads_does_not_drop_its_entry(home, tmp_path, caplog):
    """Only a staged row is merged with its base; a retirement and a deletion are not."""
    from cron import jobs as cj
    from cron import store_pair

    kept, gone, deleted = _job(cj, "kept", 1), _job(cj, "gone", 1), _job(cj, "deleted", 1)
    db, jobs = home / "cron/runtime_state.db", home / "cron/jobs.json"
    store_pair.capture(home, tmp_path / "snap")
    plan = {"actor": "ace", "retire": {gone: cj.get_job(gone)}, "supersede": [], "local": {}, "clear": []}
    _stage(db, {"": json.dumps(plan), deleted: None})
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.execute("UPDATE pending_runtime SET base='{bad'")
        con.commit()
    jobs.write_text(json.dumps({**json.loads(jobs.read_text()), "runtime_gen": "torn"}))
    store_pair.restore(tmp_path / "snap", home)
    assert "left out the unreadable" not in caplog.text
    with contextlib.closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT job_id FROM job_retired").fetchall() == [(gone,)]
    assert kept in _rows(home / "cron")


BAD_PLAN = '{"actor":"ace","retire":null,"supersede":[],"local":{},"clear":[]}'


@pytest.mark.parametrize("text", ["{bad", "{}", None, BAD_PLAN])
@pytest.mark.parametrize("named", [True, False])
def test_dropping_unreadable_record_changes_commits_nothing_new(home, tmp_path, caplog, named, text):
    """The commit marker of a save with record changes does not count, only the jobs.json that names it."""
    from cron import jobs as cj
    from cron import store_pair

    jid = _job(cj, "a", 1)
    store_pair.capture_definitions(home, tmp_path / "snap")
    row = {**_rows(home / "cron")[jid], "repeat.completed": 7}
    _stage(home / "cron/runtime_state.db", {"": text, jid: json.dumps(row)})
    if named:
        jobs = home / "cron/jobs.json"
        jobs.write_text(json.dumps({**json.loads(jobs.read_text()), "runtime_gen": "torn"}))
    store_pair.restore(tmp_path / "snap", home, db_failed=True)
    assert "removed jobs may come back" in caplog.text
    assert cj.get_job(jid)["repeat"]["completed"] == (7 if named else 1)


def _damage(db, how):
    """Break the file: ``pages`` (or a slice of it) keeps the schema readable, ``cut`` and ``garbage`` do not."""
    from cron import runtime_state as rs

    rs.release_anchor(db.parent)
    con = sqlite3.connect(db)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    data = bytearray(db.read_bytes())
    if how == "cut":
        del data[len(data) // 2:]
    elif how == "garbage":
        data = b"not a database " * 999
    else:
        bad = slice(4096, len(data)) if how == "pages" else how
        data[bad] = b"\xff" * (bad.stop - bad.start)
    db.write_bytes(data)


@pytest.mark.parametrize("how", ["pages", "cut", "garbage"])
@pytest.mark.parametrize("leg", ["snapshot", "snapshot_no_db", "snapshot_db_failed", "import"])
def test_restore_and_import_repair_a_damaged_database(home, tmp_path, monkeypatch, leg, how):
    """#1971 F1: the restore read the live database first, so a damaged one stopped it and every file after it."""
    import hermes_cli.gateway as gw
    from cron import jobs as cj
    from hermes_cli import backup

    monkeypatch.setattr("hermes_cli.gateway_setup_service.ensure_gateway_service", lambda **kw: True)
    monkeypatch.setattr(gw, "_is_service_running", lambda: True)
    (home / "config.yaml").write_text("model: {}\n")
    jid = _job(cj, "saved", 3)
    cj.maybe_flush_runtime_mirror(force=True)
    if leg == "import":
        backup.run_backup(Namespace(output=str(tmp_path / "b.zip")))
    else:
        snap = backup.create_quick_snapshot(hermes_home=home)
        if leg != "snapshot":
            sdir = backup._quick_snapshot_root(home) / snap
            (sdir / "cron/runtime_state.db").unlink()
            meta = json.loads((sdir / "manifest.json").read_text())
            meta["files"].pop("cron/runtime_state.db")
            if leg == "snapshot_db_failed":
                meta["failed_dbs"] = ["cron/runtime_state.db"]
            (sdir / "manifest.json").write_text(json.dumps(meta))
    cj.mark_job_run(jid, True)
    (home / "config.yaml").write_text("model: {changed: 1}\n")
    _damage(home / "cron/runtime_state.db", how)

    if leg == "import":
        assert not backup.run_import(Namespace(zipfile=str(tmp_path / "b.zip"), force=True))
    else:
        assert backup.restore_quick_snapshot(snap, hermes_home=home)
    assert (home / "config.yaml").read_text() == "model: {}\n"
    assert [(j["name"], j["repeat"]["completed"]) for j in cj.load_jobs()] == [("saved", 3)]
    cj.mark_job_run(jid, True)
    assert cj.get_job(jid)["repeat"]["completed"] == 4


def _damage_table(db, name):
    """Break the first page of one table or index only."""
    con = sqlite3.connect(db)
    page, = con.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (name,)).fetchone()
    size, = con.execute("PRAGMA page_size").fetchone()
    con.close()
    _damage(db, slice((page - 1) * size, page * size))


@pytest.mark.parametrize("removed_first", [False, True])
@pytest.mark.parametrize("table", ["job_runtime", "job_local", "pending_runtime"])
@pytest.mark.parametrize("with_db", [True, False])
def test_a_repairing_restore_keeps_the_removals_it_can_read(home, tmp_path, monkeypatch, with_db, table, removed_first):
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    gone, stays = _job(cj, "gone", 1), _job(cj, "stays", 1)
    cj.maybe_flush_runtime_mirror(force=True)
    store_pair.capture(home, tmp_path / "snap")
    if not with_db:
        # The records-only jobs are in the database; a json-only source needs them in the file.
        (tmp_path / "snap/jobs.json").write_text(json.dumps({"jobs": cj.load_jobs()}))
        (tmp_path / "snap/runtime_state.db").unlink()
    cj.remove_job(gone)
    _damage_table(home / "cron/runtime_state.db", table)
    if removed_first:
        store_pair.remove(home)
        assert cj.load_jobs() == []
    store_pair.restore(tmp_path / "snap", home)
    assert {j["id"] for j in cj.load_jobs()} == {stays}


def test_a_repair_without_a_saved_database_keeps_the_rows_it_can_read(home, tmp_path, monkeypatch):
    """The snapshot could not copy the database, so the live rows are the only run history there is."""
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    jid = _job(cj, "a", 1)
    cj.maybe_flush_runtime_mirror(force=True)
    store_pair.capture_definitions(home, tmp_path / "snap")
    cj.mark_job_run(jid, True)
    _damage_table(home / "cron/runtime_state.db", "idx_occ_open")
    (home / "cron/jobs.runtime.json").unlink()
    store_pair.restore(tmp_path / "snap", home, db_failed=True)
    assert cj.get_job(jid)["repeat"]["completed"] == 2
    cj.mark_job_run(jid, True)
    assert cj.get_job(jid)["repeat"]["completed"] == 3


def test_a_repair_cut_short_keeps_history_only_the_mirror_has(home, tmp_path, monkeypatch):
    """Every state a kill can leave between the first swap and the new jobs.json still counts the runs."""
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    old = _job(cj, "old", 1)
    store_pair.capture(home, tmp_path / "snap")
    new = _job(cj, "new", 2)
    cj.maybe_flush_runtime_mirror(force=True)
    db = home / "cron/runtime_state.db"
    with contextlib.closing(sqlite3.connect(db)) as con:
        con.execute("DELETE FROM job_runtime WHERE job_id=?", (new,))
        con.commit()
    _damage_table(db, "idx_occ_open")
    states = []

    def keep():
        states.append(tmp_path / f"state{len(states)}")
        shutil.copytree(home, states[-1])

    def around(real):
        def run(*args):
            if states:  # before the first swap the database is still the damaged one
                keep()
            result = real(*args)
            keep()
            return result
        return run

    monkeypatch.setattr(store_pair, "_restore_db", around(store_pair._restore_db))
    monkeypatch.setattr(store_pair, "_publish_jobs", lambda *a: keep())
    store_pair.restore(tmp_path / "snap", home)
    for state in states:
        with cj.use_cron_store(state):
            assert {j["id"]: j["repeat"]["completed"] for j in cj.load_jobs()} == {old: 1, new: 2}, state.name


@pytest.mark.parametrize("removed_first", [False, True])
@pytest.mark.parametrize("table", ["job_local", "job_runtime"])
def test_a_repair_keeps_a_removal_only_jobs_json_committed(home, tmp_path, monkeypatch, table, removed_first):
    """A save killed after the new jobs.json landed: the removal is still a staged row in the damaged database."""
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "both")
    gone = _job(cj, "gone", 1)
    store_pair.capture(home, tmp_path / "snap")

    states = tmp_path / "killed"
    real = cj._publish_jobs_json

    def publish(*args, **kw):
        landed = real(*args, **kw)
        shutil.copytree(home, states)  # what a kill right after the rename leaves
        return landed

    monkeypatch.setattr(cj, "_publish_jobs_json", publish)
    cj.save_jobs([], replace=True, removed_ids={gone})
    monkeypatch.setattr(cj, "_publish_jobs_json", real)
    db = states / "cron/runtime_state.db"
    with contextlib.closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT * FROM job_retired").fetchall() == []
        assert con.execute("SELECT 1 FROM pending_runtime").fetchone()
    _damage_table(db, table)
    if removed_first:
        store_pair.remove(states)
    store_pair.restore(tmp_path / "snap", states)
    with cj.use_cron_store(states):
        assert cj.load_jobs() == []


def test_a_repair_leaves_out_only_the_row_that_breaks_a_rule(home, tmp_path, monkeypatch):
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    gone, stays = _job(cj, "gone", 1), _job(cj, "stays", 1)
    store_pair.capture(home, tmp_path / "snap")
    cj.remove_job(gone)
    with contextlib.closing(sqlite3.connect(home / "cron/runtime_state.db")) as con:
        con.execute("PRAGMA ignore_check_constraints=ON")
        con.executemany("INSERT INTO occurrences(id, job_id, due_at, cause, state, schedule_key,"
                        " created_at, updated_at) VALUES (?,?,?,'manual',?,'k','2026-01-01','2026-01-01')",
                        [("good", stays, "2026-01-01T00:00:00+00:00", "done"),
                         ("bad", stays, "2026-01-02T00:00:00+00:00", "dxe")])
        con.commit()
    store_pair.restore(tmp_path / "snap", home)
    assert {j["id"] for j in cj.load_jobs()} == {stays}
    cj.mark_job_run(stays, True)
    assert cj.get_job(stays)["repeat"]["completed"] == 2


def test_a_repair_without_a_saved_database_keeps_run_counts_only_the_file_has(home, tmp_path):
    """Merged file: jobs.json is the last copy of the counts once their table is damaged."""
    from cron import jobs as cj
    from cron import store_pair

    jid = _job(cj, "a", 1)
    cj.maybe_flush_runtime_mirror(force=True)
    store_pair.capture_definitions(home, tmp_path / "snap")
    cj.mark_job_run(jid, True)
    cj.maybe_flush_runtime_mirror(force=True)
    _damage_table(home / "cron/runtime_state.db", "job_runtime")
    store_pair.restore(tmp_path / "snap", home, db_failed=True)
    assert cj.get_job(jid)["repeat"]["completed"] == 2


@pytest.mark.parametrize("leg", ["remove", "restore"])
def test_a_passing_error_while_salvaging_refuses(home, tmp_path, monkeypatch, leg):
    """A lock or read error says nothing about the removals behind it, so they are not dropped."""
    from cron import jobs as cj
    from cron import runtime_state as rs
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    gone = _job(cj, "gone", 1)
    store_pair.capture(home, tmp_path / "snap")
    cj.remove_job(gone)
    db = home / "cron/runtime_state.db"
    _damage_table(db, "job_local")
    before = db.read_bytes()

    @contextlib.contextmanager
    def busy(*_a, **_kw):
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc
        yield

    real = store_pair._salvage

    def salvage(*args):
        with monkeypatch.context() as m:
            m.setattr(rs, "reading", busy)
            return real(*args)

    monkeypatch.setattr(store_pair, "_salvage", salvage)
    with pytest.raises(store_pair.PairRefused, match="locked"):
        store_pair.remove(home) if leg == "remove" else store_pair.restore(tmp_path / "snap", home)
    assert db.read_bytes() == before
    monkeypatch.setattr(store_pair, "_salvage", real)
    store_pair.restore(tmp_path / "snap", home)
    assert cj.load_jobs() == []


@pytest.mark.parametrize("with_db", [True, False])
def test_a_repair_that_cannot_publish_keeps_the_definitions_it_can_read(home, tmp_path, monkeypatch, with_db):
    """With records only, a job made since the backup is defined in the damaged database and nowhere else."""
    from cron import jobs as cj
    from cron import store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    _job(cj, "old", 1)
    store_pair.capture(home, tmp_path / "snap")
    if not with_db:
        (tmp_path / "snap/runtime_state.db").unlink()
    _job(cj, "new", 1)
    _damage_table(home / "cron/runtime_state.db", "job_runtime")

    def refuse(*_a):
        raise PermissionError("read-only")

    with monkeypatch.context() as m:
        m.setattr(store_pair, "_publish_jobs", refuse)
        with pytest.raises(PermissionError):
            store_pair.restore(tmp_path / "snap", home)
    assert {j["name"] for j in cj.load_jobs()} == {"old", "new"}


def test_a_prepared_import_refuses_an_empty_database_file(home):
    """``--routines-paused`` opens the staged store before the restore checks it."""
    import io

    from cron import jobs as cj
    from cron import store_pair

    _job(cj, "a", 2)
    opened = []
    with pytest.raises(store_pair.PairRefused):
        store_pair.restore_members({"jobs.json": lambda: io.BytesIO(b'{"jobs": []}'),
                                    "runtime_state.db": lambda: io.BytesIO(b"")}, home, prepare=opened.append)
    assert not opened and [j["repeat"]["completed"] for j in cj.load_jobs()] == [2]


@pytest.mark.parametrize("live_damaged", [True, False])
def test_restore_refuses_an_empty_database_file(home, tmp_path, live_damaged):
    from cron import jobs as cj
    from cron import store_pair

    _job(cj, "a", 2)
    store_pair.capture(home, tmp_path / "snap")
    (tmp_path / "snap/runtime_state.db").write_bytes(b"")
    if live_damaged:
        _damage(home / "cron/runtime_state.db", "pages")
    before = (home / "cron/runtime_state.db").read_bytes()
    with pytest.raises(store_pair.PairRefused):
        store_pair.restore(tmp_path / "snap", home)
    if live_damaged:
        assert (home / "cron/runtime_state.db").read_bytes() == before
    else:
        assert [j["repeat"]["completed"] for j in cj.load_jobs()] == [2]


@pytest.mark.parametrize("how", ["pages", "cut", "garbage"])
def test_a_refused_restore_leaves_a_damaged_database_as_it_was(home, tmp_path, how):
    from cron import jobs as cj
    from cron import store_pair

    _job(cj, "a", 1)
    store_pair.capture(home, tmp_path / "snap")
    _damage(tmp_path / "snap/runtime_state.db", "pages")
    _damage(home / "cron/runtime_state.db", how)
    before = (home / "cron/runtime_state.db").read_bytes()
    with pytest.raises(store_pair.PairRefused):
        store_pair.restore(tmp_path / "snap", home)
    assert (home / "cron/runtime_state.db").read_bytes() == before


@pytest.mark.parametrize("how", ["pages", "cut", "garbage"])
def test_remove_takes_a_damaged_database(home, how):
    """#1971 F2: only "not a database" was let through; a malformed image was refused every time."""
    from cron import jobs as cj
    from cron import store_pair

    _job(cj, "old", 1)
    _damage(home / "cron/runtime_state.db", how)
    store_pair.remove(home)
    assert not (home / "cron/runtime_state.db").exists() and not (home / "cron/jobs.json").exists()
    _job(cj, "new", 0)
    assert [j["name"] for j in cj.load_jobs()] == ["new"]


def test_restore_without_db_ignores_old_mirror(home, tmp_path, monkeypatch):
    from cron import jobs as cj, runtime_state as rs, store_pair

    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")
    live = home / "cron"
    j, k = (_job(cj, n, 1) for n in "jk")
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
    cj.maybe_flush_runtime_mirror(force=True)
    mirror = live / rs.RUNTIME_MIRROR_NAME
    assert {job["id"] for job in json.loads(mirror.read_bytes())["jobs"]} == {j, k}
    store_pair._unlink_created_db(rs.db_path(live))
    snap = tmp_path / "backup"
    snap.mkdir()
    kept = [job for job in json.loads((live / "jobs.json").read_bytes())["jobs"] if job["id"] == k]
    (snap / "jobs.json").write_text(json.dumps({"jobs": kept}))
    store_pair.restore(snap, home)
    assert [(job["id"], job.get("last_run_at")) for job in cj.load_jobs()] == [(k, None)]
    cj.maybe_flush_runtime_mirror(force=True)
    assert [job["id"] for job in json.loads(mirror.read_bytes())["jobs"]] == [k]


def test_foreign_opt_out_ignores_templates(home, tmp_path, monkeypatch):
    from cron import jobs as cj

    jid = _job(cj, "j", 0)
    (home / ".env").write_text("HERMES_CRON_OVERRIDES=0\n"
                               "HERMES_CRON_DEFINITIONS_ONLY=${KEEP_DEFS_ONLY:-0}\n"
                               "HERMES_CRON_RUNTIME_STATE=${MODE:-sqlite}\n")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "other"))
    with cj.use_cron_store(home):
        assert [job["id"] for job in cj.load_jobs()] == [jid]
