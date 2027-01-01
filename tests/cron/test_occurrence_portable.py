"""The occurrences of a store that leaves its database behind: export, import, and what runs afterwards (t_5b714f80)."""
import contextlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import uuid
from argparse import Namespace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from cron import executions, extra_fire, jobs, occurrence_store, shutdown_replay, store_pair
from cron import runtime_state as rs
from tests.cron import test_occurrence_shadow as shadow
from tests.cron.test_occurrence_shadow import _claim, _dispatch, _job, _switch

clock, fresh_process = shadow.clock, shadow.fresh_process  # its fixtures
KEY = occurrence_store.SNAPSHOT_KEY


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The profile ``p``, with the rows deciding."""
    from hermes_cli import profiles

    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: tmp_path / "profiles")
    monkeypatch.setattr(profiles, "get_profile_dir", lambda name: tmp_path / "profiles" / name)
    path = tmp_path / "profiles" / "p"
    (path / "cron").mkdir(parents=True)
    monkeypatch.delenv("HERMES_CRON_RUNTIME_STATE", raising=False)
    _enter(monkeypatch, path)
    _switch(path, "on")
    return path


def _enter(monkeypatch, home):
    """A new process of *home*."""
    monkeypatch.setenv("HERMES_HOME", str(home))
    for name in ("_occ_said", "_occ_brought_up"):
        monkeypatch.setattr(jobs, name, set())


def _table(home):
    """Every occurrence, and the jobs whose rows decide."""
    with contextlib.closing(sqlite3.connect(home / "cron" / rs.DB_NAME)) as conn:
        return (conn.execute("SELECT * FROM occurrences ORDER BY id").fetchall(),
                conn.execute("SELECT k FROM mirror_state WHERE k GLOB 'occ:*' ORDER BY k").fetchall())


def _edit(home, sql, *args):
    with contextlib.closing(sqlite3.connect(home / "cron" / rs.DB_NAME)) as conn, conn:
        assert conn.execute(sql, args).rowcount


def _fires(monkeypatch, home, clock, hours=50):
    """(time, job, slot, cause, prompt) of every run from now on, each in a new process."""
    start, out = clock["now"], []
    while clock["now"] < start + timedelta(hours=hours):
        _enter(monkeypatch, home)
        for jid in _dispatch():
            if not (claimed := jobs.claim_job_for_fire(jid, return_job=True)):
                continue
            owner = claimed["fire_claim"]["by"]
            row, = (r for r in _table(home)[0] if r[7] == owner)
            out.append((f"{clock['now']:%d %H:%M}", jid, row[2], row[3], claimed.get("manual_run_prompt")))
            assert jobs.mark_job_run(jid, True, expected_fire_owner=owner)
        clock["now"] += timedelta(minutes=10 if clock["now"] < start + timedelta(hours=2) else 60)
    clock["now"] = start
    return out


# --- what a store can owe ---

def _run_fails(clock, jid, minutes=60, **how):
    clock["now"] += timedelta(minutes=minutes)
    assert _dispatch() == [jid]
    assert jobs.mark_job_run(jid, False, expected_fire_owner=_claim(jid), **how)
    return jid


def _overdue(clock, _):
    _job()
    clock["now"] += timedelta(hours=1)


def _dispatched(clock, _):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]


def _claimed(clock, _):
    jid = _job()
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid] and _claim(jid)


def _quota_recovery(clock, _):
    _run_fails(clock, _job(), quota_hold_seconds=7200, recover_consumed_fire=True)


def _quota_edited(clock, _):
    jid = _run_fails(clock, _job(schedule="*/5 * * * *"), 5, quota_hold_seconds=3600)
    jobs.update_job(jid, {"schedule": "*/20 * * * *"})


def _unreachable(clock, _):
    _run_fails(clock, _job(), model_unreachable=True)


def _manual(clock, _):
    jobs.trigger_job(_job(), extra_prompt="only today")


def _interrupted(clock, _):
    assert jobs.request_restart_requeue(_run_fails(clock, _job()), "drain")


def _requeued(clock, _):
    jid = _run_fails(clock, _job())
    assert jobs.request_restart_requeue(jid, "drain")
    clock["now"] += timedelta(minutes=2)
    assert [job["id"] for job in jobs.get_due_jobs()] == [jid]


def _replayed(clock, monkeypatch):
    jid = _job(schedule="2026-12-28T09:00:00+00:00")
    clock["now"] += timedelta(hours=1)
    assert _dispatch() == [jid]
    owner, run = _claim(jid), executions.create_execution(jid, source="tick")["id"]
    assert shutdown_replay.mark_replay_pending(jid, fire_owner=owner, run_id=run)
    executions.finish_execution(run, success=False, error=shutdown_replay.INTERRUPTED_ERROR)
    monkeypatch.setattr(shutdown_replay, "page_alerts", lambda *a: None)
    assert shutdown_replay.consume_replay_markers()["replayed"] == [jid]


def _rewound(clock, _):
    """The fields are a day behind the newest run that is over."""
    jid = _job()
    with rs.transaction(jobs._current_cron_store().cron_dir) as conn:
        row = occurrence_store.plan(conn, jid, "2026-12-29T09:00:00+00:00", "schedule", schedule_key=shadow.DAILY)
        assert occurrence_store.move(conn, row.id, expect="due", to="done")
        conn.execute("UPDATE occurrences SET updated_at=due_at WHERE id=?", (row.id,))


def _row_ahead_of_its_field(clock, _):
    """Only the row knows the slot."""
    jid = _job()
    assert not jobs.get_due_jobs()
    _edit(jobs._current_cron_store().cron_dir.parent,
          "UPDATE occurrences SET due_at='2026-12-28T08:30:00+00:00' WHERE job_id=?", jid)


OWED = [_overdue, _dispatched, _claimed, _quota_recovery, _quota_edited, _unreachable, _manual, _interrupted, _requeued,
        _replayed, _rewound, _row_ahead_of_its_field]


def _by_profile(monkeypatch, home, tmp_path):
    from hermes_cli import profiles

    archive = profiles.export_profile("p", str(tmp_path / "out.tar.gz"))
    with tarfile.open(archive) as tf:
        assert not [name for name in tf.getnames() if rs.DB_NAME in name]
    target = profiles.import_profile(str(archive), name="q")
    assert sorted(p.name for p in (target / "cron").iterdir() if p.name.startswith((rs.DB_NAME, "jobs.json"))) == [
        "jobs.json", rs.DB_NAME]
    assert KEY not in json.loads((target / "cron" / "jobs.json").read_text())
    return target


def _by_file(monkeypatch, home, tmp_path):
    """A backup that holds only the folded jobs.json, over a store that has jobs of its own."""
    stage, target = tmp_path / "stage", tmp_path / "q"
    store_pair.capture(home, stage / "cron")
    store_pair.scrub(stage)
    (target / "cron").mkdir(parents=True)
    _switch(target, "on")
    _enter(monkeypatch, target)
    _job(name="was here")
    member = stage / "cron" / "jobs.json"
    store_pair.restore_members({"jobs.json": lambda: open(member, "rb")}, target)
    assert KEY not in json.loads((target / "cron" / "jobs.json").read_text())
    return target


def _by_full_backup(monkeypatch, home, tmp_path):
    """``hermes backup`` and ``hermes import`` carry the database itself."""
    stage, target = tmp_path / "stage", tmp_path / "q"
    store_pair.capture(home, stage / "cron")
    (target / "cron").mkdir(parents=True)
    _switch(target, "on")
    store_pair.restore(stage / "cron", target)
    return target


@pytest.mark.parametrize("way", [_by_profile, _by_file, _by_full_backup])
@pytest.mark.parametrize("owe", OWED)
def test_what_a_store_owes_is_run_as_often_and_when_it_would_have_been(home, clock, monkeypatch, tmp_path, owe, way):
    owe(clock, monkeypatch)
    before = _table(home)
    target = way(monkeypatch, home, tmp_path)
    assert _table(home) == before  # the source is only read
    assert _table(target) == before
    expected = _fires(monkeypatch, home, clock)
    assert expected
    assert _fires(monkeypatch, target, clock) == expected


@pytest.mark.parametrize("mode", ["off", "shadow"])
@pytest.mark.parametrize("owe", [_quota_recovery, _manual, _requeued, _row_ahead_of_its_field])
def test_the_importer_may_have_the_rows_switched_off(home, clock, monkeypatch, tmp_path, owe, mode):
    """Rollback: its first scan folds the rows into the fields, as the source's own would."""
    owe(clock, monkeypatch)
    target = _by_profile(monkeypatch, home, tmp_path)
    def slots(home):
        _switch(home, mode)
        _enter(monkeypatch, home)
        due = jobs.get_due_jobs()
        return [(job["id"], job["next_run_at"]) for job in due], [
            {k: v for k, v in job.items() if k not in ("last_dispatch", "pending_slot")} for job in jobs.load_jobs()]
    assert slots(target) == slots(home)


