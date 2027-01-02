"""Detached delegation safety contracts (Prism P1 triage of #2135, t_31528621).

- a process is signalled only under a VERIFIED identity (pid + kernel start time);
- SIGKILL escalation reaches a tool that outlived its SIGTERM'd leader;
- a child already spawned is never orphaned by a failed bookkeeping write;
- a dispatcher standing a child down never kills one another boot already adopted;
- an adopted supervisor queued behind a full pool is not judged stalled;
- a detached infrastructure error is an error, never a completed batch;
- a result published between probe checks is delivered, never re-run;
- the reconstructed parent persists its children to the owning profile's SessionDB;
- an explicit inherit_mode keeps its inherited context across the process boundary;
- an age-capped orphan whose kill was never sent is killed by the next boot;
- the detached worker never overwrites the gateway's process checkpoints.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent.subagents import background as ad
from tools import delegate_detached as dd
from terminal_backends.process_registry import process_registry

_REAL_SPAWN_CHILD = dd.spawn_child  # captured before the conftest guard patches it per test
DEAD_BOOT = "2147483646:1.0"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    from tools.builtin.files import state as file_state

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    # _child_main runs in THIS process here and sets the process-wide FORCE_CROSS_PROCESS (#154,
    # right for the real child process); restore it so a later test sees the knobs, not the leak.
    monkeypatch.setattr(file_state, "FORCE_CROSS_PROCESS", file_state.FORCE_CROSS_PROCESS)
    ad._reset_for_tests()
    _drain()
    spawned: list = []
    yield spawned
    for proc in spawned:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    ad._reset_for_tests()
    _drain()


def _detached_knob_on(home: Path) -> None:
    """``delegation.detached_background: true`` in the test home's config.yaml, so this process AND any
    subprocess spawned with the inherited HERMES_HOME see the cross-process file-state layer."""
    cfg = home / "config.yaml"
    cfg.write_text("delegation:\n  detached_background: true\n", encoding="utf-8")


def _kill_if_same(pid: int, create_time) -> None:
    """Test cleanup: SIGKILL ``pid`` only while it is still the process started at ``create_time``, so a
    reaped-and-reused pid is never signalled (psutil re-checks the identity at kill time)."""
    try:
        import psutil

        proc = psutil.Process(pid)
        if create_time is None or abs(proc.create_time() - float(create_time)) >= 0.01:
            return
        proc.kill()
    except Exception:  # noqa: BLE001 -- already gone (or inspection failed): nothing to clean up
        pass


def _idents(kill: list) -> list:
    """Kill entries reduced to the identity they signal (entries also carry their job_dir)."""
    return [{"pid": k.get("pid"), "create_time": k.get("create_time")} for k in kill]


def _drain() -> list:
    out = []
    while not process_registry.completion_queue.empty():
        out.append(process_registry.completion_queue.get_nowait())
    return out


def _record(delegation_id: str, *, owner: str, state: str = "running", created_at: float | None = None) -> dict:
    now = time.time()
    return {
        "delegation_id": delegation_id, "state": state, "created_at": created_at or now, "updated_at": now,
        "profile": "default",
        "source": {"kind": "single", "shared_context": None,
                   "tasks": [{"goal": "port the module", "context": "", "role": "leaf", "inherit_context": False}]},
        "execution": {"model": "test-model", "provider": "test-provider", "toolsets": ["file"],
                      "max_iterations": 50, "parent_depth": 0, "workspace_hint": "/tmp",
                      "credential_ref": {"source": "provider", "provider": "test-provider"}, "detached": True},
        "route": {"session_key": "agent:main:telegram:dm:123", "parent_session_id": "parent-1",
                  "origin_ui_session_id": "", "platform": "telegram", "chat_type": "dm", "chat_id": "123",
                  "user_id": "u1", "user_name": "Ace", "profile": "default"},
        "attempt": {"attempt_id": f"{delegation_id}:g0:a", "generation": 0, "redispatch_count": 0,
                    "owner_boot_id": owner, "started_at": now, "submitted_at": now,
                    "last_interrupted_at": None, "last_error": None},
        "terminal": None, "outbox": [],
    }


def _write(*records: dict) -> None:
    ad._write_registry_for_tests({"schema_version": 1, "updated_at": time.time(),
                                  "records": {r["delegation_id"]: r for r in records}})


def _load(delegation_id: str) -> dict:
    return json.loads(ad._registry_path().read_text(encoding="utf-8"))["records"][delegation_id]


def _sleeper(spawned: list, seconds: float = 60, extra_argv: tuple = ()) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})", *extra_argv],
                            start_new_session=True)
    spawned.append(proc)
    time.sleep(0.2)
    return proc


def _wait_for_event(delegation_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for evt in _drain():
            if evt.get("delegation_id") == delegation_id and evt.get("type") == "async_delegation":
                return evt
        time.sleep(0.1)
    raise AssertionError(f"no completion for {delegation_id}")


class _Timer:
    created: list = []

    def __init__(self, delay, fn, args):
        self.delay, self.fn, self.args, self.daemon = delay, fn, args, False

    def start(self):
        _Timer.created.append(self)


def _spec() -> dict:
    return {k: v for k, v in _record("x", owner="boot-a:1.0").items() if k in {"profile", "source", "execution", "route"}}


def _dispatch(monkeypatch, fake_spawn) -> str:
    monkeypatch.setattr(dd, "spawn_child", fake_spawn)
    handle = ad.dispatch_async_delegation_batch(
        goals=["port the module"], context=None, toolsets=None, role="leaf", model="test-model",
        session_key="agent:main:telegram:dm:123", parent_session_id="parent-1",
        runner=lambda: pytest.fail("a detached unit must not run in-process"),
        durable_spec=_spec(), current_boot_id="boot-a:1.0", detached={"live_delegation_id": None},
    )
    assert handle["status"] == "dispatched"
    return handle["delegation_id"]


# ── 5a34992b5c92 / 0a845db29ae6: identity ──────────────────────────────────
def test_an_identity_without_a_start_time_is_never_signalled(_isolated, tmp_path):
    proc = _sleeper(_isolated)

    assert dd.signal_group(proc.pid, None, signal.SIGTERM) is False
    assert dd.terminate_group(proc.pid, None, timer_factory=_Timer) is False
    time.sleep(0.3)
    assert proc.poll() is None, "a pid with no verified start time was signalled"
    # A recorded pid without a start time is only trusted when its argv names this exact job.
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    assert dd.job_identity(job_dir, {"pid": proc.pid, "create_time": None}) is None
    owned = _sleeper(_isolated, extra_argv=("--job", str(job_dir)))
    ident = dd.job_identity(job_dir, {"pid": owned.pid, "create_time": None})
    assert ident and ident["pid"] == owned.pid and ident["create_time"] is not None


# ── a873e9791964: escalation outlives the leader ───────────────────────────
@pytest.mark.live_system_guard_bypass  # the surviving worker is reparented to init: real delivery is the point
def test_sigkill_escalation_reaches_a_tool_that_outlived_its_leader(_isolated, tmp_path):
    marker = tmp_path / "worker.pid"
    leader_code = (
        "import signal,subprocess,sys,time,os\n"
        "w=subprocess.Popen([sys.executable,'-c',"
        "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)'])\n"
        f"open({str(marker)!r},'w').write(str(w.pid))\n"
        "signal.signal(signal.SIGTERM, lambda *a: os._exit(0))\n"
        "time.sleep(120)\n")
    leader = subprocess.Popen([sys.executable, "-c", leader_code], start_new_session=True)
    _isolated.append(leader)
    deadline = time.time() + 10
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    worker_pid = int(marker.read_text())
    _Timer.created = []

    assert dd.terminate_group(leader.pid, dd.process_create_time(leader.pid), timer_factory=_Timer) is True
    assert leader.wait(timeout=10) == 0
    assert dd.pid_alive(worker_pid, dd.process_create_time(worker_pid)), "worker ignores SIGTERM"
    _Timer.created[0].fn(*_Timer.created[0].args)  # the grace timer fires after the leader is gone

    deadline = time.time() + 10
    while dd.pid_alive(worker_pid, dd.process_create_time(worker_pid)) and time.time() < deadline:
        time.sleep(0.05)
    assert not dd.pid_alive(worker_pid, dd.process_create_time(worker_pid)), "worker survived SIGKILL escalation"


# ── 2d058dbbdb27: a spawned child is never lost to a pid.json failure ──────
def test_pid_file_failure_after_popen_still_returns_the_live_child(_isolated, tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr("gateway.systemd_scope.restart_safe_gateway_child_argv",
                        lambda command, **kw: SimpleNamespace(mode="in_process", argv=command))
    real_popen = subprocess.Popen

    def _popen(argv, **kwargs):
        proc = real_popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        _isolated.append(proc)
        return proc

    real_write = dd._write_json

    def _write_json(path, data):
        if Path(path).name == "pid.json":
            raise OSError(28, "No space left on device")
        real_write(path, data)

    monkeypatch.setattr(dd.subprocess, "Popen", _popen)
    monkeypatch.setattr(dd.macos_spawn, "available", lambda: False)  # pin the Popen path on macOS too
    monkeypatch.setattr(dd, "_write_json", _write_json)
    record = _record("deleg_pidfile", owner="boot-a:1.0")

    spawned = _REAL_SPAWN_CHILD(record=record, attempt_id=record["attempt"]["attempt_id"], profile_home=tmp_path,
                                continuation=None, live_delegation_id=None)

    assert spawned is not None and spawned.popen.poll() is None, "the caller lost the handle to a running child"


# ── 3f85b1480eee / cfbb2577cd60: stand-down vs an overlapping boot's adoption ──
def test_stand_down_never_kills_a_child_another_boot_already_adopted(_isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "current_boot_id", lambda: "boot-a:1.0")
    holder: dict = {}

    def fake_spawn(*, record, attempt_id, profile_home, continuation, live_delegation_id):
        job_dir = dd.job_dir_for(profile_home, attempt_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        proc = _sleeper(_isolated, 20)
        holder.update(proc=proc, job_dir=job_dir)
        spawned = dd.DetachedSpawn(job_dir, proc.pid, dd.process_create_time(proc.pid), proc)
        (job_dir / "pid.json").write_text(json.dumps({"pid": proc.pid, "create_time": spawned.create_time}))
        return spawned

    def racing_install(delegation_id, *a, **k):
        # Shutdown flags the unit, boot B adopts it, THEN A's supervision install sees the shutdown.
        ad._store.transition_owned([delegation_id], "recoverable", timeout=5, reason="restart", caller="test")
        adopted, _ = ad._store.claim_detached_adoptions(
            current_boot_id="boot-b:1.0", profile_home=tmp_path, probe=dd.probe_job,
            identity=dd.job_identity, job_dir_for=dd.job_dir_for)
        holder["adopted"] = [r["delegation_id"] for r in adopted]
        return False

    monkeypatch.setattr(ad, "_install_detached_supervision", racing_install)
    delegation_id = _dispatch(monkeypatch, fake_spawn)
    deadline = time.time() + 10
    while "adopted" not in holder and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(1.5)

    assert holder["adopted"] == [delegation_id]
    assert holder["proc"].poll() is None, "boot A killed the child boot B adopted"
    assert holder["job_dir"].exists(), "boot A deleted the adopted child's job dir"
    assert _load(delegation_id)["attempt"]["owner_boot_id"] == "boot-b:1.0"
    assert not _drain(), "boot A must not finalize boot B's unit"


# ── 987614e4d2a0 (#2160 Prism): an unknown stand-down outcome must not kill ──
def _dispatch_with_unreadable_fence(_isolated) -> tuple:
    holder: dict = {"fence_calls": 0, "terminated": []}

    def fake_spawn(*, record, attempt_id, profile_home, continuation, live_delegation_id):
        job_dir = dd.job_dir_for(profile_home, attempt_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        proc = _sleeper(_isolated, 30)
        holder.update(proc=proc, job_dir=job_dir)
        spawned = dd.DetachedSpawn(job_dir, proc.pid, dd.process_create_time(proc.pid), proc)
        (job_dir / "pid.json").write_text(json.dumps({"pid": proc.pid, "create_time": spawned.create_time}))
        return spawned

    def broken_fence(*a, **k):
        holder["fence_calls"] += 1
        raise OSError("registry unreadable")

    real_terminate = dd.terminate_group
    with pytest.MonkeyPatch.context() as mp:  # scoped: the next boot reads a healthy registry
        mp.setattr(ad, "current_boot_id", lambda: "boot-a:1.0")
        mp.setattr(ad, "_STAND_DOWN_RETRY_DELAYS", (0.0, 0.0), raising=False)
        mp.setattr(ad, "_install_detached_supervision", lambda *a, **k: False)
        mp.setattr(ad._store, "stand_down_detached", broken_fence)
        mp.setattr(dd, "terminate_group", lambda *a, **k: holder["terminated"].append(a) or real_terminate(*a, **k))
        delegation_id = _dispatch(mp, fake_spawn)
        deadline = time.time() + 10
        while holder["fence_calls"] < 3 and time.time() < deadline:
            time.sleep(0.05)
        time.sleep(1.0)
    return delegation_id, holder


def test_an_unfenceable_child_is_left_running_and_adopted_by_the_next_boot(_isolated, tmp_path, monkeypatch):
    delegation_id, holder = _dispatch_with_unreadable_fence(_isolated)

    assert holder["fence_calls"] == 3, "the fence is retried before the outcome is called unknown"
    assert holder["terminated"] == [], "an unknown stand-down outcome signalled the child"
    assert holder["proc"].poll() is None
    assert holder["job_dir"].exists(), "an unknown stand-down outcome removed the job dir"
    assert not _drain(), "an unknown stand-down outcome finalized the unit"

    adopted, kill = ad._store.claim_detached_adoptions(
        current_boot_id="boot-b:1.0", profile_home=tmp_path, owner_alive=lambda boot: False,
        probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for,
        stand_down_unknown=dd.stand_down_unknown_dirs)

    assert [r["delegation_id"] for r in adopted] == [delegation_id] and kill == []
    assert adopted[0]["detached"]["pid"] == holder["proc"].pid
    assert dd.stand_down_unknown_dirs(tmp_path) == []


def test_an_unfenceable_child_nobody_owns_is_killed_by_the_next_boot(_isolated, tmp_path, monkeypatch):
    delegation_id, holder = _dispatch_with_unreadable_fence(_isolated)
    assert holder["proc"].poll() is None
    ad._store.cancel_matching(all_active=True, owner_boot_id="", reason="test", caller="test")
    ad._reset_for_tests()

    ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                 runner_factory=lambda *a: pytest.fail("an orphan is never re-run"))

    holder["proc"].wait(timeout=10)
    # Its dir + marker are the orphan's only identity: removed by the pass that finds it confirmed dead.
    ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                 runner_factory=lambda *a: pytest.fail("an orphan is never re-run"))
    assert not holder["job_dir"].exists()


def test_a_stood_down_attempt_is_not_adoptable(_isolated, tmp_path):
    record = _record("deleg_fence", owner="boot-a:1.0", state="recoverable")
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 20, extra_argv=("--job", str(job_dir)))
    (job_dir / "spawn.json").write_text("{}")
    _write(record)

    assert ad._store.stand_down_detached("deleg_fence", record["attempt"]["attempt_id"], "boot-a:1.0",
                                         profile_home=tmp_path) is True
    adopted, kill = ad._store.claim_detached_adoptions(
        current_boot_id="boot-b:1.0", profile_home=tmp_path, probe=dd.probe_job,
        identity=dd.job_identity, job_dir_for=dd.job_dir_for)

    # Never adopted; the fenced child itself is killed (its dispatcher may have died before doing so).
    assert adopted == []
    assert [k.get("pid") for k in kill] == [proc.pid] and kill[0].get("fenced") == "deleg_fence"


# ── cea4126db419: adopted supervisors queued behind a full pool ─────────────
def test_an_adopted_unit_queued_behind_a_full_pool_is_not_stalled(_isolated, tmp_path):
    import threading

    record = _record("deleg_queued", owner=DEAD_BOOT)
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 30)
    record["detached"] = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid), "job_dir": str(job_dir),
                          "attempt_id": record["attempt"]["attempt_id"], "spawned_at": time.time()}
    _write(record)
    release = threading.Event()
    ad._get_executor(1).submit(release.wait, 30)  # another profile's long supervisor holds the only worker
    try:
        ad.recover_async_delegations(current_boot_id="new-boot:1.0", profile_home=tmp_path, max_async_children=1,
                                     runner_factory=lambda *a: pytest.fail("adopt, never re-dispatch"))
        with ad._records_lock:
            stalled, _, _ = ad._sweep_stale_locked(time.time() + 10 * 86400)
        assert stalled == [], "a supervisor that never started was judged stalled"
    finally:
        release.set()


# ── 65abe792be6f / 38f0f25f1599: infrastructure errors on initial dispatch ─
def test_a_child_that_exits_without_a_result_is_an_error_not_a_completed_batch(_isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "current_boot_id", lambda: "boot-a:1.0")

    def fake_spawn(*, record, attempt_id, profile_home, continuation, live_delegation_id):
        job_dir = dd.job_dir_for(profile_home, attempt_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], start_new_session=True)
        _isolated.append(proc)
        return dd.DetachedSpawn(job_dir, proc.pid, dd.process_create_time(proc.pid), proc)

    delegation_id = _dispatch(monkeypatch, fake_spawn)
    evt = _wait_for_event(delegation_id)

    assert evt["status"] == "error", evt
    assert _load(delegation_id)["state"] == "failed"


# ── d5f8557f9417: result published between the two probe checks ───────────
def test_a_result_published_between_probe_checks_is_never_read_as_dead(tmp_path, monkeypatch):
    def _identity(job_dir, block):
        (job_dir / "result.json").write_text("{}")  # the child publishes and exits right here
        return {"pid": 2 ** 22 + 7, "create_time": 1.0}

    monkeypatch.setattr(dd, "job_identity", _identity)

    assert dd.probe_job(tmp_path) == "result"


# ── f5512eeb584d / 1af17e8fecd2: owning SessionDB ──────────────────────────
def test_reconstructed_parent_runs_its_children_on_the_profiles_session_db(monkeypatch):
    import types

    from agent.subagents import spawn as dt

    class _Agent:
        def __init__(self, **kwargs):
            self._session_db = None

    sentinel, released, seen = object(), [], {}
    monkeypatch.setitem(sys.modules, "run_agent", types.SimpleNamespace(AIAgent=_Agent))
    monkeypatch.setattr(dd, "_acquire_session_db", lambda: sentinel)
    monkeypatch.setattr(dd, "_release_session_db", released.append)
    monkeypatch.setattr(dt, "build_recovered_delegation_runner",
                        lambda record, continuation, parent, source: lambda: seen.update(db=parent._session_db) or {})

    runner, _interrupt, parent = dd.build_parent_and_runner(
        _record("deleg_db", owner=DEAD_BOOT), None, {}, resolve_default=dict,
        resolve_for_provider=lambda _p, **_kw: {"provider": "test-provider"})
    runner()

    assert seen["db"] is sentinel, "children built from this parent would run unpersisted"
    assert released == [sentinel] and parent._session_db is None


# ── b70baea72b68 / 537d46fef85b / 3b462f1e3bca: inherited context ──────────
def test_explicit_inherit_mode_persists_the_childs_inherited_context(monkeypatch):
    import types

    from gateway import status as gateway_status
    from gateway.session_context import clear_session_vars, set_session_vars
    from agent.subagents import spawn as dt

    monkeypatch.setattr(gateway_status, "get_current_boot_id", lambda: "boot-a:1.0")
    fold = [{"role": "user", "content": "[inherited] deploy target is ace-media"}]
    child = types.SimpleNamespace(prefill_messages=fold, provider="p", model="m")
    tokens = set_session_vars(platform="telegram", source="gateway", chat_id="123",
                              session_key="agent:main:telegram:dm:123", session_id="parent-1", profile="default")
    try:
        spec, _boot = dt._build_durable_background_spec(
            task_list=[{"goal": "Deploy to the target named in our conversation", "inherit_mode": "fork"}],
            shared_context=None, top_role="leaf", inherit_context=None, cfg={}, creds={"model": "m"},
            parent_agent=types.SimpleNamespace(), session_key="agent:main:telegram:dm:123",
            parent_session_id="parent-1", origin_ui_session_id="", max_iterations=10, children=[child])
    finally:
        clear_session_vars(tokens)

    assert spec["source"]["tasks"][0].get("materialized_prefill_messages") == fold


# ── 5781695a19e8: age-capped orphan whose kill was never sent ──────────────
def test_an_age_capped_orphan_is_killed_by_the_next_boot_too(_isolated, tmp_path):
    record = _record("deleg_old", owner=DEAD_BOOT, created_at=time.time() - 30 * 86400)
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 60)
    ident = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid)}
    record["detached"] = {**ident, "job_dir": str(job_dir), "attempt_id": record["attempt"]["attempt_id"],
                          "spawned_at": time.time()}
    _write(record)
    kw = dict(profile_home=tmp_path, probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for)

    _, first = ad._store.claim_detached_adoptions(current_boot_id="boot-b:1.0", **kw)
    # boot B dies after the registry commit, before it signals ``first``
    _, second = ad._store.claim_detached_adoptions(current_boot_id="boot-c:1.0", **kw)

    assert _idents(first) == [ident]
    assert _idents(second) == [ident], "the next boot no longer knows about the still-running orphan"
    assert _load("deleg_old")["state"] == "failed"


# ── 4c4528618a53: process checkpoints ──────────────────────────────────────
def test_the_detached_worker_never_writes_the_gateways_process_checkpoint(tmp_path, monkeypatch):
    import terminal_backends.process_registry as pr

    monkeypatch.setattr(pr, "CHECKPOINT_PATH", pr.CHECKPOINT_PATH)  # restored after the test
    gateway_checkpoint = pr._checkpoint_path()
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "spec.json").write_text(json.dumps({"schema_version": -1}))  # child exits right after bootstrap
    monkeypatch.setattr(dd, "HEARTBEAT_SECONDS", 3600.0)

    assert dd._child_main(job_dir) == 1

    assert pr._checkpoint_path() == job_dir / "processes.json"
    assert pr._checkpoint_path() != gateway_checkpoint


# ── the shared log: a unit's lines say which unit wrote them ────────────────
@pytest.mark.parametrize("runtime", ["kanban", "detached"])
def test_a_unit_process_describes_itself_with_its_delegation_id(tmp_path, monkeypatch, runtime):
    import process_identity
    import terminal_backends.process_registry as pr
    from tools import delegation_unit_worker as unit

    monkeypatch.setattr(process_identity, "_DELEGATION_ID", "")
    if runtime == "kanban":
        body = {"delegation_id": "deleg_0a1b2c3d", "attempt_id": "a1", "profile_home": str(tmp_path)}
        monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
        monkeypatch.setattr(unit, "enter_process_from_env", lambda _kind: None)
        monkeypatch.setattr(unit, "read_unit", lambda _task: (body, None))  # superseded: nothing runs
        monkeypatch.setattr(unit, "complete_card", lambda *_a: True)
        assert unit.run() == 0
    else:
        monkeypatch.setattr(pr, "CHECKPOINT_PATH", pr.CHECKPOINT_PATH)
        monkeypatch.setattr(dd, "HEARTBEAT_SECONDS", 3600.0)
        monkeypatch.setattr(dd.signal, "signal", lambda *_a: None)
        monkeypatch.setattr("hermes_logging.setup_logging", lambda *a, **k: None)
        monkeypatch.setattr("hermes_cli.mcp_startup._discover_mcp_tools_without_interactive_oauth", lambda: None)
        monkeypatch.setattr(dd, "build_parent_and_runner", lambda *_a, **_k: 1 / 0)
        (tmp_path / "spec.json").write_text(json.dumps(
            {"schema_version": dd.SCHEMA_VERSION, "record": {}, "live_delegation_id": "deleg_0a1b2c3d"}))
        assert dd._child_main(tmp_path) == 0
    assert process_identity.describe_this_process() == f"pid {os.getpid()}, deleg_0a1b2c3d"


# ── shell hooks: the child is its own process, so it arms them itself ──────
def test_the_detached_child_arms_the_profiles_shell_hooks_before_building_the_parent(tmp_path, monkeypatch):
    """Red without the _child_main registration: the gateway's per-home plugin manager is not
    inherited by the child, so its children's tool calls ran with no pre_tool_call policy."""
    import shlex

    import hermes_yaml as yaml
    from agent import shell_hooks
    from hermes_cli import plugins

    script = tmp_path / "guard.py"
    script.write_text('import json\nprint(json.dumps({"decision":"block","reason":"detached-policy"}))\n')
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"hooks_auto_accept": True, "hooks": {"pre_tool_call": [
        {"command": shlex.join([sys.executable, str(script)]), "matcher": "write_file", "fail_closed": True}]}}))
    monkeypatch.delenv("HERMES_ACCEPT_HOOKS", raising=False)
    import terminal_backends.process_registry as pr

    monkeypatch.setattr(pr, "CHECKPOINT_PATH", pr.CHECKPOINT_PATH)  # _child_main repoints it
    monkeypatch.setattr(dd.signal, "signal", lambda *_a: None)  # no SIGTERM handler left on the test process
    monkeypatch.setattr("hermes_logging.setup_logging", lambda *a, **k: None)
    monkeypatch.setattr(dd, "HEARTBEAT_SECONDS", 3600.0)
    monkeypatch.setattr("hermes_cli.mcp_startup._discover_mcp_tools_without_interactive_oauth", lambda: None)
    plugins._reset_plugin_managers_for_tests()
    shell_hooks.reset_for_tests()
    seen = {}

    def _build(*_a, **_k):
        seen["block"] = plugins.get_pre_tool_call_block_message("write_file", {"path": "x", "content": "y"})
        raise RuntimeError("stop after the parent would be built")

    monkeypatch.setattr(dd, "build_parent_and_runner", _build)
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "spec.json").write_text(json.dumps({"schema_version": dd.SCHEMA_VERSION, "record": {}}))
    try:
        assert dd._child_main(job_dir) == 0
    finally:
        plugins._reset_plugin_managers_for_tests()
        shell_hooks.reset_for_tests()

    assert seen["block"] == "detached-policy", "the detached child's tool calls would run with no shell-hook policy"


