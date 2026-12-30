"""``runs_on`` on a scheduled row (card t_e39315a9): which computer's tick runs it, over real stores and an injected
clock. A computer here is a thread with its own host name and HERMES_HOME."""
from __future__ import annotations

import argparse
import json
import socket
import threading
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest

from cron import jobs, runs_on, scheduler
from fabric.contracts import wire
from hermes_cli import cron as cron_cli
from hermes_cli.subcommands.cron import build_cron_parser
from hermes_constants import reset_hermes_home_override, set_hermes_home_override

T0 = datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
HOSTS = {
    "nas-stores": {"lifecycle": {"state": "prepared"}},
    "mac-studio": {"aliases": ["studio", "mac-studio-m3u"], "lifecycle": {"state": "active"}},
    "msa2-1": {"lifecycle": {"state": "active"}},
}
CHAIN = ["nas-stores", "mac-studio", "msa2-1"]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """``rig.on(host, home, fn, ...)`` runs *fn* as that computer; ``rig.now`` is the clock; ``rig.ran`` the runs."""
    class Rig:
        now, ran, here = T0, [], threading.local()

        def on(self, host, home, fn, *args, **kwargs):
            token = set_hermes_home_override(str(home))
            self.here.host = host
            try:
                return fn(*args, **kwargs)
            finally:
                reset_hermes_home_override(token)

        def store(self, name, rows, role=None):
            home = tmp_path / name
            for rel, doc in (("config/fleet-hosts.json", {"hosts": HOSTS}),
                             ("fleet/roles.json", {"roles": {"coordinator": role or {"enabled": False, "chain": CHAIN}}})):
                (home / rel).parent.mkdir(parents=True, exist_ok=True)
                (home / rel).write_text(json.dumps(doc), encoding="utf-8")
            self.on("setup", home, jobs.save_jobs, [dict(row) for row in rows])
            return home

        def due(self, host, home, **kwargs):
            return [job["id"] for job in self.on(host, home, jobs.get_due_jobs, **kwargs)]

        def tick(self, host, home, **kwargs):
            def run(job):
                if jobs.claim_job_for_fire(job["id"]):
                    self.ran.append((self.now, job["id"], host))
                    jobs.mark_job_run(job["id"], True)
            self.here.run = run
            return self.on(host, home, kwargs.pop("entry", scheduler.tick), **{"verbose": False, **kwargs})

        def cli(self, host, home, *argv):
            """``hermes cron tick <argv>`` on *host*: parsed by the real parser, run by the real command."""
            parser = argparse.ArgumentParser()
            build_cron_parser(parser.add_subparsers(dest="command"), cmd_cron=cron_cli.cron_command)
            args = parser.parse_args(["cron", "tick", *argv])
            return self.tick(host, home, entry=lambda verbose: cron_cli.cron_command(args))

    r = Rig()
    monkeypatch.setattr(socket, "gethostname", lambda: getattr(r.here, "host", "nobody"))
    monkeypatch.setattr(jobs, "_hermes_now", lambda: r.now)
    monkeypatch.setattr(runs_on, "_warned", set())
    # A pool thread is not the computer's thread, so the run (claim, record, mark) happens at the submit instead.
    monkeypatch.setattr(scheduler, "_submit_with_guard", lambda job, _pool, _fn: r.here.run(job))
    return r


def row(name, expr="*/5 * * * *", at=T0, **fields):
    return {"id": name, "name": name, "script": f"{name}.py", "no_agent": True, "enabled": True, "state": "scheduled",
            "schedule": {"kind": "cron", "expr": expr}, "next_run_at": at.isoformat(), **fields}


def test_a_named_row_runs_only_on_that_computer(rig):
    home = rig.store("shared", [row("plain"), row("named", runs_on="msa2-1")])
    before = rig.on("setup", home, jobs.load_jobs)[1]
    assert rig.due("Mac-Studio-M3U.local", home) == ["plain"]
    assert rig.on("setup", home, jobs.load_jobs)[1] == before, "the skipped row is untouched for its owner"
    assert rig.due("msa2-1.lan", home, named_rows_only=True) == ["named"]


def test_the_host_name_is_matched_through_the_registry_alias(rig):
    home = rig.store("shared", [row("studio-row", runs_on="mac-studio")])
    assert rig.due("msa2-1", home) == []
    assert rig.due("mac-studio-m3u", home) == ["studio-row"]