def test_a_store_without_occurrences_exports_as_before(home, clock, tmp_path):
    _switch(home, "off")
    _job()
    store_pair.capture(home, tmp_path / "stage" / "cron")
    store_pair.scrub(tmp_path / "stage")
    store_pair.scrub(tmp_path / "stage", what="import")
    assert [p.name for p in (tmp_path / "stage" / "cron").iterdir()] == ["jobs.json"]
    assert KEY not in json.loads((tmp_path / "stage" / "cron" / "jobs.json").read_text())


def test_the_history_of_a_removed_job_stays_behind(home, clock, monkeypatch, tmp_path):
    kept, gone = _job(), _job(name="gone")
    assert jobs.remove_job(gone)
    assert {row[1] for row in _table(home)[0]} == {kept, gone}
    target = _by_profile(monkeypatch, home, tmp_path)
    assert {row[1] for row in _table(target)[0]} == {kept}


def test_a_save_that_stopped_before_its_rows_lets_the_fields_decide(home, clock, monkeypatch, tmp_path):
    jid = _job()
    assert not jobs.get_due_jobs()
    with monkeypatch.context() as crash:
        crash.setattr(rs, "apply_pending", lambda *a: (_ for _ in ()).throw(RuntimeError("killed")))
        with pytest.raises(RuntimeError, match="killed"):
            jobs.update_job(jid, {"schedule": "0 12 * * *"})
    target = _by_profile(monkeypatch, home, tmp_path)
    fires = _fires(monkeypatch, target, clock)
    assert [slot[11:16] for _, _, slot, _, _ in fires] == ["12:00", "12:00"]
    assert fires == _fires(monkeypatch, home, clock)