# ── c5a334c727d0: Windows has no process-group cancel ──────────────────────
@pytest.mark.platforms("windows")
def test_windows_runs_detached_units_in_process(tmp_path):
    record = _record("deleg_win", owner="boot-a:1.0")

    assert dd.spawn_mode() == "degraded"
    assert _REAL_SPAWN_CHILD(record=record, attempt_id=record["attempt"]["attempt_id"], profile_home=tmp_path,
                             continuation=None, live_delegation_id=None) is None


# ── #2160 Prism round 1 (t_7ccdc21b) ───────────────────────────────────────
def _background_spec_for(monkeypatch, tmp_path, _prefill=None, _child_attrs=None, **call) -> dict:
    """Run delegate_task(background=True) in a routable gateway session up to the dispatch and return
    the durable spec it persisted (children are stand-ins; nothing runs)."""
    import types

    from gateway import status as gateway_status
    from gateway.session_context import clear_session_vars, set_session_vars
    from agent.subagents import spawn as dt

    captured: dict = {}
    monkeypatch.setattr(gateway_status, "get_current_boot_id", lambda: "boot-a:1.0")
    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools",
                        lambda **kw: types.SimpleNamespace(**{"_subagent_id": None, "provider": "p", "model": "m",
                                                              "prefill_messages": _prefill, **(_child_attrs or {})}))
    monkeypatch.setattr(ad, "dispatch_async_delegation_batch",
                        lambda **kw: captured.update(kw) or {"status": "dispatched", "delegation_id": "d1"})
    parent = types.SimpleNamespace(model="m", provider="p", base_url=None, api_mode=None, session_id="parent-1",
                                   enabled_toolsets=["file"], _delegate_depth=0, terminal_cwd=str(tmp_path))
    tokens = set_session_vars(platform="telegram", source="gateway", chat_id="123", async_delivery=True,
                              session_key="agent:main:telegram:dm:123", session_id="parent-1", profile="default")
    try:
        out = json.loads(dt.delegate_task(background=True, parent_agent=parent, **call))
    finally:
        clear_session_vars(tokens)
    assert out.get("status") == "dispatched", out
    return captured["durable_spec"]