@pytest.mark.parametrize("role, holder", [
    ({"enabled": True, "chain": CHAIN}, "mac-studio"),  # nas-stores is not active yet, so the chain skips it
    ({"enabled": True, "chain": ["msa2-1", "mac-studio"]}, "msa2-1"),
    ({"enabled": False, "chain": CHAIN}, None),
])
def test_a_coordinator_row_runs_where_the_role_is(rig, role, holder):
    home = rig.store("shared", [row("board-job", runs_on="coordinator")], role)
    ran = [host for host in ("nas-stores", "mac-studio", "msa2-1") if rig.due(host, home)]
    assert ran == ([holder] if holder else [])


def test_an_unreadable_registry_never_moves_a_row_to_a_second_computer(rig):
    home = rig.store("shared", [row("board-job", runs_on="coordinator"), row("named", runs_on="msa2-1")])
    for rel in (runs_on.HOSTS_REL, runs_on.ROLES_REL):
        (home / rel).write_text("{", encoding="utf-8")
    assert rig.due("mac-studio-m3u", home) == []
    assert rig.due("msa2-1", home) == ["named"]


def test_a_malformed_registry_entry_reads_as_absent(rig, caplog):
    home = rig.store("shared", [row("plain"), row("named", runs_on="msa2-1"), row("board-job", runs_on="coordinator")])
    hosts = {**HOSTS, "ci-box": "active", "mac-studio": {"aliases": "studio", "lifecycle": "active"}}
    (home / runs_on.HOSTS_REL).write_text(json.dumps({"hosts": hosts}), encoding="utf-8")
    for role in ("on", {"enabled": True, "chain": "msa2-1"}):
        (home / runs_on.ROLES_REL).write_text(json.dumps({"roles": {"coordinator": role}}), encoding="utf-8")
        assert rig.due("mac-studio", home) == ["plain"]
        assert rig.due("msa2-1", home, named_rows_only=True) == ["named"]
    assert "malformed entries, read as absent: ci-box" in caplog.text


@pytest.mark.parametrize("registry", ["an alias", "no file"])
def test_a_row_whose_host_is_not_in_the_registry_says_so_once(rig, caplog, registry):
    owner = "studio" if registry == "an alias" else "mac-studio"
    home = rig.store("shared", [row("lost", runs_on=owner)])
    if registry == "no file":
        (home / runs_on.HOSTS_REL).unlink()
    assert rig.due("mac-studio-m3u", home) == rig.due("mac-studio-m3u", home) == []
    assert [r.getMessage().endswith(f": {owner}") for r in caplog.records if "not a host id" in r.getMessage()] == [True]


def test_a_value_that_is_not_a_host_id_reads_as_unset(rig):
    home = rig.store("shared", [row("typo", runs_on="CI box")])
    assert rig.due("msa2-1", home, named_rows_only=True) == []
    assert rig.due("mac-studio-m3u", home) == ["typo"]


@pytest.mark.parametrize("stores", ["one shared store", "a store each"])
def test_two_schedulers_never_run_a_job_twice_in_a_tick(rig, stores):
    rows = [row("plain"), row("studio-row", "*/20 * * * *", runs_on="mac-studio"),
            row("named", "*/10 * * * *", runs_on="msa2-1"), row("board-job", "*/20 * * * *", runs_on="coordinator")]
    role = {"enabled": True, "chain": CHAIN}
    first = rig.store("first", rows, role)
    second = first if stores == "one shared store" else rig.store("second", rows, role)
    for minute in range(100):
        rig.now = T0 + timedelta(minutes=minute)
        gate = threading.Barrier(2)

        def computer(host, home, **kwargs):
            gate.wait()
            rig.tick(host, home, **kwargs)

        both = [threading.Thread(target=computer, args=("mac-studio-m3u", first)),
                threading.Thread(target=computer, args=("msa2-1", second), kwargs={"named_rows_only": True})]
        for thread in both:
            thread.start()
        for thread in both:
            thread.join()
        rig.tick("mac-studio-m3u", first)  # again in the same minute: what a busy lock made the first one miss
        rig.tick("msa2-1", second, named_rows_only=True)

    assert max(Counter((at, job) for at, job, _ in rig.ran).values()) == 1
    assert Counter((job, host) for _, job, host in rig.ran) == {
        ("plain", "mac-studio-m3u"): 20, ("studio-row", "mac-studio-m3u"): 5, ("board-job", "mac-studio-m3u"): 5,
        ("named", "msa2-1"): 10}