# --- a pause ---

@pytest.mark.parametrize("owe", [_overdue, _quota_recovery, _manual, _requeued, _row_ahead_of_its_field])
def test_a_paused_backup_of_open_occurrences(home, clock, monkeypatch, tmp_path, owe):
    """``hermes backup --routines-paused`` folds too. Nothing runs at the receiver, a pause of the user's own stays
    his, and after a resume the copy goes on as the sender's would after the same pause."""
    from hermes_cli.backup_keep_host import policy

    owe(clock, monkeypatch)
    jid, = (job["id"] for job in jobs.load_jobs())
    users = _job(name="users", schedule="0 10 * * *")
    jobs.pause_job(users, reason="user reason")
    assert not [job for job in jobs.get_due_jobs() if job["id"] == users]  # its rows decide as well
    stage, target, names = tmp_path / "stage", tmp_path / "q", []
    store_pair.capture(home, stage / "cron")
    assert policy.pause_staged_pair(stage, names, home) == ["jobs.json"]
    assert names == ["j"]
    (target / "cron").mkdir(parents=True)
    _switch(target, "on")
    store_pair.restore_members({"jobs.json": lambda: open(stage / "cron" / "jobs.json", "rb")}, target)
    assert {row[0] for row in _table(target)[0]} >= {row[0] for row in _table(home)[0] if row[1] == users}
    assert _fires(monkeypatch, target, clock) == []
    assert jobs.get_job(users)["paused_reason"] == "user reason"
    after = []
    _enter(monkeypatch, home)
    jobs.pause_job(jid, skip_missed=True)
    for one in (home, target):
        _enter(monkeypatch, one)
        jobs.resume_job(jid)
        after.append(_fires(monkeypatch, one, clock))
    assert after[0] and after[1] == after[0]


def test_an_import_that_pauses_keeps_the_occurrences(home, clock, monkeypatch, tmp_path):
    """``hermes import --routines-paused`` loads and saves the staged store before it is published."""
    from hermes_cli.backup_keep_host import policy

    _manual(clock, monkeypatch)
    before = {row[0] for row in _table(home)[0]}
    stage, target = tmp_path / "stage", tmp_path / "q"
    store_pair.capture(home, stage / "cron")
    store_pair.scrub(stage)
    (target / "cron").mkdir(parents=True)
    _switch(target, "on")
    store_pair.restore_members({"jobs.json": lambda: open(stage / "cron" / "jobs.json", "rb")}, target,
                               prepare=policy._pause_store)
    assert {row[0] for row in _table(target)[0]} == before
    assert _fires(monkeypatch, target, clock) == []


# --- refusals: nothing is written on either side ---

def _set(column, value, which=0):
    def damage(copy):
        copy["rows"][which][copy["columns"].index(column)] = value
    return damage