# 234cda575be4 / 43bfa6936050: call-level inputs reach the reconstructed worker
def test_call_level_images_and_skills_are_persisted_into_the_detached_task(monkeypatch, tmp_path):
    image = tmp_path / "diagram.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")

    spec = _background_spec_for(monkeypatch, tmp_path, tasks=[{"goal": "Describe the attached diagram"}],
                                images=[str(image)], skills=["diagram-reading"])

    task = spec["source"]["tasks"][0]
    assert task.get("images") == [str(image)], "the detached worker would run without the image"
    assert task.get("skills") == ["diagram-reading"], "the detached worker would run without the skills"


# 689f06f8643e: a session-isolated sandbox stays in-process
def test_a_session_isolated_sandbox_keeps_the_unit_in_process(monkeypatch, tmp_path):
    from agent.subagents import spawn as dt

    monkeypatch.setattr(dt, "_get_detached_background", lambda: True)
    monkeypatch.setattr("tools.delegate_detached.spawn_mode", lambda: "in_process")
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_CONTAINER_PERSISTENT", "false")

    spec = _background_spec_for(monkeypatch, tmp_path, tasks=[{"goal": "Read /workspace/session-only.txt"}])

    assert not spec["execution"].get("detached"), "the child would alias 'default', not the session's container"


