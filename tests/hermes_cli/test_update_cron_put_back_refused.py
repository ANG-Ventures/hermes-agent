"""``hermes update`` finds cron jobs (or their prompts) lost and cannot put them back: its output must say so."""

import contextlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from cron import jobs as cj
from cron import runtime_state as rs
from hermes_cli import backup, cli_snapshot, update_cmd_config

HOLD = ("import sqlite3, sys\n"
        "con = sqlite3.connect(sys.argv[-1], isolation_level=None)\n"
        "con.execute('BEGIN IMMEDIATE')\n"
        "print('held', flush=True)\n"
        "sys.stdin.read()\n")


@contextlib.contextmanager
def _held(home, *args):
    rs.release_anchor(home / "cron")
    (home / "hold.py").write_text(HOLD, encoding="utf-8")  # a short command line: the message quoted its first 80 characters
    proc = subprocess.Popen([sys.executable, "hold.py", *args, str(home / "cron/runtime_state.db")], cwd=home,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline() == "held\n"
        yield proc.pid
    finally:
        proc.kill()
        proc.communicate()


def _jobs(home):
    return [(j["name"], j["prompt"]) for j in json.loads((home / "cron/jobs.json").read_text(encoding="utf-8"))["jobs"]]


def _lose(home, loss):
    path = home / "cron/jobs.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    if loss == "jobs":
        doc["jobs"] = doc["jobs"][:1]
    else:
        for job in doc["jobs"]:
            job["prompt"] = job["name"]
    path.write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture
def homes(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    homes = {"default": root, "work": root / "profiles/work"}
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(rs, "BUSY_TIMEOUT_S", 0.5)
    for home in homes.values():
        (home / "cron").mkdir(parents=True)
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")
        with cj.use_cron_store(home):
            for i in range(3):
                cj.create_job(prompt=f"do {i}", schedule="every 5m", name=f"job{i}")
    return homes


@pytest.mark.parametrize("loss,said", [("jobs", "2 scheduled cron job(s) were lost"),
                                       ("prompts", "3 cron job prompt(s) were lost (blank, missing or replaced by the job name)")])
@pytest.mark.parametrize("active,hit", [("default", "default"), ("work", "work"), ("default", "work")])
def test_a_refused_put_back_is_in_the_update_output(homes, monkeypatch, capsys, active, hit, loss, said):
    monkeypatch.setenv("HERMES_HOME", str(homes[active]))
    snapshot = backup.create_quick_snapshot(label="pre-update", hermes_home=homes[active])
    siblings = backup.create_pre_update_snapshots_all_profiles(homes[active])
    monkeypatch.setattr(update_cmd_config, "_LAST_SIBLING_SNAPSHOTS", siblings)
    before, snap_id = _jobs(homes[hit]), snapshot if hit == active else siblings[hit]
    _lose(homes[hit], loss)
    after_loss = _jobs(homes[hit])
    capsys.readouterr()

    with _held(homes[hit]) as pid:
        update_cmd_config._check_and_apply_config_migration(assume_yes=True, pre_update_snapshot_id=snapshot)

    out = capsys.readouterr().out
    assert f"{said} during this update and could NOT be put back" in out
    assert out.count("could NOT be put back") == 1  # the healthy profile is not named
    assert f"PID {pid} " in out
    assert ("⚠️  Profile 'work': " in out) is (hit != active)
    # -p even for default (bare `hermes` follows the sticky profile), --cli (the TUI refuses a restore)
    assert f"run `hermes -p {hit} --cli` and enter `/backup snapshot restore {snap_id}`" in out
    assert _jobs(homes[hit]) == after_loss

    monkeypatch.setenv("HERMES_HOME", str(homes[hit]))  # the printed command, once the holder is gone
    cli_snapshot.restore_snapshot_command(SimpleNamespace(), ["snapshot", "restore", snap_id])
    assert _jobs(homes[hit]) == before


def test_a_snapshot_without_the_cron_jobs_says_so(homes, monkeypatch, capsys):
    """It printed "jobs.json only" although jobs.json had been refused too."""
    home = homes["default"]
    monkeypatch.setenv("HERMES_HOME", str(home))
    jobs = home / "cron/jobs.json"
    jobs.rename(home / "elsewhere.json")
    jobs.symlink_to(home / "elsewhere.json")

    snap_id = backup.create_quick_snapshot(label="pre-update", hermes_home=home)

    assert not (backup._quick_snapshot_root(home) / snap_id / "cron/jobs.json").exists()
    out = capsys.readouterr().out
    assert "this snapshot holds no cron jobs" in out and "jobs.json only" not in out


def test_an_unchanged_job_named_after_its_prompt_is_no_loss(homes, monkeypatch, capsys):
    home = homes["default"]
    monkeypatch.setenv("HERMES_HOME", str(home))
    with cj.use_cron_store(home):
        cj.create_job(prompt="Check the queue", schedule="every 5m")
    assert ("Check the queue", "Check the queue") in _jobs(home)
    snapshot = backup.create_quick_snapshot(label="pre-update", hermes_home=home)
    capsys.readouterr()

    with _held(home):
        update_cmd_config._check_and_apply_config_migration(assume_yes=True, pre_update_snapshot_id=snapshot)

    assert "prompt(s)" not in capsys.readouterr().out


@pytest.mark.parametrize("loss", ["jobs", "prompts"])
def test_the_holders_arguments_are_not_printed_or_logged(homes, monkeypatch, capsys, caplog, loss):
    """A chat's /update forwards the output, and no redaction pattern knows an opaque positional password."""
    home = homes["default"]
    monkeypatch.setenv("HERMES_HOME", str(home))
    snapshot = backup.create_quick_snapshot(label="pre-update", hermes_home=home)
    _lose(home, loss)
    capsys.readouterr()

    with _held(home, "Qb7w2Px9") as pid:
        update_cmd_config._check_and_apply_config_migration(assume_yes=True, pre_update_snapshot_id=snapshot)

    out = capsys.readouterr().out
    assert f"PID {pid} (" in out
    assert "Qb7w2Px9" not in out + caplog.text


@pytest.mark.parametrize("where,opens", [("profiles/work", "hermes -p work --cli"),
                                         ("scratch", "HERMES_HOME={home} hermes --cli")])
def test_the_command_opens_the_home_that_lost_the_jobs(homes, tmp_path, monkeypatch, where, opens):
    """A profile folder linked to another disk, and a home that is no profile, were both called ``default``."""
    home = homes["default"] / where
    if where == "profiles/work":
        home.rename(tmp_path / "elsewhere")
        home.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    else:
        home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))

    said = update_cmd_config._not_put_back("job(s) were lost", {"lost": 1, "reason": "held", "snapshot_id": "s"})

    assert f"run `{opens.format(home=home)}` and enter" in said


@pytest.mark.parametrize("sibling", [None, "work"])
def test_the_command_names_a_root_of_its_own(homes, tmp_path, monkeypatch, sibling):
    """`-p` looks its name up under the shell's HERMES_HOME: set for the update alone, `hermes -p work` opened
    another install's profile of that name."""
    root = tmp_path / "team"
    (root / "profiles/work").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(root))
    said = update_cmd_config._not_put_back(
        "job(s) were lost", {"lost": 1, "reason": "held", "snapshot_id": "s", "profile": sibling})
    assert f"run `HERMES_HOME={root} hermes -p {sibling or 'default'} --cli` and enter" in said