DAMAGE = {
    "newer version": lambda c: c.update(version=2),
    "no version": lambda c: c.pop("version"),
    "version true": lambda c: c.update(version=True),
    "unknown part": lambda c: c.update(more=1),
    "other columns": lambda c: c["columns"].reverse(),
    "row cut off": lambda c: c["rows"].pop(),
    "row cut short": lambda c: c["rows"][0].pop(),
    "rows no list": lambda c: c.update(rows={}),
    "decides for a stranger": lambda c: c["deciding"].append("nobody"),
    "decides twice": lambda c: c["deciding"].append(c["deciding"][0]),
    "stranger's row": _set("job_id", "nobody"),
    "no id": _set("id", None),
    "one id twice": lambda c: _set("id", c["rows"][1][0])(c),
    "local time": _set("due_at", "2026-12-28T09:00:00"),
    "no time": _set("not_before", "soon"),
    "unknown state": _set("state", "maybe"),
    "state a list": _set("state", ["due"]),
    "unknown cause": _set("cause", "whim"),
    "hold without a reason": _set("state", "held"),
    "reason without a hold": _set("hold_reason", "quota"),
    "claim without an owner": _set("state", "claimed"),
    "owner without a claim": _set("owner", "host:1"),
    "over with a prompt": lambda c: (_set("state", "done")(c), _set("prompt", "x")(c)),
    "attempt as text": _set("attempt", "1"),
    "attempt without a first": _set("attempt", 2),
    "first run missing": lambda c: (_set("retry_of", "occ_gone")(c), _set("attempt", 2)(c)),
    "slot twice": lambda c: (_set("due_at", c["rows"][1][2])(c), _set("cause", "schedule")(c)),
    "wait twice": lambda c: _set("due_at", c["rows"][1][2])(c),
}


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE.keys())
def test_a_damaged_or_ambiguous_copy_is_refused_before_anything_changes(home, clock, monkeypatch, tmp_path, damage):
    from hermes_cli import profiles

    _manual(clock, monkeypatch)  # the run-now and the slot under it
    source = tmp_path / "src" / "q"
    store_pair.capture(home, source / "cron")
    store_pair.scrub(source)
    jobs_file = source / "cron" / "jobs.json"
    data = json.loads(jobs_file.read_text())
    assert [row[3] for row in data[KEY]["rows"]] == ["manual", "schedule"]
    damage(data[KEY])
    jobs_file.write_text(json.dumps(data))
    (source / "config.yaml").write_text("model: x\n")
    with tarfile.open(tmp_path / "q.tar.gz", "w:gz") as tf:
        tf.add(source, arcname="q")

    with pytest.raises(ValueError, match="refusing import"):
        profiles.import_profile(str(tmp_path / "q.tar.gz"))
    assert [p.name for p in (tmp_path / "profiles").iterdir() if not p.name.startswith(".")] == ["p"]

    before = (home / "cron" / "jobs.json").read_bytes(), _table(home)
    with pytest.raises(store_pair.PairRefused):
        store_pair.restore(source / "cron", home)
    assert ((home / "cron" / "jobs.json").read_bytes(), _table(home)) == before


def test_rows_of_two_jobs_with_one_id_are_refused(home, clock, tmp_path):
    _job()
    path = home / "cron" / "jobs.json"
    data = json.loads(path.read_text())
    data["jobs"] *= 2
    path.write_text(json.dumps(data))
    store_pair.capture(home, tmp_path / "stage" / "cron")
    with pytest.raises(store_pair.PairRefused, match="could belong to any of 2 jobs"):
        store_pair.scrub(tmp_path / "stage")


@pytest.mark.parametrize("sql, why", [
    ("UPDATE occurrences SET due_at='2026-12-28T09:00:00'", "damaged due_at"),
    ("UPDATE occurrences SET retry_of='occ_gone', attempt=2", "repeats a run that is missing"),
    ("UPDATE occurrences SET owner='host:1'", "owner that does not fit"),
])
def test_an_export_refuses_what_an_import_would(home, clock, tmp_path, sql, why):
    from hermes_cli import profiles

    _job()
    _edit(home, sql)
    before = (home / "cron" / "jobs.json").read_bytes(), _table(home)
    with pytest.raises(ValueError, match=why):
        profiles.export_profile("p", str(tmp_path / "out.tar.gz"))
    assert not (tmp_path / "out.tar.gz").exists()
    assert ((home / "cron" / "jobs.json").read_bytes(), _table(home)) == before


def test_a_store_over_the_size_the_redactor_keeps_whole_is_masked_and_imports(home, clock, monkeypatch, tmp_path):
    """The secret scrub keeps the syntax of a document up to 2 MiB; the occurrences can take jobs.json past that."""
    from agent import redact

    secret = "DB_PASSWORD=abcdef12"
    asked, other = _job(name="asked", prompt=f"use {secret}"), _job(name="other")
    jobs.trigger_job(asked, extra_prompt=secret)
    before = [row[:12] + row[13:] for row in _table(home)[0]]  # all but the prompt
    monkeypatch.setattr(redact, "_JSON_GUARD_MAX_BYTES", 1500)
    target = _by_profile(monkeypatch, home, tmp_path)
    assert [row[:12] + row[13:] for row in _table(target)[0]] == before
    _enter(monkeypatch, target)
    assert {job["id"] for job in jobs.load_jobs()} == {asked, other}
    for name in ("jobs.json", rs.DB_NAME):
        assert b"abcdef12" not in (target / "cron" / name).read_bytes()


# A private key in three prompts: no prompt alone looks like a secret.
KEY_PARTS = ("-----BEGIN RSA " + "PRIVATE KEY-----", "Zm9vYmFyYmF6cXV4" * 4, "-----END RSA " + "PRIVATE KEY-----")