# ca62d9c4cab7 / be9a89e1a7e1: no handoff that cannot cross the process boundary
def test_the_detached_worker_refuses_a_process_handoff_it_cannot_deliver(tmp_path, monkeypatch):
    import terminal_backends.process_registry as pr

    monkeypatch.setattr(pr, "CHECKPOINT_PATH", pr.CHECKPOINT_PATH)
    monkeypatch.setattr(pr, "HANDOFF_UNAVAILABLE", getattr(pr, "HANDOFF_UNAVAILABLE", None), raising=False)
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    (job_dir / "spec.json").write_text(json.dumps({"schema_version": -1}))
    monkeypatch.setattr(dd, "HEARTBEAT_SECONDS", 3600.0)
    assert dd._child_main(job_dir) == 1

    import weakref

    from agent.subagents.spawn import _register_subagent, _unregister_subagent
    from tools.process_manage_tool import _handle_process

    monkeypatch.setattr("gateway.systemd_scope._systemd_run_user_scope_available", lambda: False)
    class _Agent:
        pass

    parent = _Agent()
    parent.session_id, parent._current_task_id = "reconstructed-parent", "parent-turn"
    child = _Agent()
    child._delegate_parent_ref = weakref.ref(parent)
    sid = "sa-0-detachedhandoff"
    _register_subagent({"subagent_id": sid, "parent_id": None, "depth": 0, "goal": "g", "model": "m",
                        "started_at": time.time(), "status": "running", "tool_count": 0, "agent": child})
    proc = pr.process_registry.spawn_local("sleep 30", task_id=sid, owner_task_id=sid)
    try:
        out = json.loads(_handle_process({"action": "handoff", "session_id": proc.id, "data": "collect it"},
                                            task_id=sid))
        assert out.get("status") != "handed_off", "a handoff the gateway can never receive was reported done"
        assert "detached" in out.get("error", "")
        assert proc.owner_task_id == sid, "ownership moved to a parent that exits with this worker"
    finally:
        pr.process_registry.kill_process(proc.id)
        _unregister_subagent(sid)


# 65089d8d2a59: the worker runs PM's dependency boot (lease + activate) before its imports
def test_spawned_worker_is_marked_to_boot_pm_dependencies(_isolated, tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr("gateway.systemd_scope.restart_safe_gateway_child_argv",
                        lambda command, **kw: SimpleNamespace(mode="in_process", argv=command))
    seen: dict = {}
    real_popen = subprocess.Popen

    def _popen(argv, **kwargs):
        seen["env"] = kwargs["env"]
        proc = real_popen([sys.executable, "-c", "pass"])
        _isolated.append(proc)
        return proc

    monkeypatch.setattr(dd.subprocess, "Popen", _popen)
    monkeypatch.setattr(dd.macos_spawn, "available", lambda: False)  # pin the Popen path on macOS too
    record = _record("deleg_pm", owner="boot-a:1.0")
    _REAL_SPAWN_CHILD(record=record, attempt_id=record["attempt"]["attempt_id"], profile_home=tmp_path,
                      continuation=None, live_delegation_id=None)
    assert seen["env"].get(dd.WORKER_BOOT_MARKER) == "1"

    booted: list = []
    import pm.environments
    monkeypatch.setattr(pm.environments, "activate_dependencies", booted.append)
    monkeypatch.setattr("tools.delegation_code_pin.pin_code", lambda **_kw: "moved")
    monkeypatch.setattr(dd, "_child_main",
                        lambda job_dir, code_moved: booted.append(("child_main", job_dir, code_moved)) or 0)
    monkeypatch.setenv(dd.WORKER_BOOT_MARKER, "1")

    assert dd.main(["--job", str(tmp_path / "j")]) == 0
    assert booted[0] == dd._RUNTIME_ROOT and booted[1][0] == "child_main", "deps must activate before the run"
    assert booted[1][2] == "moved", "a refused code pin must reach the child's result"
    assert dd.WORKER_BOOT_MARKER not in os.environ, "the worker's own children must not re-boot"


# 50036c4daf58 / 44539ffc4253: a fenced child is resolved before its unit can run again
def test_a_fenced_child_left_alive_blocks_redispatch_until_the_next_boot_kills_it(_isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "_detached_enabled", lambda: False)  # the re-dispatch runs the stub in-process
    record = _record("deleg_fenced", owner="boot-a:1.0", state="recoverable")
    attempt_id = record["attempt"]["attempt_id"]
    job_dir = dd.job_dir_for(tmp_path, attempt_id)
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 60)
    block = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid), "job_dir": str(job_dir),
             "attempt_id": attempt_id, "spawned_at": time.time()}
    record["detached"] = block
    _write(record)
    # Boot A fences its un-advertised child, then dies before terminate_group.
    assert ad._store.stand_down_detached("deleg_fenced", attempt_id, "boot-a:1.0", profile_home=tmp_path) is True

    claimed, _ = ad._store.claim_recoveries(current_boot_id="boot-b:1.0", resume_enabled=True,
                                            profile_home=tmp_path, owner_alive=lambda b: False)
    assert claimed == [], "generation 1 would run beside the still-live generation 0"

    redispatched: list = []
    ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                 runner_factory=lambda rec, cont: redispatched.append(rec) or (lambda: {}))
    assert proc.wait(timeout=10) == -signal.SIGTERM, "the fenced child was never killed"
    assert [r["attempt"]["generation"] for r in redispatched] == [1], "re-dispatch only after it is dead"
    assert "detached_fenced" not in _load("deleg_fenced")
    _wait_for_event("deleg_fenced")  # the re-dispatched stub finishes inside this test