def test_with_runs_on_unset_a_day_of_ticks_selects_what_the_scan_without_it_selects(rig, monkeypatch):
    rows = [row(f"j{i}", expr) for i, expr in enumerate(
        ("0 */2 * * *", "30 3 * * *", "15 6,18 * * *", "0 9 * * 1"))]
    rows.append(row("every", schedule={"kind": "interval", "minutes": 95}))

    def day(name):
        home = rig.store(name, rows)
        rig.ran = []
        for minute in range(0, 24 * 60, 15):
            rig.now = T0 + timedelta(minutes=minute)
            rig.tick("mac-studio-m3u", home)
        return rig.ran

    with_the_field = day("head")
    monkeypatch.setattr(runs_on, "rows_for_this_host", lambda jobs, **_: jobs)
    assert with_the_field == day("base")
    assert len(with_the_field) > 24


def test_the_off_path_makes_no_new_call(rig, monkeypatch):
    home = rig.store("shared", [row("plain")])

    def refuse(*args, **kwargs):
        raise AssertionError("a store with no runs_on row must not reach this")

    for name in ("_registry", "this_host", "coordinator_host"):
        monkeypatch.setattr(runs_on, name, refuse)
    monkeypatch.setattr(wire, "read_switch", refuse)
    monkeypatch.setattr("fabric.contracts.read_switch", refuse)
    assert rig.due("mac-studio-m3u", home) == ["plain"]
    rows = [{"id": "a"}, {"id": "b", "runs_on": None}]
    assert runs_on.rows_for_this_host(rows) is rows


def _store_bytes(home):
    return {p.name: p.read_bytes() for p in sorted((home / "cron").iterdir()) if p.is_file()}


def test_the_named_rows_only_tick_command_runs_only_the_rows_that_name_this_computer(rig):
    rows = [row("plain"), row("mine", runs_on="msa2-1"), row("studio-row", runs_on="mac-studio")]
    home = rig.store("pool", rows)
    assert rig.cli("msa2-1.lan", home, "--named-rows-only") == 0
    assert rig.ran == [(T0, "mine", "msa2-1.lan")]
    left = {job["id"]: job["next_run_at"] for job in rig.on("setup", home, jobs.load_jobs)}
    assert (left["plain"], left["studio-row"]) == (T0.isoformat(), T0.isoformat()), "left due for their owners"


def test_the_tick_command_without_the_flag_selects_as_before(rig, monkeypatch):
    rows = [row("plain"), row("mine", runs_on="msa2-1"), row("studio-row", runs_on="mac-studio")]
    home = rig.store("studio", rows)
    seen = []
    tick = scheduler.tick
    monkeypatch.setattr(scheduler, "tick", lambda *args, **kwargs: seen.append((args, kwargs)) or tick(*args, **kwargs))
    assert rig.cli("mac-studio-m3u", home) == 0
    assert seen == [((), {"verbose": True, "lane": "all", "headless": True})], "the call the command made before the flag"
    assert [job for _, job, _ in rig.ran] == ["plain", "studio-row"]


@pytest.mark.parametrize("registry", ["this computer is not in it", "no file", "not readable"])
def test_named_rows_only_on_a_computer_the_registry_does_not_carry_runs_nothing(rig, capsys, registry):
    home = rig.store("pool", [row("plain"), row("mine", runs_on="stranger")])
    if registry == "no file":
        (home / runs_on.HOSTS_REL).unlink()
    elif registry == "not readable":
        (home / runs_on.HOSTS_REL).write_text("{", encoding="utf-8")
    before = _store_bytes(home)
    assert rig.cli("stranger", home, "--named-rows-only") == 2
    assert rig.ran == [] and _store_bytes(home) == before, "no run, no lock file, no write"
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "refused" in err and str(runs_on.HOSTS_REL) in err


def test_a_manual_run_is_refused_on_a_computer_the_row_does_not_name(rig, monkeypatch):
    """`hermes cron run <id> --wait` (t_087e291a): with the row on msa2-1, a run typed on the Studio was a second runner."""
    monkeypatch.setattr(scheduler, "_process_one_job", lambda job, **_kw: {"success": True, "job_id": job["id"]})
    home = rig.store("shared", [row("plain"), row("named", runs_on="msa2-1")])
    before = rig.on("setup", home, jobs.load_jobs)
    refused = rig.on("mac-studio", home, scheduler.run_job_now, "named")
    assert not refused["success"] and "runs_on: msa2-1" in refused["error"]
    assert rig.on("setup", home, jobs.load_jobs) == before
    assert rig.on("msa2-1", home, scheduler.run_job_now, "named")["success"]
    assert rig.on("mac-studio", home, scheduler.run_job_now, "plain")["success"]