def _scrubbed(tmp_path, prompts):
    """The jobs of a store without occurrences after the export's secret scrub."""
    from hermes_cli.profiles_export_scrub import scrub_export_secrets

    path = tmp_path / "cron" / "jobs.json"
    path.parent.mkdir()
    made = [{"id": f"job{n}", "name": f"n{n}", "schedule": {"kind": "cron", "expr": "0 8 * * *"},
             **(prompt if isinstance(prompt, dict) else {"prompt": prompt})} for n, prompt in enumerate(prompts)]
    path.write_text(json.dumps({"jobs": made}, indent=2))
    scrub_export_secrets(tmp_path, tmp_path)
    return made, json.loads(path.read_text())["jobs"]


def _limit(monkeypatch, limit):
    from agent import redact

    if limit:
        monkeypatch.setattr(redact, "_JSON_GUARD_MAX_BYTES", limit)


@pytest.mark.parametrize("last", ["say hello", "use DB_PASSWORD=abcdef12"])
@pytest.mark.parametrize("limit", [None, 300])
def test_a_key_split_over_three_jobs_is_masked_and_every_job_stays(tmp_path, monkeypatch, limit, last):
    _limit(monkeypatch, limit)
    made, kept = _scrubbed(tmp_path, [*KEY_PARTS, last])
    assert [{**job, "prompt": ""} for job in kept] == [{**job, "prompt": ""} for job in made]
    assert [job["prompt"] for job in kept] == ["[REDACTED PRIVATE KEY]"] * 3 + [last.replace("abcdef12", "***")]


@pytest.mark.parametrize("limit", [None, 300])
def test_a_job_between_the_parts_of_a_key_keeps_its_prompt(tmp_path, monkeypatch, limit):
    _limit(monkeypatch, limit)
    _, kept = _scrubbed(tmp_path, [KEY_PARTS[0], "say hello", *KEY_PARTS[1:]])
    assert [job["prompt"] for job in kept] == ["[REDACTED PRIVATE KEY]", "say hello", *["[REDACTED PRIVATE KEY]"] * 2]


@pytest.mark.parametrize("limit", [None, 300])
def test_a_key_part_in_a_longer_prompt_refuses_and_names_the_job(tmp_path, monkeypatch, limit):
    _limit(monkeypatch, limit)
    with pytest.raises(ValueError, match=r"losing part of job\(s\) job1;"):
        _scrubbed(tmp_path, [KEY_PARTS[0], f"sign with {KEY_PARTS[1]} and report", KEY_PARTS[2]])


SHORT_KEY_LINE = "Zm9vYmFyYmF6"


@pytest.mark.parametrize("limit", [None, 300])
@pytest.mark.parametrize("parts", [
    ["\n".join(KEY_PARTS[:2]), f"{SHORT_KEY_LINE}\n{KEY_PARTS[2]}"],
    [f"{KEY_PARTS[0]}\n{SHORT_KEY_LINE}", "\n".join(KEY_PARTS[1:])],
    [f"{SHORT_KEY_LINE}\n{KEY_PARTS[2]}", "\n".join(KEY_PARTS[:2])],
    ["\n".join(KEY_PARTS[:2]), {"script": f"{SHORT_KEY_LINE}\n{KEY_PARTS[2]}"}],
])
def test_a_short_key_line_beside_an_end_of_a_split_key_is_masked_with_it(tmp_path, monkeypatch, limit, parts):
    _limit(monkeypatch, limit)
    made, kept = _scrubbed(tmp_path, [*parts, "say hello"])
    for job, left, part in zip(made, kept, parts):
        masked = part if isinstance(part, dict) else {"prompt": part}
        assert left == {**job, **dict.fromkeys(masked, "[REDACTED PRIVATE KEY]")}
    assert kept[2] == made[2]


@pytest.mark.parametrize("limit", [None, 300])
@pytest.mark.parametrize("order", [1, -1])
def test_a_short_key_line_in_a_longer_prompt_beside_an_end_refuses_and_names_the_job(tmp_path, monkeypatch, limit, order):
    _limit(monkeypatch, limit)
    with pytest.raises(ValueError, match=rf"losing part of job\(s\) job{(order + 1) // 2};"):
        _scrubbed(tmp_path, ["\n".join(KEY_PARTS[:2]), f"sign with\n{SHORT_KEY_LINE}\n{KEY_PARTS[2]}"][::order])


@pytest.mark.parametrize("prompts", [
    [f"{SHORT_KEY_LINE}\n{KEY_PARTS[2]}\nContinue", "\n".join(KEY_PARTS[:2])],
    ["Continue\n" + "\n".join(KEY_PARTS[:2]), KEY_PARTS[2]],
])
def test_a_word_outside_a_split_key_refuses_and_is_not_lost(tmp_path, prompts):
    with pytest.raises(ValueError, match=r"losing part of job\(s\) job0;"):
        _scrubbed(tmp_path, prompts)