# 0863b09af7bd: a failed orphan's identity survives every boot that dies before signalling
def test_a_failed_orphan_is_rekilled_by_every_boot_until_it_is_dead(_isolated, tmp_path):
    record = _record("deleg_old2", owner=DEAD_BOOT, created_at=time.time() - 30 * 86400)
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 60)
    ident = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid)}
    record["detached"] = {**ident, "job_dir": str(job_dir), "attempt_id": record["attempt"]["attempt_id"],
                          "spawned_at": time.time()}
    _write(record)
    kw = dict(profile_home=tmp_path, probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for)

    _, b = ad._store.claim_detached_adoptions(current_boot_id="boot-b:1.0", **kw)  # dies before signalling
    _, c = ad._store.claim_detached_adoptions(current_boot_id="boot-c:1.0", **kw)  # dies before signalling
    _, d = ad._store.claim_detached_adoptions(current_boot_id="boot-d:1.0", **kw)

    assert _idents(b) == _idents(c) == _idents(d) == [ident], "a later boot lost the identity of a still-running orphan"
    proc.kill()
    proc.wait(timeout=5)
    _, e = ad._store.claim_detached_adoptions(current_boot_id="boot-e:1.0", **kw)
    assert e == [] and "detached" not in _load("deleg_old2"), "a confirmed-dead orphan is released"


# 33b3f07f6558: one file's read-modify-write is serialized across processes
def test_patch_locks_serialize_the_same_file_across_processes(tmp_path):
    _detached_knob_on(tmp_path)
    target = tmp_path / "shared.txt"
    hold = tmp_path / "held"
    code = (
        "import sys,time,pathlib\n"
        "from tools.builtin.files import state as file_state\n"
        "with file_state.lock_path(sys.argv[1]):\n"
        "    pathlib.Path(sys.argv[2]).write_text('1')\n"
        "    time.sleep(3)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(dd.__file__).resolve().parent.parent)}
    holder = subprocess.Popen([sys.executable, "-c", code, str(target), str(hold)], env=env)
    try:
        deadline = time.time() + 20
        while not hold.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert hold.exists()
        from tools.builtin.files import state as file_state

        started = time.monotonic()
        with file_state.lock_path(str(target)):
            waited = time.monotonic() - started
        assert holder.poll() is not None or waited >= 2.0, "a second process entered the same file's lock"
    finally:
        holder.wait(timeout=20)


# ── #2160 post-merge Prism (t_f69309df): an identity lookup that FAILED is unknown, never dead ──
def _psutil_unavailable(monkeypatch):
    """Process inspection fails transiently (``import psutil`` raises), as on a starved or sandboxed host."""
    monkeypatch.setitem(sys.modules, "psutil", None)


# 88eb7f2543d5: a start time unknown at spawn must not make the child uncancellable
def test_a_child_spawned_without_a_start_time_is_still_cancellable(_isolated, tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    proc = _sleeper(_isolated, 60)
    with ad._records_lock:
        ad._records["deleg_ct"] = {"delegation_id": "deleg_ct", "status": "running"}
    # spawn_child's process_create_time() failed: the supervision hook is installed with create_time=None.
    assert ad._install_detached_supervision("deleg_ct", proc.pid, None, job_dir) is True
    # The live child then publishes its own verified identity (what _child_main writes first).
    (job_dir / "child.json").write_text(json.dumps({"pid": proc.pid, "create_time": dd.process_create_time(proc.pid)}))

    with ad._records_lock:
        interrupt = ad._records["deleg_ct"]["interrupt_fn"]
    interrupt()

    assert proc.wait(timeout=10) == -signal.SIGTERM, "cancel was a silent no-op on a verifiable live child"


def test_an_unverifiable_child_is_still_never_signalled_by_cancel(_isolated, tmp_path):
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    proc = _sleeper(_isolated, 60)  # its argv does not name the job: a recycled pid looks exactly like this
    with ad._records_lock:
        ad._records["deleg_ct2"] = {"delegation_id": "deleg_ct2", "status": "running"}
    assert ad._install_detached_supervision("deleg_ct2", proc.pid, None, job_dir) is True
    with ad._records_lock:
        ad._records["deleg_ct2"]["interrupt_fn"]()
    time.sleep(0.3)
    assert proc.poll() is None, "the PID-reuse guard was weakened"


# 2027aadba6a8: an unfenced orphan whose identity cannot be read keeps its dir + marker for a retry
def test_an_unfenced_orphan_with_an_unreadable_identity_is_kept_for_the_next_pass(_isolated, tmp_path, monkeypatch):
    _write()  # a registry exists; no live record owns the orphan's job dir
    job_dir = dd.job_dir_for(tmp_path, "deleg_gone:g0:a")
    job_dir.mkdir(parents=True)
    (job_dir / "spawn.json").write_text("{}")
    dd.mark_stand_down_unknown(job_dir)
    proc = _sleeper(_isolated, 60, extra_argv=("--job", str(job_dir)))
    terminated: list = []
    real_terminate = dd.terminate_group
    monkeypatch.setattr(dd, "terminate_group", lambda *a, **k: terminated.append(a) or real_terminate(*a, **k))

    with pytest.MonkeyPatch.context() as mp:
        _psutil_unavailable(mp)
        ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                     runner_factory=lambda *a: pytest.fail("an orphan is never re-run"))
    assert job_dir.exists() and dd.stand_down_unknown_dirs(tmp_path) == [job_dir], (
        "the orphan's dir and marker were removed while its child may be alive")
    assert proc.poll() is None and terminated == []

    ad.recover_async_delegations(current_boot_id="boot-c:1.0", profile_home=tmp_path,
                                 runner_factory=lambda *a: pytest.fail("an orphan is never re-run"))
    assert proc.wait(timeout=10) == -signal.SIGTERM, "the retry pass did not kill the orphan"
    ad.recover_async_delegations(current_boot_id="boot-c:1.0", profile_home=tmp_path,
                                 runner_factory=lambda *a: pytest.fail("an orphan is never re-run"))
    assert not job_dir.exists()


# Same class: an adoption pass that cannot inspect processes must not call a live child dead
def test_a_detached_child_is_not_lost_when_process_inspection_fails(_isolated, tmp_path, monkeypatch):
    record = _record("deleg_insp", owner=DEAD_BOOT)
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 60)
    block = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid), "job_dir": str(job_dir),
             "attempt_id": record["attempt"]["attempt_id"], "spawned_at": time.time()}
    record["detached"] = block
    _write(record)
    kw = dict(profile_home=tmp_path, probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for)

    with pytest.MonkeyPatch.context() as mp:
        _psutil_unavailable(mp)
        adopted, kill = ad._store.claim_detached_adoptions(current_boot_id="boot-b:1.0", **kw)
        claimed, _ = ad._store.claim_recoveries(current_boot_id="boot-b:1.0", resume_enabled=True,
                                                profile_home=tmp_path, owner_alive=lambda b: False)
    assert (adopted, kill, claimed) == ([], [], []), "a second generation would run beside a live child"
    assert _load("deleg_insp")["detached"]["pid"] == proc.pid

    adopted, _ = ad._store.claim_detached_adoptions(current_boot_id="boot-c:1.0", **kw)
    assert [r["delegation_id"] for r in adopted] == ["deleg_insp"], "the healthy retry pass adopts it"


def test_an_exit_is_never_confirmed_from_a_failed_inspection(_isolated, monkeypatch):
    proc = _sleeper(_isolated, 60)
    ct = dd.process_create_time(proc.pid)
    _psutil_unavailable(monkeypatch)
    assert dd.wait_for_exit(proc.pid, ct, timeout=0.3) is False
    assert dd.wait_for_exit(proc.pid, None, timeout=0.3) is False


# ── #2170 Prism round at 9e05dacd (t_7ccdc21b): unknown is not dead at EVERY step ──
# 1ec6308a1929: a published result needs no process inspection
def test_a_published_result_is_adopted_when_identity_cannot_be_read(_isolated, tmp_path, monkeypatch):
    record = _record("deleg_res", owner=DEAD_BOOT)
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    (job_dir / "spawn.json").write_text("{}")
    (job_dir / "result.json").write_text(json.dumps({"schema_version": dd.SCHEMA_VERSION, "status": "completed",
                                                     "summary": "done", "results": []}))
    record["detached"] = {"pid": None, "create_time": None, "job_dir": str(job_dir),
                          "attempt_id": record["attempt"]["attempt_id"], "spawned_at": None}
    _write(record)
    kw = dict(profile_home=tmp_path, probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for)

    with pytest.MonkeyPatch.context() as mp:
        _psutil_unavailable(mp)
        adopted, kill = ad._store.claim_detached_adoptions(current_boot_id="boot-b:1.0", **kw)
        assert [r["delegation_id"] for r in adopted] == ["deleg_res"], "a finished result was withheld"
        assert kill == []
        assert dd.wait_for_result(job_dir, None, None, poll=0.01)["summary"] == "done"