def test_a_moved_row_takes_its_last_run_along_and_repeats_no_slot(rig):
    """Without the carry each store catches up its own old slot the minute it gets the row (t_087e291a)."""
    moved, daily = {"runs_on": "msa2-1"}, row("daily", "0 3 * * *", at=T0 + timedelta(hours=3))
    studio, pool = rig.store("studio", [daily]), rig.store("pool", [{**daily, **moved}])

    def last(home):
        return {k: v for k, v in rig.on("setup", home, jobs.get_job, "daily").items() if k in jobs.CARRIED_FIELDS}

    def carry(source, target):
        return rig.on("setup", target, jobs.carry_run, "daily", last(source))

    def hours(host, home, start, end, **kwargs):
        for hour in range(start, end):
            rig.now = T0 + timedelta(hours=hour, seconds=30)
            rig.tick(host, home, **kwargs)

    hours("mac-studio", studio, 0, 12)                                      # day 1: runs at 03
    assert carry(studio, pool)
    hours("msa2-1", pool, 12, 60, named_rows_only=True)                     # days 2 and 3
    assert not carry(studio, pool), "an older run never replaces a newer one"
    assert carry(pool, studio)
    hours("mac-studio", studio, 60, 84)                                     # back at noon of day 3
    assert [((at - T0) // timedelta(hours=1), host) for at, _, host in rig.ran] == [
        (3, "mac-studio"), (27, "msa2-1"), (51, "msa2-1"), (75, "mac-studio")]
    assert not rig.on("setup", pool, jobs.carry_run, "nobody", last(studio))


@pytest.mark.parametrize("times, here", [(4, 2), (2, 1), (2, 2)])
def test_a_run_limit_holds_across_a_move_out_and_back(rig, times, here):
    """The count of runs went with nothing: a limit of 4 ran 6, a limit of 2 ran 4 (t_087e291a, second reader)."""
    hourly = row("few", "0 * * * *", at=T0 + timedelta(hours=1), repeat={"times": times, "completed": 0})
    studio, pool = rig.store("studio", [hourly]), rig.store("pool", [{**hourly, "runs_on": "msa2-1"}])

    def carry(source, target):
        job = rig.on("setup", source, jobs.get_job, "few")
        return rig.on("setup", target, jobs.carry_run, "few", {**job, "repeat.completed": job["repeat"]["completed"]})

    def hours(host, home, start, end, **kwargs):
        for hour in range(start, end):
            rig.now = T0 + timedelta(hours=hour, seconds=30)
            rig.tick(host, home, **kwargs)

    hours("mac-studio", studio, 0, here + 1)
    assert carry(studio, pool)
    hours("msa2-1", pool, here + 1, 5, named_rows_only=True)
    assert carry(pool, studio)
    hours("mac-studio", studio, 5, 12)
    assert len(rig.ran) == times
    assert rig.on("setup", studio, jobs.get_job, "few")["state"] == "completed"


def test_a_named_rows_tick_frees_its_lock_while_a_job_runs(rig, monkeypatch):
    """The next tick is another process a minute later: a slow job must not make it skip the others."""
    home = rig.store("pool", [row("slow", runs_on="msa2-1")])
    monkeypatch.setattr(jobs, "_hermes_now", lambda: datetime.now(UTC))
    started, end, free = threading.Event(), threading.Event(), []

    def submit(_job, _pool, _fn):
        def run():
            started.set()
            end.wait(30)
        return scheduler._get_parallel_pool(None).submit(run)
    monkeypatch.setattr(scheduler, "_submit_with_guard", submit)
    first = threading.Thread(target=rig.cli, args=("msa2-1", home, "--named-rows-only", "--lane", "script"))
    first.start()
    assert started.wait(30)
    for _ in range(300):
        lock = rig.on("msa2-1", home, lambda: scheduler._acquire_tick_lock(scheduler._get_lock_paths("script")[1]))
        if lock is not None:
            free.append(first.is_alive())
            scheduler._release_tick_lock(lock)
            break
        end.wait(0.1)
    end.set()
    first.join(30)
    assert free == [True] and not first.is_alive(), "the command itself waits for its job"