@pytest.mark.parametrize("last, refused", [(SHORT_KEY_LINE, False), ("and report", True)])
def test_many_key_lines_before_a_short_line_or_prose_are_read_in_linear_time(tmp_path, last, refused):
    # Each line of 64 characters could be cut in 188 ways: three lines and a word took 6 s, and each more line 188 times as long.
    # A subprocess with a hard timeout, because an in-process regex cannot be interrupted.
    prompts = ["\n".join([KEY_PARTS[0], *[KEY_PARTS[1]] * 50, last]), KEY_PARTS[2]]
    (tmp_path / "cron").mkdir()
    store = tmp_path / "cron" / "jobs.json"
    store.write_text(json.dumps({"jobs": [{"id": f"job{n}", "prompt": prompt} for n, prompt in enumerate(prompts)]}))
    code = ("import sys; from pathlib import Path; from hermes_cli.profiles_export_scrub import scrub_export_secrets; "
            "scrub_export_secrets(Path(sys.argv[1]), Path(sys.argv[1]))")
    ran = subprocess.run([sys.executable, "-c", code, str(tmp_path)], capture_output=True, text=True, timeout=30,
                         cwd=Path(__file__).resolve().parents[2])
    assert ("losing part of job(s) job0;" in ran.stderr) == refused == (ran.returncode != 0), ran.stderr
    if not refused:
        assert [job["prompt"] for job in json.loads(store.read_text())["jobs"]] == ["[REDACTED PRIVATE KEY]"] * 2


@pytest.mark.parametrize("name", ["AWS_SECRET_ACCESS_KEY", "API_TOKEN"])
def test_whole_secrets_of_two_jobs_in_a_large_store_with_a_url_are_no_split_secret(tmp_path, monkeypatch, name):
    """A URL anywhere in a text turns passes of the redactor off for all of it, which changes the look of a mask."""
    _limit(monkeypatch, 300)
    key = "Ab3dEf6h" * 5
    prompts = ["log in with DB_PASSWORD=abcdef12", "read https://example.com/a and report", f"use {name}={key} now"]
    made, kept = _scrubbed(tmp_path, prompts)
    assert [{**job, "prompt": ""} for job in kept] == [{**job, "prompt": ""} for job in made]
    assert kept[1] == made[1]
    assert not any(secret in job["prompt"] for job in kept for secret in (key, "abcdef12"))


@pytest.mark.parametrize("limit", [None, 1500])
def test_a_short_key_line_beside_the_end_in_a_queued_run_is_masked(home, clock, monkeypatch, tmp_path, limit):
    _limit(monkeypatch, limit)
    made = [_job(name="n0", prompt="\n".join(KEY_PARTS[:2])), _job(name="n1", prompt="say hello")]
    jobs.trigger_job(made[1], extra_prompt=f"{SHORT_KEY_LINE}\n{KEY_PARTS[2]}")
    target = _by_profile(monkeypatch, home, tmp_path)
    assert len(_table(target)[0]) == len(_table(home)[0])
    for name in ("jobs.json", rs.DB_NAME):
        assert SHORT_KEY_LINE.encode() not in (target / "cron" / name).read_bytes()


# A short piece of a key reads like any word, so a key whose ends are in different fields is never masked in place.
@pytest.mark.parametrize("limit", [None, 300])
@pytest.mark.parametrize("split, named", [
    ({"name": KEY_PARTS[0], "prompt": "Zm9vYmFy", "script": KEY_PARTS[2]}, "name, script"),
    ({"name": KEY_PARTS[2], "prompt": "Zm9vYmFy", "script": KEY_PARTS[0]}, "name, script"),
    ({"name": "\n".join(KEY_PARTS[1:]), "prompt": "Zm9vYmFy", "script": "\n".join(KEY_PARTS[:2])}, "name, script"),
    ({"name": KEY_PARTS[0], "prompt": KEY_PARTS[2]}, "name, prompt"),
    ({"name": "\n".join(KEY_PARTS[:2]), "prompt": KEY_PARTS[2]}, "name, prompt"),
    ({"name": KEY_PARTS[0], "prompt": "\n".join(KEY_PARTS[1:])}, "name, prompt"),
    ({"name": f"starts with {KEY_PARTS[0]}", "prompt": f"ends with {KEY_PARTS[2]}"}, "name, prompt"),
    ({"name": KEY_PARTS[0], "prompt": f"{KEY_PARTS[1]} and report", "script": KEY_PARTS[2]}, "name, script"),
    ({"skills": [KEY_PARTS[0], "other", KEY_PARTS[2]], "prompt": "say hello"}, "skills"),
    ({"skills": [KEY_PARTS[2], "Zm9vYmFy", KEY_PARTS[0]], "prompt": "say hello"}, "skills"),
    ({"script": "\n".join(KEY_PARTS[:2]), "prompt": f"ends with {KEY_PARTS[2]}"}, "script, prompt"),
])
def test_a_key_split_over_texts_of_one_job_refuses_and_names_job_and_fields(tmp_path, monkeypatch, limit, split, named):
    _limit(monkeypatch, limit)
    with pytest.raises(ValueError, match=rf"job job1 in cron/jobs\.json .* field\(s\) {named};"):
        _scrubbed(tmp_path, ["say hello", split])