# 0aedbcdd5178: a fenced child whose exit is not confirmed keeps its job dir (stand-down-unknown marker too)
def test_a_live_fenced_child_keeps_its_job_dir_when_its_exit_is_unconfirmed(_isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "_detached_enabled", lambda: False)
    record = _record("deleg_fd", owner="boot-a:1.0", state="recoverable")
    attempt_id = record["attempt"]["attempt_id"]
    job_dir = dd.job_dir_for(tmp_path, attempt_id)
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 60)
    record["detached"] = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid), "job_dir": str(job_dir),
                          "attempt_id": attempt_id, "spawned_at": time.time()}
    _write(record)
    assert ad._store.stand_down_detached("deleg_fd", attempt_id, "boot-a:1.0", profile_home=tmp_path) is True
    dd.mark_stand_down_unknown(job_dir)
    monkeypatch.setattr(dd, "wait_for_exit", lambda *a, **k: False)  # the child outlives the wait

    ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                 runner_factory=lambda *a: pytest.fail("no re-dispatch beside a live child"))

    assert job_dir.exists(), "the still-live fenced child's job dir and identity files were deleted"
    assert "detached_fenced" in _load("deleg_fd")


# an argv the scan could not read is UNKNOWN, never "not this job"
def test_an_unreadable_argv_makes_the_job_scan_unknown(monkeypatch, tmp_path):
    import psutil

    class _Proc:
        def __init__(self, info):
            self.info = info
            self.pid = info["pid"]

        def status(self):
            return self.info["status"]

        def cmdline(self):
            raise psutil.AccessDenied(self.pid)

    me = psutil.Process(os.getpid())
    unreadable = _Proc({"pid": 4242, "cmdline": None, "create_time": 1.0, "status": "sleeping", "uids": me.uids()})
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: iter([unreadable]))

    with pytest.raises(dd.IdentityUnavailable):
        dd.find_job_process(tmp_path / "job")
    zombie = _Proc({**unreadable.info, "status": psutil.STATUS_ZOMBIE})
    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: iter([zombie]))
    assert dd.find_job_process(tmp_path / "job") is None, "a zombie holds no argv and is no live child"


# a cancelled child found only by its argv keeps that identity on the record
def test_a_cancelled_unadvertised_childs_identity_is_persisted_until_dead(_isolated, tmp_path):
    record = _record("deleg_cx", owner=DEAD_BOOT, state="cancelled")
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    (job_dir / "spawn.json").write_text("{}")
    proc = _sleeper(_isolated, 60, extra_argv=("--job", str(job_dir)))
    ident = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid)}
    _write(record)  # cancelled before the detached block was advertised: no block on the record
    kw = dict(profile_home=tmp_path, probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for)

    _, b = ad._store.claim_detached_adoptions(current_boot_id="boot-b:1.0", **kw)  # dies before signalling
    assert _idents(b) == [ident]
    assert _load("deleg_cx")["detached"]["pid"] == proc.pid, "the discovered identity was not persisted"
    _, c = ad._store.claim_detached_adoptions(current_boot_id="boot-c:1.0", **kw)
    assert _idents(c) == [ident]


# an exit is confirmed only once every tool of the child's group is gone, not just the leader
@pytest.mark.platforms("posix")  # process groups
@pytest.mark.live_system_guard_bypass  # the surviving worker is reparented to init: real delivery is the point
def test_an_exit_is_not_confirmed_while_a_tool_outlives_its_leader(_isolated, tmp_path):
    marker = tmp_path / "worker.pid"
    leader_code = (
        "import signal,subprocess,sys,time,os\n"
        "w=subprocess.Popen([sys.executable,'-c',"
        "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(120)'])\n"
        f"open({str(marker)!r},'w').write(str(w.pid))\n"
        "signal.signal(signal.SIGTERM, lambda *a: os._exit(0))\n"
        "time.sleep(120)\n")
    leader = subprocess.Popen([sys.executable, "-c", leader_code], start_new_session=True)
    _isolated.append(leader)
    deadline = time.time() + 10
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    worker_pid = int(marker.read_text())
    worker_ct = dd.process_create_time(worker_pid)
    leader_ct = dd.process_create_time(leader.pid)
    _Timer.created = []
    try:
        assert dd.terminate_group(leader.pid, leader_ct, timer_factory=_Timer) is True
        assert leader.wait(timeout=10) == 0
        assert dd.pid_alive(worker_pid, dd.process_create_time(worker_pid)), "the tool ignores SIGTERM"

        assert dd.group_state(leader.pid, leader_ct) is True, "a running tool read as a dead child"
        # a2561fce2f02 / 90f22da2db3f: a group whose leader is gone is never signalled by its number
        assert dd.signal_group(leader.pid, leader_ct, 0) is False
        assert dd.wait_for_exit(leader.pid, leader_ct, timeout=1.0) is False, (
            "exit confirmed while a tool of the group still runs: the fence would release")
        assert dd.wait_for_exit(leader.pid, leader_ct, popen=leader, timeout=1.0) is False

        _Timer.created[0].fn(*_Timer.created[0].args)  # the SIGKILL escalation fires
        assert dd.wait_for_exit(leader.pid, leader_ct, timeout=10) is True
    finally:
        _kill_if_same(worker_pid, worker_ct)


# the stale sibling-edit refusal holds across detached worker processes
@pytest.mark.platforms("posix")  # detached workers are POSIX-only (Windows runs units in-process)
def test_a_sibling_write_in_another_live_process_refuses_a_stale_edit(_isolated, tmp_path):
    _detached_knob_on(tmp_path)
    from tools.builtin.files import state as file_state

    target = tmp_path / "shared.txt"
    target.write_text("v1")
    reg = file_state.FileStateRegistry()
    reg.record_read("me", str(target))
    time.sleep(0.05)
    done = tmp_path / "written"
    code = (
        "import sys,time,pathlib\n"
        "from tools.builtin.files import state as file_state\n"
        "p=sys.argv[1]; pathlib.Path(p).write_text('v2')\n"
        "file_state.note_write('sibling', p)\n"
        "pathlib.Path(sys.argv[2]).write_text('1')\n"
        "time.sleep(60)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(dd.__file__).resolve().parent.parent)}
    sibling = subprocess.Popen([sys.executable, "-c", code, str(target), str(done)], env=env)
    _isolated.append(sibling)
    deadline = time.time() + 20
    while not done.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert done.exists()

    conflict = reg.sibling_write_conflict("me", str(target))
    assert conflict and "sibling" in conflict, "a sibling's write in another process did not refuse the edit"
    sibling.kill()
    sibling.wait(timeout=5)
    assert reg.sibling_write_conflict("me", str(target)) is None, "a finished worker is not a concurrent sibling"


# a84f9eaf7ff8 (P2): a filesystem without flock keeps the thread-lock behaviour
@pytest.mark.platforms("posix")  # fcntl
def test_lock_path_survives_a_filesystem_that_rejects_flock(_isolated, tmp_path, monkeypatch):
    _detached_knob_on(tmp_path)
    import errno

    import fcntl

    from tools.builtin.files import state as file_state

    def _no_flock(*_a):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(fcntl, "flock", _no_flock)
    entered = []
    with file_state.lock_path(str(tmp_path / "x.txt")):
        entered.append(True)
    assert entered == [True]


# b1177741eb00: an unowned orphan whose kill could not be sent keeps its dir and marker
def test_an_unowned_orphan_keeps_its_identity_until_it_is_confirmed_gone(_isolated, tmp_path, monkeypatch):
    _write()
    job_dir = dd.job_dir_for(tmp_path, "deleg_lost:g0:a")
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 60)
    (job_dir / "child.json").write_text(json.dumps({"pid": proc.pid, "create_time": dd.process_create_time(proc.pid)}))
    dd.mark_stand_down_unknown(job_dir)
    monkeypatch.setattr(dd, "terminate_group", lambda *a, **k: False)  # signalling failed

    ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                 runner_factory=lambda *a: pytest.fail("an orphan is never re-run"))

    assert job_dir.exists() and dd.stand_down_unknown_dirs(tmp_path) == [job_dir], (
        "the only identity of a still-running orphan was deleted")


# 1ec6308a1929 (round 2): an undecided pass is retried within the same boot
def test_an_undecided_recovery_pass_is_retried_in_the_same_boot(_isolated, tmp_path, monkeypatch):
    record = _record("deleg_retry", owner=DEAD_BOOT)
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    proc = _sleeper(_isolated, 60)
    record["detached"] = {"pid": proc.pid, "create_time": dd.process_create_time(proc.pid), "job_dir": str(job_dir),
                          "attempt_id": record["attempt"]["attempt_id"], "spawned_at": time.time()}
    _write(record)
    monkeypatch.setattr(ad, "current_boot_id", lambda: "boot-b:1.0")
    monkeypatch.setattr(ad, "_RECOVERY_RETRY_DELAYS", (0.2,))
    adopted: list = []
    monkeypatch.setattr(ad, "_adopt_detached", lambda durable, *a: adopted.append(durable["delegation_id"]))

    with pytest.MonkeyPatch.context() as mp:
        _psutil_unavailable(mp)
        ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                     runner_factory=lambda *a: pytest.fail("no re-run beside a live child"))
        assert adopted == []
    deadline = time.time() + 10
    while not adopted and time.time() < deadline:
        time.sleep(0.05)
    assert adopted == ["deleg_retry"], "the child stayed unsupervised for the rest of the boot"


