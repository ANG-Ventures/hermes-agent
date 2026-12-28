"""What a kill in the middle of a restore, or another profile's process, leaves of a cron store (t_294a5207)."""
import json

import pytest

from cron import jobs as cj
from cron import runtime_state as rs
from cron import store_pair
from tests.cron._kill_rig import _kill_at_every_step
from tests.cron.test_override_records import J, K, _definition, _snapshot, _write

OLD, NEW = "2026-01-01T00:00:00+00:00", "2026-02-02T00:00:00+00:00"


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "unused"))
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", "1")


def _open(monkeypatch, home):
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home / "cron/jobs.json"


@pytest.mark.parametrize("op", ["json", "full"])
def test_kill_keeps_the_mirror_history_of_an_id_keyed_file(tmp_path, monkeypatch, op):
    """ff1bf26c4c48: load_jobs repairs an id-keyed map, but the restore saw no job in it and dropped the mirror."""
    def seed(home):
        path = _open(monkeypatch, home)
        path.parent.mkdir(parents=True)
        _write(path, _definition(J))
        cj.update_job(J, {"last_run_at": NEW})
        cj.maybe_flush_runtime_mirror(force=True)
        with rs.transaction(path.parent) as conn:
            conn.execute("DELETE FROM job_runtime")
        path.write_text(json.dumps({"jobs": {J: _definition(J)}}))
        (home / "backup").mkdir()
        if op == "full":
            with rs.transaction(home / "backup"):
                pass
        _write(home / "backup/jobs.json", _definition(K, prompt="snapshot"))

    def observe(home):
        _open(monkeypatch, home)
        job, = cj.load_jobs()
        assert (job["id"], job.get("last_run_at")) in ((J, NEW), (K, None))
        return job["id"]

    seen = _kill_at_every_step(tmp_path, "0", "1", op, [], [], seed, observe)
    assert seen.count(J) >= 3 and seen[-1] == K


@pytest.mark.parametrize("mode,definitions_only,split", [
    ("0", "0", True), ("0", "1", True), ("both", "1", True), ("only", "1", True), ("0", "0", False)])
def test_kill_in_a_full_restore_shows_one_store(tmp_path, monkeypatch, mode, definitions_only, split):
    """d955d7af7ae0: the database was replaced first, so old definitions ran with the backup's rows and records."""
    monkeypatch.setenv("HERMES_CRON_DEFINITIONS_ONLY", definitions_only)
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
    records = mode != "0"
    old = {J: ("live", NEW, not records), "added": ("do it", NEW, True)}
    new = {J: ("snapshot", OLD, True), K: ("do it", OLD, not records)}

    def seed(home):
        for store, prompt, ran, other, paused in ((home / "src", "snapshot", OLD, K, K), (home, "live", NEW, "added", J)):
            path = _open(monkeypatch, store)
            path.parent.mkdir(parents=True)
            _write(path, _definition(J, prompt=prompt), _definition(other))
            rs.write_rows(path.parent, {J: {"last_run_at": ran}, other: {"last_run_at": ran}})
            if records:
                cj.pause_job(paused)
        if not split:  # a live store from before the database: its runtime is in jobs.json
            _write(path, *cj.load_jobs())
            rs.drop_database(path.parent)
        store_pair.capture(home / "src", home / "backup")

    def observe(home):
        _open(monkeypatch, home)
        shown = {j["id"]: (j["prompt"], j.get("last_run_at"), j["enabled"]) for j in cj.load_jobs()}
        assert shown in (old, new)
        assert {j["id"]: j.get("last_run_at") for j in rs.merged_jobs(home / "cron/jobs.json")} == {
            jid: job[1] for jid, job in shown.items()}
        return "old" if shown == old else "new"

    seen = _kill_at_every_step(tmp_path, mode, definitions_only, "full", [], [], seed, observe)
    assert seen == sorted(seen, reverse=True) and seen.count("old") >= 2 and seen.count("new") >= 2


@pytest.mark.parametrize("mode", ["0", "only"])
@pytest.mark.parametrize("live", [True, False])
def test_kill_in_a_restore_of_records_shows_all_or_none(tmp_path, monkeypatch, mode, live):
    """0fb9ddcc37cf: onto no store at all, the restored database alone showed its local jobs. cd9204ebbe1d: with records
    off, the first load after a kill behind the rename ran the backup's paused job and missed its local one."""
    monkeypatch.setattr("cron.env_settings.launch_only_settings", lambda *_: [])
    old, new = ({J: ("live", True)} if live else {}), {J: ("snapshot", False), K: ("do it", True)}

    def seed(home):
        monkeypatch.setenv("HERMES_CRON_OVERRIDES", "only")
        path = _open(monkeypatch, home / "src")
        path.parent.mkdir(parents=True)
        _write(path, _definition(J, prompt="snapshot"))
        cj.pause_job(J)
        cj.save_jobs([*cj.load_jobs(), _definition(K)])
        store_pair.capture(home / "src", home / "backup")
        with rs.connect(home / "backup") as conn:
            assert set(rs.read_records(conn).local) == {K}
        monkeypatch.setenv("HERMES_CRON_OVERRIDES", mode)
        if live:
            path = _open(monkeypatch, home)
            path.parent.mkdir()
            _write(path, _definition(J, prompt="live"))

    def observe(home):
        _open(monkeypatch, home)
        shown = {j["id"]: (j["prompt"], j["enabled"]) for j in cj.load_jobs()}
        assert shown in (old, new)
        return shown == new

    seen = _kill_at_every_step(tmp_path, mode, "1", "full", [], [], seed, observe)
    assert seen == sorted(seen) and seen.count(False) >= 1 and seen.count(True) >= 2


@pytest.mark.parametrize("launch_only", [(), ("HERMES_CRON_OVERRIDES",), ("HERMES_CRON_DEFINITIONS_ONLY",)])
@pytest.mark.parametrize("mode", ["both", "only"])
def test_no_foreign_load_folds_a_record_its_owner_accepted(tmp_path, monkeypatch, mode, launch_only):
    """d8cebc110f9f: a setting only in the owner's launch environment reads as off in every other process."""
    path = _open(monkeypatch, tmp_path)
    path.parent.mkdir()
    _write(path, _definition(J))
    settings = {"HERMES_CRON_OVERRIDES": mode, "HERMES_CRON_DEFINITIONS_ONLY": "1"}
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in settings.items() if k not in launch_only))
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    file, refused = path.read_bytes(), ""
    try:
        cj.pause_job(J)
        cj.maybe_flush_runtime_mirror(force=True)
    except rs.OverridesModeRefused as exc:
        refused = str(exc)
        assert path.read_bytes() == file and not rs.db_path(path.parent).exists()
    before = _snapshot(path)
    for name in settings:
        monkeypatch.delenv(name)
    _open(monkeypatch, tmp_path / "other")
    with cj.use_cron_store(tmp_path):
        assert [j["enabled"] for j in cj.load_jobs()] == [bool(refused)]
    assert _snapshot(path)[2] == before[2] and bool(before[2][0]) != bool(refused)
    assert refused or _snapshot(path) == before
    assert all(name in refused for name in launch_only) and bool(refused) == bool(launch_only)