@pytest.mark.parametrize("limit", [None, 300])
def test_a_whole_key_in_one_field_is_masked_there_and_every_field_stays(tmp_path, monkeypatch, limit):
    _limit(monkeypatch, limit)
    made, kept = _scrubbed(tmp_path, [{"prompt": "\n".join(KEY_PARTS), "script": KEY_PARTS[2]}, "say hello"])
    assert kept[1] == made[1] and [*kept[0]] == [*made[0]]
    assert kept[0]["prompt"] == "[REDACTED PRIVATE KEY]"


@pytest.mark.parametrize("limit", [None, 1500])
def test_a_key_split_over_jobs_and_a_queued_run_imports_with_every_row(home, clock, monkeypatch, tmp_path, limit):
    _limit(monkeypatch, limit)
    made = [_job(name=f"n{n}", prompt=part) for n, part in enumerate(KEY_PARTS[:2])]
    jobs.trigger_job(made[1], extra_prompt=KEY_PARTS[2])
    before = [row[:12] + row[13:] for row in _table(home)[0]]  # all but the prompt
    target = _by_profile(monkeypatch, home, tmp_path)
    assert [row[:12] + row[13:] for row in _table(target)[0]] == before
    _enter(monkeypatch, target)
    assert {job["id"] for job in jobs.load_jobs()} == set(made)
    for name in ("jobs.json", rs.DB_NAME):
        assert KEY_PARTS[1].encode() not in (target / "cron" / name).read_bytes()


def test_a_large_store_with_a_secret_before_more_lines_exports(home, clock, monkeypatch, tmp_path):
    """The mask of a secret at a line's end can reach into the next line of its own prompt: that is no split secret."""
    from agent import redact

    monkeypatch.setattr(redact, "_JSON_GUARD_MAX_BYTES", 1500)
    asked = _job(name="asked", prompt="use DB_PASSWORD=abcdef12\nthen report")
    _job(name="other", prompt="password:\nsecond line")
    target = _by_profile(monkeypatch, home, tmp_path)
    prompt, = (job["prompt"] for job in json.loads((target / "cron" / "jobs.json").read_text())["jobs"] if job["id"] == asked)
    assert "abcdef12" not in prompt and prompt.endswith("report")


def _job_with_id(monkeypatch, jid):
    """A job whose id is *jid*, with a slot its rows decide."""
    real, first = uuid.uuid4, iter([SimpleNamespace(hex=jid)])
    with monkeypatch.context() as patched:
        patched.setattr(uuid, "uuid4", lambda: next(first, None) or real())
        assert _job(name=f"n{jid[-1]}") == jid


@pytest.mark.parametrize("limit", [None, 1500])
def test_ids_that_one_mask_makes_the_same_refuse_the_export_and_are_named(home, clock, monkeypatch, tmp_path, limit):
    """The import could not tell whose the rows are, so the export must not say it worked."""
    from hermes_cli import profiles

    ids = ["123-45-6781", "123-45-6782"]
    for jid in ids:
        _job_with_id(monkeypatch, jid)
    jobs.trigger_job(other := _job(name="other"), extra_prompt="use DB_PASSWORD=abcdef12")  # masked and not to blame
    jobs.get_due_jobs()
    assert {k for k, in _table(home)[1]} == {f"occ:{jid}" for jid in (*ids, other)}
    before = (home / "cron" / "jobs.json").read_bytes(), _table(home)
    _limit(monkeypatch, limit)
    with pytest.raises(ValueError, match=rf"refusing export: .* job\(s\) {', '.join(ids)};"):
        profiles.export_profile("p", str(tmp_path / "out.tar.gz"))
    assert not (tmp_path / "out.tar.gz").exists()
    assert ((home / "cron" / "jobs.json").read_bytes(), _table(home)) == before


@pytest.mark.parametrize("limit", [None, 1500])
def test_one_masked_id_still_exports_and_imports(home, clock, monkeypatch, tmp_path, limit):
    _job_with_id(monkeypatch, "123-45-6781")
    other = _job(name="other")
    assert not jobs.get_due_jobs()
    _limit(monkeypatch, limit)
    rows, deciding = _table(_by_profile(monkeypatch, home, tmp_path))
    assert {row[1] for row in rows} == {"***-**-****", other} and len(deciding) == 2


def test_an_export_from_another_profile_masks_what_only_the_source_knows(home, clock, monkeypatch, tmp_path):
    ours = "River_mint_x9Quartz"
    (home / ".env").write_text(f"DB_PASSWORD={ours}\n")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / ".env").write_text("DB_PASSWORD=Stone_fern_k4Basalt\n")
    jobs.trigger_job(_job(), extra_prompt=f"log in with {ours}, not Stone_fern_k4Basalt")
    _enter(monkeypatch, tmp_path / "other")
    target = _by_profile(monkeypatch, home, tmp_path)
    prompt, = (row[12] for row in _table(target)[0] if row[12])
    assert prompt.startswith("log in with ") and "x9Quartz" not in prompt and "k4Basalt" not in prompt