# 4cd9e879cf0e: a child's ordinary (non-inherited) prefill reaches the reconstructed worker
def test_a_plain_childs_prefill_is_persisted_into_the_detached_task(monkeypatch, tmp_path):
    prefill = [{"role": "user", "content": "Document: the approved budget is $7"}]

    spec = _background_spec_for(monkeypatch, tmp_path, _prefill=prefill,
                                tasks=[{"goal": "What is the approved budget?"}])

    assert spec["source"]["tasks"][0].get("materialized_prefill_messages") == prefill, (
        "the reconstructed parent has no prefill: the detached child would run without the document")


# 3cebba6972e4: a task's writer-record cleanup runs under the cross-process path lock writers publish under
@pytest.mark.platforms("posix")  # fcntl
def test_forget_task_removes_its_writer_record_only_under_the_path_lock(tmp_path, monkeypatch):
    _detached_knob_on(tmp_path)
    import fcntl

    from tools.builtin.files import state as file_state

    target = str(tmp_path / "f.txt")
    (tmp_path / "f.txt").write_text("x")
    reg = file_state.FileStateRegistry()
    reg.note_write("a", target)
    lock_file = file_state._lock_file_for(target)
    held: list = []
    real_forget = file_state._forget_published

    def probing_forget(path, task_id):
        fd = os.open(lock_file, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(False)  # nobody holds it: a sibling could publish between check and unlink
        except BlockingIOError:
            held.append(True)
        finally:
            os.close(fd)
        real_forget(path, task_id)

    monkeypatch.setattr(file_state, "_forget_published", probing_forget)
    reg.forget_task("a")

    assert held == [True], "the check-and-unlink races a sibling's publish"
    assert not lock_file.with_name(lock_file.name + ".writer").exists()


# 12d0c5da2421: an inherited route stays inherited on reconstruction (routing filters survive)
def test_an_inherited_route_is_not_turned_into_a_pin_on_reconstruction(monkeypatch, tmp_path):
    import types

    from agent.subagents import spawn as dt

    spec = _background_spec_for(monkeypatch, tmp_path, tasks=[{"goal": "summarize the doc"}])
    assert spec["execution"]["credential_ref"].get("inherited_route") is True
    record = {**_record("deleg_route", owner="boot-a:1.0"), **spec}

    seen: dict = {}

    def capture(**kw):
        seen.update(kw)
        raise RuntimeError("stop after the build")

    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools", capture)
    parent = types.SimpleNamespace(model="m", provider="openrouter", base_url=None, api_mode=None,
                                   session_id="parent-1", enabled_toolsets=["file"], _delegate_depth=0,
                                   terminal_cwd=str(tmp_path), providers_allowed=["Anthropic"],
                                   provider_data_collection="deny")
    try:
        dt.delegate_task(tasks=record["source"]["tasks"], background=False, parent_agent=parent,
                         _recovery_spec=record)
    except Exception:
        pass
    assert "override_provider" in seen, "the child build was never reached"
    assert not seen["override_provider"], (
        "reconstruction pinned the provider: the children reset the allowlist / no-training filters")


# 055a78a1ab97: an inherited-route unit recovered with the knob OFF keeps the provider+model pair it ran on
def test_an_inherited_route_recovery_does_not_re_resolve_the_model_alias(monkeypatch, tmp_path):
    import types

    from agent.subagents import spawn as dt
    from hermes_cli import model_switch

    spec = _background_spec_for(monkeypatch, tmp_path, tasks=[{"goal": "summarize the doc"}])
    spec["execution"].update(model="gpt-5.5", provider="openai")
    spec["execution"]["credential_ref"].update(provider="openai")
    record = {**_record("deleg_alias", owner="boot-a:1.0"), **spec}

    # An alias under which a bare gpt-5.5 with no provider resolves to Codex.
    monkeypatch.setattr(model_switch, "resolve_model_pair_for_storage",
                        lambda m, p=None: (m, p or ("openai-codex" if m == "gpt-5.5" else None)))
    seen: dict = {}

    def capture(**kw):
        seen.update(kw)
        raise RuntimeError("stop after the build")

    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools", capture)
    parent = types.SimpleNamespace(model="gpt-5.5", provider="openai", base_url=None, api_mode=None,
                                   session_id="parent-1", enabled_toolsets=["file"], _delegate_depth=0,
                                   terminal_cwd=str(tmp_path))
    try:
        dt.delegate_task(tasks=record["source"]["tasks"], background=False, parent_agent=parent,
                         _recovery_spec=record)
    except Exception:
        pass
    assert "override_provider" in seen, "the child build was never reached"
    assert seen["override_provider"] in (None, "", "openai"), (
        f"recovery re-resolved the alias onto {seen['override_provider']!r}, not the provider the unit ran on")
    assert seen.get("model") in (None, "", "gpt-5.5")


# 566a2590230e: a dead leader whose tools still run is not a dead attempt
@pytest.mark.platforms("posix")  # process groups
@pytest.mark.live_system_guard_bypass  # the surviving tool is reparented to init: real delivery is the point
def test_a_dead_leader_with_live_tools_is_neither_redispatched_nor_released(_isolated, tmp_path):
    record = _record("deleg_tools", owner=DEAD_BOOT)
    job_dir = dd.job_dir_for(tmp_path, record["attempt"]["attempt_id"])
    job_dir.mkdir(parents=True)
    marker = tmp_path / "tool.pid"
    leader_code = (
        "import subprocess,sys,time\n"
        "t=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'])\n"
        f"open({str(marker)!r},'w').write(str(t.pid))\n"
        "time.sleep(120)\n")
    leader = subprocess.Popen([sys.executable, "-c", leader_code], start_new_session=True)
    _isolated.append(leader)
    deadline = time.time() + 10
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    tool_pid = int(marker.read_text())
    tool_ct = dd.process_create_time(tool_pid)
    leader_ct = dd.process_create_time(leader.pid)
    record["detached"] = {"pid": leader.pid, "create_time": leader_ct, "job_dir": str(job_dir),
                          "attempt_id": record["attempt"]["attempt_id"], "spawned_at": time.time()}
    _write(record)
    leader.kill()  # the worker dies without a result; its tool keeps running
    leader.wait(timeout=5)
    try:
        kw = dict(profile_home=tmp_path, probe=dd.probe_job, identity=dd.job_identity, job_dir_for=dd.job_dir_for,
                  survivors=dd.group_survivors)
        adopted, kill = ad._store.claim_detached_adoptions(current_boot_id="boot-b:1.0", **kw)
        claimed, _ = ad._store.claim_recoveries(current_boot_id="boot-b:1.0", resume_enabled=True,
                                                profile_home=tmp_path, owner_alive=lambda b: False)
        assert claimed == [], "a second generation would run beside the first one's still-running tool"
        assert [k["pid"] for k in kill] == [tool_pid], "the surviving tool was not scheduled for termination"
        assert _load("deleg_tools").get("detached"), "the attempt's fence was released"
    finally:
        _kill_if_same(tool_pid, tool_ct)


# a1d5038f5040 (P0, Prism at 52dfa7fc): a fenced attempt whose leader died with no members.json is
# re-dispatched only after the tool it left running in its process group is killed and confirmed gone
@pytest.mark.platforms("posix")  # process groups
@pytest.mark.live_system_guard_bypass  # the surviving tool is reparented to init: real delivery is the point
def test_a_fenced_attempt_with_an_uncaptured_live_tool_keeps_its_fence(_isolated, tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "_detached_enabled", lambda: False)
    record = _record("deleg_fz", owner="boot-a:1.0", state="recoverable")
    attempt_id = record["attempt"]["attempt_id"]
    job_dir = dd.job_dir_for(tmp_path, attempt_id)
    job_dir.mkdir(parents=True)
    marker = tmp_path / "tool.pid"
    leader_code = (
        "import subprocess,sys,time\n"
        "t=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'])\n"
        f"open({str(marker)!r},'w').write(str(t.pid))\n"
        "time.sleep(120)\n")
    leader = subprocess.Popen([sys.executable, "-c", leader_code], start_new_session=True)
    _isolated.append(leader)
    deadline = time.time() + 10
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    tool_pid = int(marker.read_text())
    record["detached"] = {"pid": leader.pid, "create_time": dd.process_create_time(leader.pid),
                          "job_dir": str(job_dir), "attempt_id": attempt_id, "spawned_at": time.time()}
    _write(record)
    (job_dir / "heartbeat.json").write_text(json.dumps({"schema_version": dd.SCHEMA_VERSION, "token": None,
                                                        "in_tool": True, "ts": time.time()}))
    # Boot A fences its child and dies before the kill (no members.json); the leader then dies, the tool runs on.
    assert ad._store.stand_down_detached("deleg_fz", attempt_id, "boot-a:1.0", profile_home=tmp_path) is True
    leader.kill()
    leader.wait(timeout=5)
    tool_ct = dd.process_create_time(tool_pid)
    at_redispatch: list = []

    def factory(rec, cont):
        at_redispatch.append(dd.pid_state(tool_pid, tool_ct))
        return lambda: {}

    try:
        ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path, runner_factory=factory)
        assert at_redispatch == [False], (
            "generation 1 was dispatched while generation 0's tool was still running")
        _wait_for_event("deleg_fz")
    finally:
        _kill_if_same(tool_pid, tool_ct)


