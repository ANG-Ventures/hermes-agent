"""Resources bound to a card's lifetime (t_2df204e5): a run records what it started; once the
card is done/archived the dispatcher sweep stops it, unless the body says ``keep-alive:``."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_resources as kres


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    # The fixture hosts (ace-ai, ace-media) must read as remote on whichever box runs the suite.
    monkeypatch.setattr(kres, "_this_host", lambda: "kres-test-box")
    kb.init_db()
    # The fleet registry the sweep binds hosts to (live shape: kanban-reach-matrix.json aliases).
    (home / "fleet").mkdir()
    (home / "fleet" / "kanban-reach-matrix.json").write_text(
        json.dumps({"schema": 1, "aliases": ["ace-ai", "ace-media"], "hosts": {}}))
    return home


def _running_card(conn, body: str = "") -> tuple[str, int]:
    tid = kb.create_task(conn, title="drill", body=body, assignee="daedalus")
    assert kb.claim_task(conn, tid) is not None
    return tid, int(kb.get_task(conn, tid).current_run_id)


class _Runner:
    def __init__(self, rc: int = 0):
        self.rc, self.calls = rc, []

    def __call__(self, argv):
        self.calls.append(argv)
        return self.rc, "" if self.rc == 0 else "boom"


def _quiet(_board, _line):
    pass


def test_fresh_and_legacy_runs_carry_an_empty_resources_list(kanban_home, tmp_path):
    with kbc.connect_closing() as conn:
        tid, run = _running_card(conn)
        assert json.loads(conn.execute("SELECT resources FROM task_runs WHERE id=?", (run,)).fetchone()[0]) == []
    # Legacy board: task_runs without the column gains it with the [] default (additive migration).
    db = tmp_path / "legacy.db"
    seed = sqlite3.connect(db)
    seed.executescript(kb.SCHEMA_SQL.split("CREATE TABLE IF NOT EXISTS task_runs")[0])
    create_runs, _ = kbc._REBUILD_SPECS["task_runs"]
    seed.execute(create_runs.replace(", resources TEXT NOT NULL DEFAULT '[]'", ""))
    seed.execute("INSERT INTO tasks (id, title, status, created_at) VALUES ('t_00000001','x','done',0)")
    seed.execute("INSERT INTO task_runs (task_id, status, started_at) VALUES ('t_00000001','done',0)")
    seed.commit()
    assert "resources" not in {r[1] for r in seed.execute("PRAGMA table_info(task_runs)")}
    seed.close()
    conn = kbc.connect(db)
    try:
        assert conn.execute("SELECT resources FROM task_runs").fetchone()[0] == "[]"
        assert kres.release_finished(conn, runner=_Runner(), notify=_quiet) == []
    finally:
        conn.close()


def test_finished_card_stops_what_its_run_started(kanban_home):
    runner, lines = _Runner(), []
    with kbc.connect_closing() as conn:
        tid, run = _running_card(conn)
        kres.kanban_run_resource(conn, tid, "compose", "mem0-rt-s", "local")
        kres.kanban_run_resource(conn, tid, "vm", "win11-ai", "ace-ai")
        # Still running: the sweep leaves it alone.
        assert kres.release_finished(conn, runner=runner, notify=_quiet) == []
        assert kb.complete_task(conn, tid, summary="ok")
        acts = kres.release_finished(conn, runner=runner, notify=lambda b, l: lines.append(l))
        assert {a["action"] for a in acts} == {"stopped"}
        assert runner.calls[0] == ["docker", "compose", "--project-name=mem0-rt-s", "stop"]
        assert runner.calls[1][:4] == ["ssh", "-o", "BatchMode=yes", "-o"]
        assert runner.calls[1][-3:] == ["--", "ace-ai", "sudo -n virsh shutdown -- win11-ai"]
        assert len(lines) == 2 and all(tid in line for line in lines)
        assert kres.outstanding(conn, tid) == []
        assert {r["state"] for r in kres.list_resources(conn, tid)} == {"stopped"}
        # Idempotent: a second tick has nothing to do.
        assert kres.release_finished(conn, runner=runner, notify=_quiet) == []
        kinds = [e.kind for e in kb.list_events(conn, tid)]
        assert kinds.count("resource_started") == 2 and kinds.count("resource_stopped") == 2


def test_keep_alive_in_the_body_keeps_it(kanban_home):
    runner = _Runner()
    with kbc.connect_closing() as conn:
        tid, _ = _running_card(conn, body="host: studio\nkeep-alive: Ace uses this VM daily\n")
        kres.kanban_run_resource(conn, tid, "container", "keepme", "local")
        kb.complete_task(conn, tid, summary="ok")
        acts = kres.release_finished(conn, runner=runner, notify=_quiet)
        assert [a["action"] for a in acts] == ["kept"] and runner.calls == []
        assert kres.list_resources(conn, tid)[0]["kept_reason"] == "Ace uses this VM daily"
        assert kres.outstanding(conn, tid) == []


def test_archive_releases_too_and_failed_stops_stay_open_for_closeout(kanban_home):
    runner = _Runner(rc=1)
    with kbc.connect_closing() as conn:
        tid, _ = _running_card(conn)
        kres.kanban_run_resource(conn, tid, "gpu-resident", "user:zerank-native.service", "ace-ai")
        kb.archive_task(conn, tid)
        for _ in range(kres.MAX_STOP_ATTEMPTS):
            kres.release_finished(conn, runner=runner, notify=_quiet)
        assert "systemctl --user stop -- zerank-native.service" in runner.calls[0][-1]
        (left,) = kres.outstanding(conn, tid)
        assert left["state"] == "stop_failed" and "rc=1" in left["last_error"]
        kres.release_finished(conn, runner=runner, notify=_quiet)
        assert len(runner.calls) == kres.MAX_STOP_ATTEMPTS  # gives up; no stop storm
        assert kres.mark(conn, tid, "gpu-resident", "user:zerank-native.service", "ace-ai", "stopped",
                         reason="stopped by hand") == 1
        assert kres.outstanding(conn, tid) == []


@pytest.mark.parametrize("rid", ["a;rm -rf /", "$(id)", "x y", ""])
def test_registration_refuses_shell_tokens_and_finished_cards(kanban_home, rid):
    with kbc.connect_closing() as conn:
        tid, _ = _running_card(conn)
        with pytest.raises(ValueError):
            kres.kanban_run_resource(conn, tid, "container", rid, "local")
        kb.complete_task(conn, tid, summary="ok")
        with pytest.raises(ValueError, match="finished card"):
            kres.kanban_run_resource(conn, tid, "container", "ok", "local")


@pytest.mark.parametrize("host", ["-v", "-oProxyCommand=id", "ace@ace-ai", "/tmp/x", "evil-box", ""])
def test_registration_refuses_option_shaped_and_unregistered_hosts(kanban_home, host):
    with kbc.connect_closing() as conn:
        tid, _ = _running_card(conn)
        with pytest.raises(ValueError, match="resource host"):
            kres.kanban_run_resource(conn, tid, "container", "ok", host)
        assert kres.kanban_run_resource(conn, tid, "container", "ok", "ACE-AI")["resource"]["host"] == "ace-ai"


@pytest.mark.parametrize("rid", ["--help", "-f"])
def test_registration_refuses_option_shaped_ids(kanban_home, rid):
    with kbc.connect_closing() as conn:
        tid, _ = _running_card(conn)
        with pytest.raises(ValueError, match="resource id"):
            kres.kanban_run_resource(conn, tid, "container", rid, "local")


@pytest.mark.parametrize("kind", sorted(kres.STOP_VERBS))
def test_an_option_shaped_id_planted_in_the_row_is_never_an_option(kind):
    """Defence past registration: whatever reaches the argv sits after ``--`` (or inside ``--opt=``)."""
    for rid in ("--help", "user:--help"):
        argv = kres._stop_argv({"kind": kind, "id": rid, "host": "local"})
        idx = argv.index("--") if "--" in argv else None
        bare = [a for a in argv if a in (rid, rid[len("user:"):])]
        if idx is None:  # compose: the id is glued to its own option
            assert bare == [] and f"--project-name={rid}" in argv
        else:
            assert bare and all(argv.index(a) > idx for a in bare)
    remote = kres._stop_argv({"kind": kind, "id": "x", "host": "-v"})
    assert remote[remote.index("--") + 1] == "-v"  # ssh never parses the host as an option


def test_sweep_refuses_a_planted_row_without_running_it(kanban_home):
    runner = _Runner()
    with kbc.connect_closing() as conn:
        tid, run = _running_card(conn)
        planted = [{"kind": "container", "id": "--help", "host": "local", "started_at": 0, "state": "started"},
                   {"kind": "vm", "id": "win11-ai", "host": "-v", "started_at": 0, "state": "started"},
                   {"kind": "vm", "id": "win11-ai", "host": "evil-box", "started_at": 0, "state": "started"}]
        conn.execute("UPDATE task_runs SET resources = ? WHERE id = ?", (kres._dump(planted), run))
        conn.commit()
        kb.complete_task(conn, tid, summary="ok")
        acts = kres.release_finished(conn, runner=runner, notify=_quiet)
        assert runner.calls == []
        assert [a["action"] for a in acts] == ["stop_failed"] * 3
        assert all(a["error"].startswith("refused: ") for a in acts)
        assert len(kres.outstanding(conn, tid)) == 3  # left open for the ang-closeout Resources step


def test_fleet_hosts_fails_closed(tmp_path):
    assert kres.fleet_hosts(tmp_path) == frozenset()
    (tmp_path / "allocation-policy.json").write_text("{not json")
    (tmp_path / "kanban-pool.json").write_text(json.dumps({"hosts": {"ci-box": {}, "-v": {}, "a@b": {}}}))
    assert kres.fleet_hosts(tmp_path) == {"ci-box"}


def test_fleet_hosts_reads_the_legacy_policy_name_counted(tmp_path):
    """t_fc257547: a fleet dir holding only the pre-rename placement-policy.json still contributes its hosts,
    and the read is counted in <kanban home>/var/ci-box/deprecated-name-reads.log."""
    from hermes_cli import kanban_db as kb

    home = kb.kanban_home()
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    (fleet / "placement-policy.json").write_text(json.dumps({"hosts": {"ace-media": {}}}))
    assert kres.fleet_hosts(fleet) == {"ace-media"}
    log = (home / "var" / "ci-box" / "deprecated-name-reads.log").read_text()
    assert f"file:{fleet / 'placement-policy.json'}" in log
    (fleet / "allocation-policy.json").write_text(json.dumps({"hosts": {"ace-ai": {}}}))
    assert kres.fleet_hosts(fleet) == {"ace-ai"}          # the new name wins; the old one is not read


def test_keep_alive_needs_a_reason():
    assert kres.keep_alive_reason("keep-alive:   \n") is None
    assert kres.keep_alive_reason("blah\n  Keep-Alive: serving voice\n") == "serving voice"
    assert kres.keep_alive_reason("we do not keep-alive: inline") is None


def test_dispatcher_tick_runs_the_sweep(kanban_home, monkeypatch):
    from hermes_cli import kanban_db_dispatch as kbd

    seen = []
    monkeypatch.setattr(kres, "release_finished", lambda conn, board=None: seen.append(board) or [])
    with kbc.connect_closing() as conn:
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None, dry_run=True)
        assert seen == []  # a dry run never stops anything
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
        assert len(seen) == 1


def _setup_step(argv, *, timeout, text=True, **kwargs):
    """Run one step of the container fixture; a failure names the step and carries what it printed."""
    done = subprocess.run(argv, capture_output=True, text=text, timeout=timeout, check=False, **kwargs)
    if done.returncode:
        err = done.stderr if text else done.stderr.decode(errors="replace")
        pytest.fail(f"{' '.join(argv)} exited {done.returncode}: {err.strip()}", pytrace=False)
    return done.stdout


def _import_sleep_image(tag: str) -> None:
    """An image holding this host's own ``sleep`` and the libraries it loads: no registry, so no rate limit or
    network fault can skip the test."""
    sleep = shutil.which("sleep") or "sleep"
    libs = re.findall(r"(/\S+) \(0x", _setup_step(["ldd", sleep], timeout=20))
    blob = io.BytesIO()
    with tarfile.open(fileobj=blob, mode="w", dereference=True) as tar:
        for name, path in {"/bin/sleep": os.path.realpath(sleep), **{lib: os.path.realpath(lib) for lib in libs}}.items():
            tar.add(path, arcname=name)
    _setup_step(["docker", "import", "-", tag], timeout=120, text=False, input=blob.getvalue())


@pytest.mark.parametrize("broken", ["ldd", "docker"])
def test_a_broken_container_fixture_says_why(tmp_path, monkeypatch, broken):
    for tool in ("ldd", "docker"):
        (tmp_path / tool).write_text(f"#!/bin/sh\necho 'the {tool} reason' >&2\nexit {int(tool == broken)}\n")
        (tmp_path / tool).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    with pytest.raises(pytest.fail.Exception, match=f"the {broken} reason"):
        _import_sleep_image("unused")


def test_real_container_is_stopped_by_the_sweep(kanban_home):
    """The closing-condition fixture: a throwaway container started under a card is gone after
    the card completes and one sweep runs. Skipped where docker is not usable. Only a Linux host's
    own ``sleep`` runs in a container; elsewhere (Docker Desktop) it is ``alpine:3``, and a host that
    cannot start that skips."""
    try:
        ok = subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        pytest.skip("docker not available")
    name = f"kres-test-{uuid.uuid4().hex[:8]}"
    run = ["docker", "run", "-d", "--rm", "--name", name]
    try:
        if sys.platform == "linux":
            _import_sleep_image(name)
            _setup_step([*run, name, "/bin/sleep", "300"], timeout=120)
        else:
            started = subprocess.run([*run, "alpine:3", "sleep", "300"], capture_output=True, text=True,
                                     timeout=120, check=False)
            if started.returncode:
                pytest.skip(f"cannot start alpine:3: {started.stderr.strip()}")
        with kbc.connect_closing() as conn:
            tid, _ = _running_card(conn)
            kres.kanban_run_resource(conn, tid, "container", name, "local")
            kb.complete_task(conn, tid, summary="ok")
            (act,) = kres.release_finished(conn, notify=_quiet)
            assert act["action"] == "stopped"
        ps = subprocess.run(["docker", "ps", "-q", "--filter", f"name=^{name}$"], capture_output=True, text=True,
                            timeout=20)
        assert ps.stdout.strip() == ""
    finally:
        # Bounded: on ci-box 11-03 an untimed `docker rm -f` under a stalled daemon outlived pytest and
        # spun at ~8 cores for 7h03m. subprocess.run kills the child on TimeoutExpired.
        try:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            try:
                subprocess.run(["docker", "kill", name], capture_output=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                pass
        with contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(["docker", "rmi", "-f", name], capture_output=True, timeout=60, check=False)


def test_a_resource_another_live_card_still_owns_is_not_stopped(kanban_home):
    """Prism 073bd4651d4b: card B re-ran the idempotent `winvm start` and recorded the same VM."""
    runner = _Runner()
    with kbc.connect_closing() as conn:
        a, _ = _running_card(conn)
        b, _ = _running_card(conn)
        kres.kanban_run_resource(conn, a, "vm", "win11-ai", "ace-ai")
        kres.kanban_run_resource(conn, b, "vm", "win11-ai", "ace-ai")
        kb.complete_task(conn, a, summary="ok")
        assert kres.release_finished(conn, runner=runner, notify=_quiet) == []
        assert runner.calls == [] and kres.list_resources(conn, a)[0]["state"] == "started"
        kb.complete_task(conn, b, summary="ok")
        acts = kres.release_finished(conn, runner=runner, notify=_quiet)
        assert len(runner.calls) == 1  # one stop for the shared VM, both records settled
        assert [x["action"] for x in acts] == ["stopped", "stopped"]
        assert kres.outstanding(conn, a) == [] and kres.outstanding(conn, b) == []


def test_an_overlapping_sweep_never_stops_a_claimed_resource_twice(kanban_home):
    """Prism 7eb1a4776d4e: a second sweep running while the first is mid-stop selects nothing."""
    inner = []
    with kbc.connect_closing() as conn:
        tid, _ = _running_card(conn)
        kres.kanban_run_resource(conn, tid, "container", "c1", "local")
        kb.complete_task(conn, tid, summary="ok")

        def runner(argv):
            with kbc.connect_closing() as other:
                inner.extend(kres.release_finished(other, runner=lambda a: pytest.fail("double stop"),
                                                   notify=_quiet))
            return 0, ""

        (act,) = kres.release_finished(conn, runner=runner, notify=_quiet)
        assert act["action"] == "stopped" and inner == []
        assert kres.list_resources(conn, tid)[0]["state"] == "stopped"


def test_a_stale_claim_is_retaken(kanban_home, monkeypatch):
    runner = _Runner()
    with kbc.connect_closing() as conn:
        tid, run = _running_card(conn)
        kres.kanban_run_resource(conn, tid, "container", "c1", "local")
        kb.complete_task(conn, tid, summary="ok")
        items = kres._load(conn.execute("SELECT resources FROM task_runs WHERE id=?", (run,)).fetchone()[0])
        items[0].update(state="stopping", claim="dead", claimed_at=1)  # a sweep that died mid-stop
        conn.execute("UPDATE task_runs SET resources=? WHERE id=?", (kres._dump(items), run))
        conn.commit()
        assert kres.outstanding(conn, tid)[0]["state"] == "stopping"
        (act,) = kres.release_finished(conn, runner=runner, notify=_quiet)
        assert act["action"] == "stopped" and len(runner.calls) == 1


def test_a_reregistration_during_the_stop_keeps_its_started_state(kanban_home):
    """Prism 8fe56a8f0513: the stale stop result never overwrites the new generation."""
    with kbc.connect_closing() as conn:
        tid, run = _running_card(conn)
        kres.kanban_run_resource(conn, tid, "container", "c1", "local")
        kb.complete_task(conn, tid, summary="ok")

        def runner(argv):
            with kbc.connect_closing() as other:
                other.execute("UPDATE tasks SET status='running' WHERE id=?", (tid,))  # reopened
                other.commit()
                kres.kanban_run_resource(other, tid, "container", "c1", "local", run_id=run)
            return 0, ""

        kres.release_finished(conn, runner=runner, notify=_quiet)
        (rec,) = kres.list_resources(conn, tid)
        assert rec["state"] == "started" and "claim" not in rec
        assert kres.outstanding(conn, tid) == [rec]


def test_a_slow_batch_renews_each_claim_before_its_stop(kanban_home, monkeypatch):
    """Prism 275dd68484f0/f906e655a576: stops whose cumulative time exceeds STALE_CLAIM_S never let a
    later claim go stale, so an overlapping sweep cannot retake it and stop it twice."""
    clock = [1_000_000]
    monkeypatch.setattr(kres.time, "time", lambda: clock[0])
    stops, inner = [], []
    with kbc.connect_closing() as conn:
        tid, _ = _running_card(conn)
        for i in range(4):
            kres.kanban_run_resource(conn, tid, "container", f"c{i}", "local")
        kb.complete_task(conn, tid, summary="ok")

        def runner(argv):
            stops.append(argv)
            clock[0] += kres.STOP_TIMEOUT_S + 30  # each stop near its timeout: 4 x 120 s > STALE_CLAIM_S
            with kbc.connect_closing() as other:
                inner.extend(kres.release_finished(other, runner=lambda a: pytest.fail("double stop"),
                                                   notify=_quiet))
            return 0, ""

        acts = kres.release_finished(conn, runner=runner, notify=_quiet)
        assert len(stops) == 4 and inner == []
        assert [a["action"] for a in acts] == ["stopped"] * 4


def test_a_claim_lost_before_its_stop_skips_the_stop(kanban_home, monkeypatch):
    with kbc.connect_closing() as conn:
        tid, run = _running_card(conn)
        kres.kanban_run_resource(conn, tid, "container", "c0", "local")
        kb.complete_task(conn, tid, summary="ok")
        real = kres._renew_claims

        def steal(c, members):
            items = kres._load(c.execute("SELECT resources FROM task_runs WHERE id=?", (run,)).fetchone()[0])
            items[0]["claim"] = "other-sweep"
            c.execute("UPDATE task_runs SET resources=? WHERE id=?", (kres._dump(items), run))
            c.commit()
            return real(c, members)

        monkeypatch.setattr(kres, "_renew_claims", steal)
        acts = kres.release_finished(conn, runner=lambda a: pytest.fail("stopped a claim it lost"), notify=_quiet)
        assert acts == []
        assert kres.list_resources(conn, tid)[0]["claim"] == "other-sweep"


def test_a_paused_sweep_cannot_resume_a_claim_another_sweep_resolved(kanban_home):
    """Prism 3e65b63c1c05: a stale ``stopping`` record settled as kept drops its claim, and a claim is only
    ever renewed or settled while the record is still ``stopping``."""
    with kbc.connect_closing() as conn:
        tid, run = _running_card(conn, body="keep-alive: Ace is gaming")
        kres.kanban_run_resource(conn, tid, "container", "c1", "local")
        kb.complete_task(conn, tid, summary="ok")
        items = kres._load(conn.execute("SELECT resources FROM task_runs WHERE id=?", (run,)).fetchone()[0])
        items[0].update(state="stopping", claim="paused", claimed_at=1)  # sweep A paused mid-stop, claim now stale
        conn.execute("UPDATE task_runs SET resources=? WHERE id=?", (kres._dump(items), run))
        conn.commit()
        (act,) = kres.release_finished(conn, runner=lambda a: pytest.fail("stopped a keep-alive"), notify=_quiet)
        assert act["action"] == "kept"
        (rec,) = kres.list_resources(conn, tid)
        assert rec["state"] == "kept" and "claim" not in rec and "claimed_at" not in rec
        member = [(run, tid, "paused", {})]
        assert kres._renew_claims(conn, member) is False  # sweep A resumes: nothing of its own to stop
        # Even a record that kept the token is not ours once it left ``stopping``.
        items = kres._load(conn.execute("SELECT resources FROM task_runs WHERE id=?", (run,)).fetchone()[0])
        items[0]["claim"] = "paused"
        conn.execute("UPDATE task_runs SET resources=? WHERE id=?", (kres._dump(items), run))
        conn.commit()
        assert kres._renew_claims(conn, member) is False
        assert kres.list_resources(conn, tid)[0]["state"] == "kept"