def test_an_escaped_key_is_the_same_key(home, clock, monkeypatch, tmp_path):
    _overdue(clock, monkeypatch)
    for what in ("import", "restore"):
        stage, target = tmp_path / what, tmp_path / f"to-{what}"
        store_pair.capture(home, stage / "cron")
        store_pair.scrub(stage)
        file = stage / "cron" / "jobs.json"
        file.write_text(file.read_text().replace(KEY, "cron\\u005foccurrences"))
        assert KEY not in file.read_text() and KEY in json.loads(file.read_text())
        if what == "import":
            store_pair.scrub(target := stage, what="import")
        else:
            (target / "cron").mkdir(parents=True)
            store_pair.restore(stage / "cron", target)
        assert _table(target) == _table(home)


def test_a_restore_without_deciding_jobs_takes_no_marker_from_the_store_it_replaces(home, clock, monkeypatch, tmp_path):
    """The receiver's rows decide for the same job, and it has no run state yet: it was just imported."""
    _job()
    target = _by_profile(monkeypatch, home, tmp_path)
    assert _table(target)[1]
    with contextlib.closing(sqlite3.connect(target / "cron" / rs.DB_NAME)) as conn:
        assert not conn.execute("SELECT 1 FROM job_runtime").fetchone()
    stage = tmp_path / "stage"
    store_pair.capture(home, stage / "cron")
    store_pair.scrub(stage)
    file = stage / "cron" / "jobs.json"
    data = json.loads(file.read_text())
    data[KEY]["deciding"] = []  # from a store in shadow
    file.write_text(json.dumps(data))
    store_pair.restore(stage / "cron", target)
    assert _table(target) == (_table(home)[0], [])


def test_an_open_slot_of_an_undefined_job_is_refused(home, clock, tmp_path):
    _job()
    assert not jobs.get_due_jobs()
    _edit(home, "INSERT INTO occurrences SELECT 'occ_x', 'lost', due_at, cause, state, not_before, hold_reason, owner,"
                " lease_until, attempt, retry_of, execution_id, prompt, schedule_key, created_at, updated_at"
                " FROM occurrences")
    _edit(home, "INSERT INTO mirror_state VALUES ('occ:lost', 1)")
    store_pair.capture(home, tmp_path / "stage" / "cron")
    with pytest.raises(store_pair.PairRefused, match="open occurrences of job.s. lost"):
        store_pair.scrub(tmp_path / "stage")


def test_beside_a_database_an_older_copy_is_ignored(home, clock, monkeypatch, tmp_path):
    """Somebody put an exported jobs.json into a live store by hand: the store ran from its database since."""
    _job()
    path = home / "cron" / "jobs.json"
    data = json.loads(path.read_text())
    path.write_text(json.dumps({**data, KEY: {"version": 1, "rows": "stale"}}))
    before = _table(home)
    assert _table(_by_profile(monkeypatch, home, tmp_path)) == before
    shutil.rmtree(tmp_path / "profiles" / "q")
    target = _by_full_backup(monkeypatch, home, tmp_path)
    assert _table(target) == before
    assert KEY not in json.loads((target / "cron" / "jobs.json").read_text())


def test_a_write_that_fails_leaves_the_staged_copy_whole(home, clock, monkeypatch, tmp_path):
    _job()
    stage = tmp_path / "stage" / "cron"
    store_pair.capture(home, stage)
    store_pair.scrub(tmp_path / "stage")
    before = (stage / "jobs.json").read_bytes()

    def full(*a):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(occurrence_store, "put_snapshot", full)
    with pytest.raises(store_pair.PairRefused, match="disk full"):
        store_pair.scrub(tmp_path / "stage", what="import")
    assert [p.name for p in stage.iterdir()] == ["jobs.json"] and (stage / "jobs.json").read_bytes() == before


def test_a_backup_and_an_import_through_the_commands(home, clock, monkeypatch, tmp_path):
    from hermes_cli.backup import run_backup, run_import

    home = home.rename(tmp_path / "plain")  # under profiles/ it would be a part of the backup of its root
    _enter(monkeypatch, home)
    _quota_recovery(clock, monkeypatch)
    jobs.trigger_job(asked := _job(name="asked"), extra_prompt="only today")
    assert jobs.get_job(asked)[extra_fire.RESTORE_KEY]
    before, target = _table(home), tmp_path / "fresh"
    run_backup(Namespace(output=str(tmp_path / "b.zip")))
    target.mkdir()
    _enter(monkeypatch, target)
    assert run_import(Namespace(zipfile=str(tmp_path / "b.zip"), force=True)) is None
    assert _table(target) == before
    assert _fires(monkeypatch, target, clock) == _fires(monkeypatch, home, clock)