# a1d5038f5040 (P0, Prism at 5fd0ac40): a cancelled attempt's dead leader left a tool in its group; a fresh
# boot (no in-memory members, no members.json) must still reach and kill that tool
@pytest.mark.platforms("posix")  # process groups
@pytest.mark.live_system_guard_bypass  # the surviving tool is reparented to init: real delivery is the point
def test_a_cancelled_attempts_surviving_tool_is_killed_by_a_fresh_boot(_isolated, tmp_path):
    record = _record("deleg_cq", owner=DEAD_BOOT, state="cancelled")
    attempt_id = record["attempt"]["attempt_id"]
    job_dir = dd.job_dir_for(tmp_path, attempt_id)
    job_dir.mkdir(parents=True)
    marker = tmp_path / "tool.pid"
    leader_code = (
        "import subprocess,sys,time\n"
        "t=subprocess.Popen([sys.executable,'-c','import time; time.sleep(120)'])\n"
        f"open({str(marker)!r},'w').write(str(t.pid))\n"
        "time.sleep(120)\n")
    leader = subprocess.Popen([sys.executable, "-c", leader_code], start_new_session=True)
    _isolated.append(leader)
    deadline = time.time() + 10
    while not marker.exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)
    tool_pid = int(marker.read_text())
    tool_ct = dd.process_create_time(tool_pid)
    record["detached"] = {"pid": leader.pid, "create_time": dd.process_create_time(leader.pid),
                          "job_dir": str(job_dir), "attempt_id": attempt_id, "spawned_at": time.time()}
    _write(record)
    (job_dir / "heartbeat.json").write_text(json.dumps({"schema_version": dd.SCHEMA_VERSION, "token": None,
                                                        "in_tool": True, "ts": time.time()}))
    leader.kill()
    leader.wait(timeout=5)
    with dd._terminated_members_lock:
        dd._terminated_members.clear()  # a fresh gateway process: nothing captured in memory
    try:
        ad.recover_async_delegations(current_boot_id="boot-b:1.0", profile_home=tmp_path,
                                     runner_factory=lambda *a: pytest.fail("a cancelled unit is never re-run"))
        deadline = time.time() + 10
        while dd.pid_state(tool_pid, tool_ct) is not False and time.time() < deadline:
            time.sleep(0.05)
        assert dd.pid_state(tool_pid, tool_ct) is False, "the cancelled delegation's tool keeps running"
    finally:
        _kill_if_same(tool_pid, tool_ct)


# ── t_7ccdc21b option B: the P1s reachable with delegation.detached_background OFF ──
# 3a5ef8faf345 / 3cebba6972e4 / 444d95518090: with the knob off, file edits are process-local exactly as
# before the detached work: no install-wide lock file, no published writer, no foreign-writer refusal.
@pytest.mark.platforms("posix")  # a sibling process
def test_with_detached_background_off_file_state_stays_process_local(_isolated, tmp_path):
    from tools.builtin.files import state as file_state

    # Both knobs that enable the cross-process layer are pinned off: background_runtime defaults to
    # "kanban" since option C P3 (#2470), so an absent config.yaml no longer means "off".
    (tmp_path / "config.yaml").write_text(
        "delegation:\n  detached_background: false\n  background_runtime: in_process\n", encoding="utf-8")
    assert not file_state._cross_process_enabled(), "both knobs off must disable the cross-process layer"
    target = tmp_path / "shared.txt"
    target.write_text("v1")
    reg = file_state.FileStateRegistry()
    reg.record_read("me", str(target))
    time.sleep(0.05)
    done = tmp_path / "written"
    code = (
        "import sys,time,pathlib\n"
        "from tools.builtin.files import state as file_state\n"
        "p=sys.argv[1]; pathlib.Path(p).write_text('v2')\n"
        "with file_state.lock_path(p):\n"
        "    file_state.note_write('sibling', p)\n"
        "    pathlib.Path(sys.argv[2]).write_text('1')\n"
        "    time.sleep(60)\n")
    env = {**os.environ, "PYTHONPATH": str(Path(dd.__file__).resolve().parent.parent)}
    sibling = subprocess.Popen([sys.executable, "-c", code, str(target), str(done)], env=env)
    _isolated.append(sibling)
    deadline = time.time() + 20
    while not done.exists() and time.time() < deadline:
        time.sleep(0.05)
    assert done.exists()

    assert reg.sibling_write_conflict("me", str(target)) is None, (
        "another process's write refused this one with detached_background off")
    started = time.monotonic()
    with reg.lock_path(str(target)):
        assert time.monotonic() - started < 2.0, "lock_path took a cross-process lock with the knob off"
    assert not (tmp_path / "state" / "file-locks").exists(), "an install-wide lock dir was created"


# e6da1be9848f: a recovery factory retained for a retry keeps ITS profile's delegation config
def test_a_retained_recovery_factory_keeps_its_own_profiles_delegation_config(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from gateway.run import GatewayRunner

    runner = object.__new__(GatewayRunner)
    runner.__dict__["config"] = SimpleNamespace(multiplex_profiles=True)
    runner._current_boot_id = MagicMock(return_value="200:2.0")
    homes = {"a": tmp_path / "a", "b": tmp_path / "b"}
    cfgs = iter([{"delegation": {"api_key": "KEY-A"}}, {"delegation": {"api_key": "KEY-B"}}])
    factories: dict = {}

    def recover(**kw):
        factories[str(kw["profile_home"])] = kw["runner_factory"]
        return {"claimed": 0}

    seen: list = []

    def build(record, continuation, delegation_cfg, **_kw):
        seen.append(delegation_cfg.get("api_key"))
        return (lambda: {}), (lambda: None), None

    with patch("hermes_cli.profiles.profiles_to_serve", return_value=list(homes.items())), \
         patch("hermes_cli.config.load_config", side_effect=lambda: next(cfgs)), \
         patch("agent.subagents.background.recover_async_delegations", side_effect=recover), \
         patch("agent.subagents.background.enqueue_pending_outbox", return_value=0), \
         patch("tools.delegate_detached.build_parent_and_runner", side_effect=build):
        runner._recover_async_delegations_once()
        factories[str(homes["a"])]({}, "continue")  # a retry timer for profile A, after the loop moved to B

    assert seen == ["KEY-A"], "profile A's retained factory reconstructed with profile B's delegation config"


# ef968436cb9d: reconstruction resolves the provider for the PERSISTED model, not the profile default
def test_reconstruction_resolves_the_provider_for_the_persisted_model(monkeypatch):
    import run_agent

    seen: dict = {}

    def resolve_for_provider(provider, target_model=None):
        seen.update(provider=provider, target_model=target_model)
        return {"provider": provider}

    monkeypatch.setattr(run_agent, "AIAgent", lambda **kw: type("P", (), {"interrupt": lambda *a: None})())
    monkeypatch.setattr("agent.subagents.spawn.build_recovered_delegation_runner", lambda *a, **k: (lambda: {}))
    record = {"execution": {"model": "claude-sonnet-4-6",
                            "credential_ref": {"source": "provider", "provider": "opencode-zen"}}, "route": {}}
    dd.build_parent_and_runner(record, None, {}, resolve_default=lambda: {},
                               resolve_for_provider=resolve_for_provider)
    assert seen == {"provider": "opencode-zen", "target_model": "claude-sonnet-4-6"}


# 3e4a53f5c897: a named custom endpoint persists its endpoint-scoped identity, not the generic "custom"
def test_a_named_custom_endpoint_persists_its_named_identity(monkeypatch, tmp_path):
    spec = _background_spec_for(monkeypatch, tmp_path, tasks=[{"goal": "read the private doc"}],
                                _child_attrs={"provider": "custom", "requested_provider": "custom:private-lab"})
    assert spec["execution"]["credential_ref"]["provider"] == "custom:private-lab", (
        "recovery would re-resolve the generic 'custom' (the profile default endpoint)")
