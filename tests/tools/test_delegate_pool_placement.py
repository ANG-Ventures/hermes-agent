"""delegate_task placement="pool" (t_30537365, plans/2026-11-13_delegate-children-on-pool-hosts-ASSESSMENT.md §7).

Real ``_run_single_child`` and terminal resolution; only the allocator, the pool file read and the ssh probe are
stubbed (the live proof runs after a gateway restart).
"""
from __future__ import annotations

import contextvars
import json
import threading
import time
import types

import pytest

from tests.tools.test_delegate_late_completion import (  # noqa: F401
    _Agent,
    _clean_registry,
    fleet_home,
)
from tools import delegate_pool_placement as dpp

_REAL_LEASE_SLUG = dpp._lease_slug

_HOST = types.SimpleNamespace(name="ace-ai", ssh_host="192.0.2.16", ssh_user="kanbanw", ssh_port=22,
                              enabled=True, state="active", target="kanbanw@192.0.2.16")


@pytest.fixture
def pool(monkeypatch):
    """Knob on, one pool host, a granting allocator and a passing probe; records lease traffic."""
    rec = {"admit": [], "release": [], "probe": [], "cleanup": [], "mark": []}
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OPT_IN)
    monkeypatch.setattr(dpp, "_pool_hosts", lambda: [_HOST])

    rec["real_admit"] = dpp._admit

    def _admit(child_task_id, hosts, cancelled=None, skip=()):
        rec["admit"].append(child_task_id)
        return _HOST, f"rid-{child_task_id}"

    monkeypatch.setattr(dpp, "_admit", _admit)
    monkeypatch.setattr(dpp, "_workspace_for", lambda cid: f"/srv/ws/delegate-{cid}")
    monkeypatch.setattr(dpp, "_lease_slug", lambda cid: cid)  # deterministic keys; the real one is tested below
    import hermes_cli.kanban_worker_hosts as kwh
    monkeypatch.setattr(kwh, "prepare_remote_workspace", lambda host, ws: rec["probe"].append((host.name, ws)))
    import hermes_cli.kanban_headroom as kh
    monkeypatch.setattr(kh, "release_alloc", lambda rid: rec["release"].append(rid) or True)
    import terminal_backends.lifecycle as ttl
    monkeypatch.setattr(ttl, "cleanup_vm", lambda key, **_kw: rec["cleanup"].append(key))

    def _mark(lease, until):
        rec["mark"].append((lease.workspace, until))
        return {"files": 0, "bytes": 0, "whole": True}

    monkeypatch.setattr(dpp, "_mark_workspace", _mark)
    monkeypatch.setattr(dpp, "_renew_loop", lambda lease: None)
    monkeypatch.setattr(dpp, "_start_marking", dpp._mark_then_release)  # inline: assertions see mark + release
    dpp.COUNTERS.clear()
    return rec


def test_not_requested_is_a_no_op(pool):
    assert dpp.acquire("sa-1", None)[:2] == (None, None)
    assert dpp.acquire("sa-1", object())[:2] == (None, None)  # a MagicMock attribute on a test double
    assert pool["admit"] == [] and dpp.counters() == {}


def test_knob_off_fails_open_loudly(pool, monkeypatch):
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    lease, note, _out = dpp.acquire("sa-1", "pool")
    assert lease is None and "LOCALLY" in note and "pool_placement is off" in note
    assert dpp.counters() == {"fallback:knob_off": 1}
    assert pool["admit"] == []


def test_mode_reads_the_delegation_knob(monkeypatch):
    import agent.subagents.config as dt
    monkeypatch.setattr(dt, "_load_config", lambda: {"pool_placement": "opt_in"})
    assert dpp.mode() == dpp.MODE_OPT_IN
    monkeypatch.setattr(dt, "_load_config", lambda: {"pool_placement": " Default "})
    assert dpp.mode() == dpp.MODE_DEFAULT
    monkeypatch.setattr(dt, "_load_config", lambda: {})
    assert dpp.mode() == dpp.MODE_OFF
    monkeypatch.setattr(dt, "_load_config", lambda: {"pool_placement": "yes"})
    assert dpp.mode() == dpp.MODE_OFF


def test_no_lease_fails_open(pool, monkeypatch):
    monkeypatch.setattr(dpp, "_admit", lambda cid, hosts, cancelled, skip=(): (None, dpp.Refusal("no_capacity", "no lease (no_headroom)")))
    lease, note, _out = dpp.acquire("sa-1", "pool")
    assert lease is None and "no_headroom" in note
    assert dpp.counters() == {"fallback:no_capacity": 1}


def test_probe_failure_releases_the_lease_and_fails_open(pool, monkeypatch):
    import hermes_cli.kanban_worker_hosts as kwh

    def _boom(host, ws):
        raise RuntimeError("ssh: connect timed out")

    monkeypatch.setattr(kwh, "prepare_remote_workspace", _boom)
    lease, note, _out = dpp.acquire("sa-1", "pool")
    assert lease is None and "probe of ace-ai failed" in note
    assert pool["release"] == ["rid-sa-1"]
    assert dpp.counters() == {"fallback:probe_failed": 1}


def test_placed_lease_carries_the_kwlb_ssh_values(pool):
    lease, note, _out = dpp.acquire("sa-1", "pool")
    assert lease is not None and "ace-ai" in note and "kanbanw@192.0.2.16" in note
    assert lease.env_key == "delegate-pool:sa-1"
    v = lease.values
    assert v["TERMINAL_ENV"] == "ssh" and v["TERMINAL_SSH_HOST"] == "192.0.2.16"
    assert v["TERMINAL_SSH_USER"] == "kanbanw" and v["TERMINAL_CWD"] == "/srv/ws/delegate-sa-1"
    assert v["TERMINAL_SSH_SYNC_FILES"] == "false"  # nothing from the operator's home goes there
    assert v["TERMINAL_SSH_CONTROL_SCOPE"] == "dlg-sa-1"
    assert pool["probe"] == [("ace-ai", "/srv/ws/delegate-sa-1")]
    assert dpp.counters() == {"placed": 1}


def test_two_leases_for_one_child_id_share_no_key(pool, monkeypatch):
    # Prism 5a85f4228eb5: the child id is lossy (_safe_id) and short, and release() deletes the workspace on a
    # scratch root other gateways share, so every lease gets its own slug.
    monkeypatch.setattr(dpp, "_lease_slug", _REAL_LEASE_SLUG)
    a, _, _out = dpp.acquire("sa/1", "pool")
    b, _, _out = dpp.acquire("sa_1", "pool")  # same _safe_id
    c, _, _out = dpp.acquire("", "pool")
    leases = [a, b, c]
    for attr in ("env_key", "workspace"):
        assert len({getattr(x, attr) for x in leases}) == 3, attr
    assert len({x.values["TERMINAL_SSH_CONTROL_SCOPE"] for x in leases}) == 3
    for x in leases:  # one slug per lease: env key, workspace and control scope agree
        slug = x.env_key[len(dpp.ENV_KEY_PREFIX):]
        assert x.workspace.endswith(f"delegate-{slug}") and x.values["TERMINAL_SSH_CONTROL_SCOPE"] == f"dlg-{slug}"
    assert a.env_key.startswith("delegate-pool:sa_1-")


def test_bound_scope_and_env_key_are_the_childs_only(pool, monkeypatch):
    from terminal_backends.terminal_scope import terminal_env
    from tools.terminal_tool import _resolve_container_task_id

    monkeypatch.setenv("TERMINAL_ENV", "local")
    lease, _, _out = dpp.acquire("sa-1", "pool")
    outside = _resolve_container_task_id("sa-1")
    seen = {}

    def _child():
        with dpp.bound(lease):
            seen["key"] = _resolve_container_task_id("sa-1")
            seen["env"] = terminal_env("TERMINAL_ENV")
            seen["host"] = terminal_env("TERMINAL_SSH_HOST")
            # a parallel tool worker the child starts copies its context
            box = {}
            t = threading.Thread(target=contextvars.copy_context().run,
                                 args=(lambda: box.update(k=_resolve_container_task_id("x")),))
            t.start()
            t.join()
            seen["worker_key"] = box["k"]

    contextvars.copy_context().run(_child)
    assert seen == {"key": "delegate-pool:sa-1", "env": "ssh", "host": "192.0.2.16",
                    "worker_key": "delegate-pool:sa-1"}
    # the parent's context never saw any of it
    assert dpp.bound_env_key() is None
    assert _resolve_container_task_id("sa-1") == outside != "delegate-pool:sa-1"
    assert terminal_env("TERMINAL_ENV") == "local"


def test_concurrent_children_each_run_in_their_own_workspace(pool, monkeypatch, tmp_path):
    # Live proof deleg_d964266b: three pool children of one gateway session all recorded and read their cwd
    # under the parent's approval session key, so child 0 cd'ed into child 1's workspace. Real terminal_tool
    # on the local backend; each lease points TERMINAL_CWD at its own directory.
    import json

    from approval.context import set_current_session_key
    from tools.terminal_tool import get_session_cwd, record_session_cwd, terminal_tool

    monkeypatch.setattr(dpp, "_workspace_for", lambda cid: str(tmp_path / f"delegate-{cid}"))
    ids = ["sa-0-aaaa", "sa-1-bbbb", "sa-2-cccc"]
    leases = {}
    for cid in ids:
        lease, _, _out = dpp.acquire(cid, "pool")
        (tmp_path / f"delegate-{cid}").mkdir()
        lease.values.update(TERMINAL_ENV="local")  # same scope shape, no ssh
        record_session_cwd(lease.env_key, lease.workspace)  # what _run_single_child seeds
        leases[cid] = lease
    pwds = {cid: [] for cid in ids}
    barrier = threading.Barrier(len(ids))

    def _child(cid):
        set_current_session_key("agent:main:discord:parent-session")  # children inherit the parent's key
        with dpp.bound(leases[cid]):
            for _ in range(2):
                barrier.wait()
                out = json.loads(terminal_tool("pwd", task_id=cid))
                pwds[cid].append(out["output"].strip())

    threads = [threading.Thread(target=contextvars.copy_context().run, args=(_child, cid)) for cid in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    try:
        for cid in ids:
            assert pwds[cid] == [leases[cid].workspace] * 2, (cid, pwds)
        assert len({p[-1] for p in pwds.values()}) == 3
        assert get_session_cwd("agent:main:discord:parent-session") is None  # the parent's record is untouched
    finally:
        import tools.terminal_tool as tt
        for lease in leases.values():
            dpp.release(lease)
            env = tt._active_environments.pop(lease.env_key, None)  # the fixture stubs cleanup_vm
            if env is not None:
                env.cleanup()


def test_refusal_scope_stays_refused(pool):
    from terminal_backends.terminal_scope import (TerminalPolicyRefusal, TerminalPolicyUnavailable, reset_terminal_scope,
                                      set_terminal_scope, terminal_env)
    lease, _, _out = dpp.acquire("sa-1", "pool")
    tok = set_terminal_scope(TerminalPolicyRefusal("profile config unreadable"))
    try:
        with dpp.bound(lease):
            with pytest.raises(TerminalPolicyUnavailable):
                terminal_env("TERMINAL_ENV")
    finally:
        reset_terminal_scope(tok)


def test_release_is_idempotent(pool):
    lease, _, _out = dpp.acquire("sa-1", "pool")
    dpp.release(lease)
    dpp.release(lease)
    dpp.release(None)
    assert pool["cleanup"] == ["delegate-pool:sa-1"]
    assert pool["release"] == ["rid-sa-1"]
    assert [ws for ws, _until in pool["mark"]] == ["/srv/ws/delegate-sa-1"]


def _child_that_reports(seen):
    from terminal_backends.terminal_scope import terminal_env
    from tools.terminal_tool import _resolve_container_task_id, get_session_cwd

    def _answers(self):
        seen["key"] = _resolve_container_task_id(self._subagent_id)
        seen["cwd"] = get_session_cwd("agent:main:discord:parent-session")  # any key: the bound lease's record
        seen["host"] = terminal_env("TERMINAL_SSH_HOST")
        seen["goal"] = self.calls[-1]
        return {"final_response": "done", "completed": True, "api_calls": 1}
    return _answers


def test_run_single_child_places_and_releases_on_success(fleet_home, pool):
    import agent.subagents.spawn as dt

    seen = {}
    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-pool", parent=parent, behavior=_child_that_reports(seen))
    dt._attach_placement(child, {"goal": "g", "placement": "pool"})
    entry = dt._run_single_child(0, "pool goal", child, parent)
    assert entry["status"] == "completed", entry
    assert seen["key"] == "delegate-pool:sa-0-pool" and seen["host"] == "192.0.2.16"
    assert seen["cwd"] == "/srv/ws/delegate-sa-0-pool"  # the spawn seeds the record the child's turn reads
    assert "[pool placement]" in seen["goal"] and "ace-ai" in seen["goal"]
    assert pool["release"] == ["rid-sa-0-pool"]  # released on the normal exit path
    assert dpp.bound_env_key() is None


@pytest.mark.parametrize("fork", [True, False], ids=["fork", "fresh"])
@pytest.mark.parametrize("routed", [False, True], ids=["parent-profile", "profile-route"])
def test_placed_child_runs_inside_a_bound_profile_scope(fleet_home, pool, tmp_path, fork, routed):
    # deleg_36823663 (t_22a981d1): a gateway turn binds its profile's scope, and all 8 placed children died in
    # ScopeSwitchRefused because the pool policy named no owner.
    import agent.subagents.spawn as dt
    from agent.runtime_scope import bind_profile_scope
    from terminal_backends.terminal_scope import terminal_env
    from hermes_scope import current_scope

    seen = {}
    answers = _child_that_reports(seen)

    def _behavior(self):
        seen["agent"] = current_scope().agent
        return answers(self)

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-pool", parent=parent, behavior=_behavior)
    if fork:
        child._fork_history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]
    owner = fleet_home
    if routed:
        owner = tmp_path / "other-profile"
        owner.mkdir()
        child._delegate_profile_home = str(owner)
    dt._attach_placement(child, {"goal": "g", "placement": "pool"})
    with bind_profile_scope(fleet_home, hydrate_secrets=False):
        before = terminal_env("TERMINAL_ENV")
        entry = dt._run_single_child(0, "pool goal", child, parent)
        assert terminal_env("TERMINAL_ENV") == before != "ssh"  # the parent's policy is untouched
    assert entry["status"] == "completed", entry
    assert seen["host"] == "192.0.2.16" and seen["key"] == "delegate-pool:sa-0-pool"
    assert seen["agent"] == str(owner)
    assert pool["release"] == ["rid-sa-0-pool"]


@pytest.mark.parametrize("mode", [dpp.MODE_OPT_IN, dpp.MODE_DEFAULT])
def test_a_managed_backend_pin_refuses_the_placement(fleet_home, pool, tmp_path, monkeypatch, mode):  # health: allow F811 -- pytest injects the imported fleet_home fixture by parameter name
    """Prism 48b8246210a7: the lease's ssh overlay replaced the administrator's terminal.backend."""
    import agent.subagents.spawn as dt
    from agent.runtime_scope import bind_profile_scope
    from terminal_backends.terminal_scope import terminal_env

    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "config.yaml").write_text("terminal:\n  backend: docker\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    monkeypatch.setattr(dpp, "mode", lambda: mode)
    monkeypatch.setattr(dpp, "_pager", lambda *_a: None)
    monkeypatch.setattr(dpp.time, "sleep", lambda _s: pytest.fail("waited for a host"))
    seen = []

    def _behavior(self):
        seen.append((terminal_env("TERMINAL_ENV"), dpp.bound_env_key(), self.calls[-1]))
        return {"final_response": "done", "completed": True, "api_calls": 1}

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-pin", parent=parent, behavior=_behavior)
    dt._attach_placement(child, {"goal": "g", "placement": "pool"})
    with bind_profile_scope(fleet_home, hydrate_secrets=False):
        entry = dt._run_single_child(0, "pool goal", child, parent)
    said = "placement refused, the managed config pins terminal.backend to docker"
    assert pool["admit"] == [] and "managed_backend" in child._placement_label
    if mode == dpp.MODE_DEFAULT:  # this mode never runs a pool child here
        assert seen == [] and entry["status"] == "error" and entry["error"].startswith(f"Not started: {said}.")
    else:
        (env, key, goal), = seen
        assert entry["status"] == "completed" and (env, key) == ("docker", None) and said in goal


def test_run_single_child_releases_when_the_child_raises(fleet_home, pool):
    import agent.subagents.spawn as dt

    def _raise(self):
        raise RuntimeError("model exploded")

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-boom", parent=parent, behavior=_raise)
    dt._attach_placement(child, {"goal": "g", "placement": "pool"})
    entry = dt._run_single_child(0, "pool goal", child, parent)
    assert entry["status"] != "completed"
    assert pool["release"] == ["rid-sa-0-boom"]


def test_run_single_child_without_placement_is_unchanged(fleet_home, pool):
    import agent.subagents.spawn as dt

    seen = {}
    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-local", parent=parent, behavior=_child_that_reports(seen))
    entry = dt._run_single_child(0, "plain goal", child, parent)
    assert entry["status"] == "completed"
    assert seen["key"] != "delegate-pool:sa-0-local" and seen["goal"] == "plain goal"
    assert pool["admit"] == [] and pool["release"] == []


def test_schema_advertises_the_field():
    import tools.delegate_task_tool as dt
    prop = dt.DELEGATE_TASK_SCHEMA["parameters"]["properties"]["tasks"]["items"]["properties"]["placement"]
    assert prop["enum"] == ["pool", "studio"] and "pool_placement" in prop["description"]


def test_config_default_is_off():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["delegation"]["pool_placement"] == "off"


# ── admission under a burst, the fall-back episode and the receipts (t_8c9f70c0) ──────────────────────────


@pytest.fixture
def burst(pool, monkeypatch):
    """The real admission lane at 1/20 of its clock; ``run(n)`` starts n children at once."""
    from hermes_cli.fleet_placement import alloc_client

    scale = 20.0
    monkeypatch.setattr(dpp, "_admit", pool["real_admit"])
    for name in ("ASK_BUDGET_S", "ASK_TIMEOUT_S", "ASK_SPACING_S", "_BACKOFF_FIRST_S", "_BACKOFF_MAX_S"):
        monkeypatch.setattr(dpp, name, getattr(dpp, name) / scale)
    pages, asks = [], []
    monkeypatch.setattr(dpp, "_pager", lambda verb, *args: pages.append((verb, args)))

    def run(n, answer):
        def _admit(consumer, *, job_id, ttl_s, candidates, timeout):
            asks.append(job_id)
            host, reason = answer(len(asks), timeout * scale, lambda s: time.sleep(s / scale))
            return types.SimpleNamespace(host=host, reservation_id=host and f"rid-{job_id}", reason=reason)

        monkeypatch.setattr(alloc_client, "admit", _admit)
        out, gate = {}, threading.Barrier(n)

        def _child(i):
            gate.wait()
            out[i] = dpp.acquire(f"sa-{i}", "pool")

        threads = [threading.Thread(target=_child, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        return [out[i] for i in range(n)]

    return types.SimpleNamespace(run=run, pages=pages, asks=asks)


def test_burst_of_12_is_placed_by_an_allocator_that_answers_in_3_to_8_s(burst):
    def answer(n, timeout, sleep):
        need = 3 + (n * 7) % 6  # 3..8 s
        sleep(min(need, timeout))
        return ("ace-ai", "") if need <= timeout else (None, "allocd_slow")

    out = burst.run(12, answer)
    assert [o.label for _l, _n, o in out] == ["ace-ai (pool)"] * 12
    assert [verb for verb, _ in burst.pages] == ["clear"]


def test_dead_allocator_falls_back_after_the_budget_with_one_episode_line(burst):
    def answer(_n, timeout, sleep):
        sleep(timeout)
        return None, "allocd_slow"

    began = time.monotonic()
    out = burst.run(12, answer)
    assert time.monotonic() - began >= dpp.ASK_BUDGET_S * 0.7
    assert all(lease is None and o.reason in ("allocd_slow", "lane_busy") for lease, _n, o in out)
    (verb, args), = burst.pages
    assert verb == "page" and args[1].startswith("12 delegated children fell back to ")
    assert "allocd_slow" in args[1]


def test_a_refused_lease_is_asked_again_under_the_same_job_id(burst):
    out = burst.run(1, lambda n, _t, _s: ("ace-ai", "") if n == 3 else (None, "no host with headroom"))
    assert out[0][0] is not None and len(burst.asks) == 3 and len(set(burst.asks)) == 1


def test_an_interrupted_child_stops_waiting_and_pages_nobody(burst):
    lease, _note, outcome = dpp.acquire("sa-1", "pool", cancelled=lambda: True)
    assert lease is None and outcome.reason == "cancelled" and burst.asks == [] and burst.pages == []


def test_a_fall_back_onto_the_parents_own_pool_host_is_not_a_studio_page(burst, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_SSH_HOST", "192.0.2.7")
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    _lease, note, outcome = dpp.acquire("sa-1", "pool")
    assert outcome.host == "192.0.2.7" and "192.0.2.7" in note and burst.pages == []


def test_pager_command_carries_one_key_and_no_exception_text(pool, monkeypatch, tmp_path):
    import hermes_constants

    script = tmp_path / "scripts" / "lib" / "episode_pager.py"
    script.parent.mkdir(parents=True)
    script.write_text("import json, pathlib, sys\n"
                      "pathlib.Path(__file__).with_name('argv').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n",
                      encoding="utf-8")
    monkeypatch.setattr(hermes_constants, "get_default_hermes_root", lambda: tmp_path)
    monkeypatch.setattr(dpp, "_pool_hosts", lambda: (_ for _ in ()).throw(RuntimeError("secret-looking text")))
    done = threading.Event()
    real = dpp._run_pager
    monkeypatch.setattr(dpp, "_run_pager", lambda argv: (real(argv), done.set()))
    dpp.acquire("sa-1", "pool")
    assert done.wait(30)
    argv = json.loads(script.with_name("argv").read_text(encoding="utf-8-sig"))
    assert argv[:6] == ["page", "--producer", "delegate-pool-placement", "--key", "studio-fallback", "--text"]
    assert "1 delegated child fell back" in argv[6] and "no_pool" in argv[6] and "secret-looking" not in argv[6]


def test_dispatch_labels(pool, monkeypatch):
    monkeypatch.setattr(dpp, "_unplaced_host", lambda: "mac-studio-m3u")
    assert dpp.dispatch_label(None) == "studio (not requested)"
    assert dpp.dispatch_label("pool").startswith("pool (requested")
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    assert dpp.dispatch_label("pool") == "studio (pool requested, fell back: knob_off)"


# ── delegation.pool_placement: default (t_4b6e6c7a) ───────────────────────────────────────────────────────


@pytest.fixture
def by_default(pool, monkeypatch):
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_DEFAULT)
    return pool


@pytest.mark.parametrize("placement", [None, "", "pool", "typo"])
def test_default_mode_leases_for_every_child_that_does_not_say_studio(by_default, placement):
    lease, note, outcome = dpp.acquire("sa-1", placement)
    assert lease is not None and by_default["admit"] == ["sa-1"]
    assert outcome.label == "ace-ai (pool)" and "ace-ai" in note
    assert dpp.dispatch_label(placement).startswith("pool (")


@pytest.mark.parametrize("fork", [False, True])
def test_default_mode_runs_an_unmarked_child_on_the_pool(fleet_home, by_default, fork):
    import agent.subagents.spawn as dt

    seen = {}
    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-def", parent=parent, behavior=_child_that_reports(seen))
    if fork:
        child._inherit_mode = "fork"
    dt._attach_placement(child, {"goal": "g"})
    entry = dt._run_single_child(0, "goal", child, parent)
    assert entry["status"] == "completed", entry
    assert seen["key"] == "delegate-pool:sa-0-def" and seen["host"] == "192.0.2.16"


def test_studio_with_a_reason_runs_here_and_says_why(fleet_home, by_default):
    import agent.subagents.spawn as dt

    seen = {}
    task = {"goal": "g", "placement": "studio", "studio_reason": "reads\n state.db"}
    assert dpp.settle_tasks([task]) == ([task], None)
    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-st", parent=parent, behavior=_child_that_reports(seen))
    dt._attach_placement(child, task)
    entry = dt._run_single_child(0, "goal", child, parent)
    assert entry["status"] == "completed", entry
    assert by_default["admit"] == [] and seen["key"] != "delegate-pool:sa-0-st"
    assert "studio_reason: reads state.db" in seen["goal"]
    assert child._placement_label.endswith("(studio_reason: reads state.db)")
    assert dpp.dispatch_label("studio", task["studio_reason"]) == child._placement_label


@pytest.mark.parametrize("reason", [None, "", " \n", 7])
def test_studio_without_a_reason_is_refused_before_any_child_is_built(by_default, monkeypatch, reason):
    import agent.subagents.spawn as dt

    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools", lambda **_kw: pytest.fail("a child was built"))
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *_a: {})
    out = json.loads(dt.delegate_task(parent_agent=_Agent(None, depth=0), tasks=[
        {"goal": "read the vendor changelog"},
        {"goal": "read the gateway log", "placement": "studio", "studio_reason": reason}]))
    assert out["error"].startswith("No child started: task 1 has placement \"studio\"")
    assert "add studio_reason" in out["error"] and "\n" not in out["error"]


def test_opt_in_and_off_do_not_ask_for_a_reason(pool, monkeypatch):
    tasks = [{"goal": "g", "placement": "studio"}, {"goal": "h"}]
    for value in (dpp.MODE_OPT_IN, dpp.MODE_OFF):
        monkeypatch.setattr(dpp, "mode", lambda value=value: value)
        assert dpp.settle_tasks(tasks, "wake") == (tasks, None)


def test_a_caller_inside_hermes_names_its_reason_for_tasks_without_a_placement(by_default):
    tasks, err = dpp.settle_tasks([{"goal": "g"}, {"goal": "h", "placement": "pool"}], "live board")
    assert err is None and tasks == [{"goal": "g", "placement": "studio", "studio_reason": "live board"},
                                     {"goal": "h", "placement": "pool"}]


_MISPLACED = {"goal": "Build three packages. Card t_1.",
              "context": "You run on the Mac Studio.\nCopy the form of '/Users/op/Research Files/First send/' exactly."}


@pytest.fixture
def studio(by_default, monkeypatch):
    """``default`` mode on the Studio, whose user's home is /Users/op; no child may be built past the refusal."""
    import agent.subagents.spawn as dt
    monkeypatch.setattr(dpp.socket, "gethostname", lambda: "mac-studio-m3u")
    monkeypatch.setattr(dpp, "get_real_home", lambda: "/Users/op")
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *_a: {})

    class Built(Exception):
        pass

    def _build(**_kw):
        raise Built

    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools", _build)

    def dispatch(*tasks, **kw):
        """The refusal line, or None when the call got as far as building a child."""
        try:
            return json.loads(dt.delegate_task(parent_agent=_Agent(None, depth=0), tasks=list(tasks), **kw))["error"]
        except Built:
            return None

    return dispatch


def test_a_brief_that_names_this_hosts_home_is_refused_without_a_placement(studio):
    """t_b6b1d3c8: three such briefs in one morning ran on a pool host; the reply only said "pool (default)"."""
    said = studio({"goal": "read the vendor changelog"}, _MISPLACED)
    assert said.startswith("No child started: task 1 names /Users/op/Research.") and "\n" not in said
    assert 'placement "studio" and a studio_reason' in said and 'placement "pool"' in said
    assert "task 0" not in said
    assert studio({**_MISPLACED, "placement": ""}) and studio({**_MISPLACED, "placement": "typo"})
    assert studio(_MISPLACED, inherit_context=True)  # a fork's goal is this call's text too


@pytest.mark.parametrize("task", [
    {**_MISPLACED, "placement": "studio", "studio_reason": "the packages are here"},
    {**_MISPLACED, "placement": "pool"},
    {"goal": "Review PR 7 of o/r", "context": "Read https://example.com/Users/op2 and /home/ace/x; save nothing."},
])
def test_a_placed_brief_and_one_without_a_host_path_dispatch(studio, task):
    assert studio(task) is None


def test_the_home_path_check_is_for_default_mode_and_unplaced_callers_only(studio, monkeypatch):
    assert dpp.settle_tasks([_MISPLACED], "reads the live board")[1] is None
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OPT_IN)  # an unmarked child runs here
    assert dpp.settle_tasks([_MISPLACED])[1] is None


@pytest.mark.parametrize("text, found", [
    ("Read /Users/op/.hermes/plans/a.md.", "names /Users/op/.hermes/plans/a.md"),
    ("The home is /Users/op.", "names /Users/op"),
    ("rsync -a /Users/op/a/ nas:/mnt/tank/a/", "names /Users/op/a/"),
    ("cp /Users/op/a /mnt/nas/a", "names /Users/op/a"),
    ("Data: `/Users/op/Files/` ; pool host: `/mnt/files/`\nWrite /Users/op/out.md", "names /Users/op/out.md"),
    ("Must run on the Mac Studio (files are local)", 'says "run on the Mac Studio"'),
    ("You are on the **Mac Studio**.", 'says "are on the **Mac Studio"'),
    ("Copy /Users/op/input.txt to the pool mount /mnt/out/", "names /Users/op/input.txt"),
    ("Copy /Users/op/a to the share mounted at /mnt/out/", "names /Users/op/a"),
    ("/mnt/out/ is the pool mount; put /Users/op/a there", "names /Users/op/a"),
    ("Use /mnt/data (Studio: /Users/op/data), then inspect /Users/op/private/s.ini.", "names /Users/op/private/s.ini"),
    ("Copy /Users/op/a, the share is mounted at /mnt/out/", "names /Users/op/a"),
    ("Read /Users/op/a and write the result to /mnt/b -> /mnt/c", "names /Users/op/a"),
    ("Your terminal commands must run on the Mac Studio.", 'says "run on the Mac Studio"'),
    ("Please run on the Mac Studio.", 'says "run on the Mac Studio"'),
    ("Fix it, and please run on the Studio", 'says "run on the Studio"'),
    ("This must run on the Studio", 'says "run on the Studio"'),
    ("Data: `/Users/op/Files/` ; pool host: `/mnt/files/`", None),
    ("/Users/op/nas-video->/mnt/nas-video", None),
    ("/Users/op/v is mounted at /mnt/v on every pool host", None),
    ("/mnt/v (Studio: /Users/op/v)", None),
    ("The gateway will run on the Mac Studio. Its config must run on the Studio.", None),
    ("/Users/op/nas-video -> /mnt/nas-video", None),
    ("Read /mnt/files/b.md (if that mount is missing: ssh studio 'cat \"/Users/op/My Files/b.md\"')", None),
    ("Work in /Users/opal/x and ~/job/ and /Volumes/fleet-scratch/x", None),
    ("Do not run pytest on the Studio. The gateway process runs on the Studio.", None),
    ("do the heavy work on ci-box over ssh, not on the Studio", None),
])
def test_what_counts_as_needing_this_host(text, found):
    from tools.delegation_host_check import needs_this_host

    assert needs_this_host(text, None, "/Users/op", True) == found
    assert needs_this_host("g", text, "/Users/op", True) == found


def test_on_another_host_the_word_studio_is_not_this_host():
    from tools.delegation_host_check import needs_this_host

    assert needs_this_host("You run on the Mac Studio.", None, "/home/w", False) is None
    assert needs_this_host("Read /home/w/a.md", None, "/home/w", False) == "names /home/w/a.md"


def test_a_child_of_a_parent_on_a_pool_host_stays_with_it(by_default, monkeypatch):
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_SSH_HOST", "192.0.2.7")
    lease, note, outcome = dpp.acquire("sa-1", None)
    assert (lease, note) == (None, None) and outcome.host == "192.0.2.7" and by_default["admit"] == []


def test_a_child_that_says_pool_also_stays_with_its_parent_on_a_pool_host(by_default, monkeypatch):
    """Prism b4b8a86314c8: "pool" is what an omitted placement means, so it must not cost the child its checkout."""
    monkeypatch.setenv("TERMINAL_ENV", "ssh")
    monkeypatch.setenv("TERMINAL_SSH_HOST", _HOST.ssh_host)
    lease, note, outcome = dpp.acquire("sa-1", "pool")
    assert (lease, note) == (None, None) and by_default["admit"] == []
    assert outcome.label == dpp.dispatch_label("pool") == "192.0.2.16 (pool)"
    monkeypatch.setenv("TERMINAL_SSH_HOST", "192.0.2.7")  # an ssh target that is no pool host: the task asked, so lease
    assert dpp.acquire("sa-2", "pool")[2].label == "ace-ai (pool)" and by_default["admit"] == ["sa-2"]


def test_the_schema_correction_turn_runs_on_the_childs_pool_host(fleet_home, by_default):
    """Prism fd7e79f9a66c: the correction turn ran outside the lease's scope, so its commands ran here.
    Prism 417a7145d704: it also ran without the child's identity, so execute_code opened a second, empty kernel."""
    import agent.subagents.spawn as dt
    from agent.delegation_context import is_delegated_child_context
    from tools.code_kernel import _resolve_owner

    seen, hosts, turns = {}, [], []
    report = _child_that_reports(seen)

    def behavior(self):
        report(self)
        hosts.append((seen["key"], seen["host"]))
        turns.append((is_delegated_child_context(), _resolve_owner("sa-0-sch")))
        return {"final_response": "no json" if len(hosts) == 1 else '{"ok": true}', "completed": True, "api_calls": 1}

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-sch", parent=parent, behavior=behavior)
    child._delegate_output_schema = {"type": "object", "required": ["ok"]}
    dt._attach_placement(child, {"goal": "g"})
    entry = dt._run_single_child(0, "goal", child, parent)
    assert entry["schema_valid"] is True and hosts == [("delegate-pool:sa-0-sch", "192.0.2.16")] * 2
    assert turns[0][0] is True and turns[1] == turns[0]


@pytest.fixture
def quick_wait(by_default, monkeypatch):
    """1/100 of the wait's clock; records what the pager is told."""
    monkeypatch.setattr(dpp, "_pool_wait_s", lambda: 0.3)
    monkeypatch.setattr(dpp, "PAUSE_POLL_S", 0.01)
    pages = []
    monkeypatch.setattr(dpp, "_pager", lambda verb, *args: pages.append((verb, args)))
    by_default["pages"] = pages
    return by_default


def _refuse(monkeypatch, until=None):
    asks = []

    def admit(cid, hosts, cancelled=None, skip=()):
        asks.append(cid)
        if until is not None and len(asks) > until:
            return _HOST, f"rid-{cid}"
        return None, dpp.Refusal("no_capacity", "no lease\n(no_headroom)", "ace-ai closed:cpu_hot; nas-fleet stale")

    monkeypatch.setattr(dpp, "_admit", admit)
    return asks


def test_default_mode_waits_for_a_host_and_takes_it(quick_wait, monkeypatch):
    asks, said = _refuse(monkeypatch, until=3), []
    lease, _note, outcome = dpp.acquire("sa-1", None, on_wait=lambda text, report: said.append((text, report)))
    assert lease is not None and outcome.label == "ace-ai (pool)" and len(asks) == 4
    assert said == [("waiting: no pool host yet (no_capacity)", r) for r in (True, False, False)]


def test_default_mode_never_runs_a_child_here_when_the_pool_is_out(fleet_home, quick_wait, monkeypatch):
    """Owner ruling, Discord 1585232323077607447: no fail-open to the Studio. The child fails with the host states."""
    import agent.subagents.spawn as dt

    asks = _refuse(monkeypatch)
    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-out", parent=parent, behavior=lambda self: pytest.fail("the child ran"))
    dt._attach_placement(child, {"goal": "g"})
    entry = dt._run_single_child(0, "goal", child, parent)
    assert entry["status"] == "error" and child.calls == [] and len(asks) > 1
    assert "ace-ai closed:cpu_hot; nas-fleet stale" in entry["error"] and "\n" not in entry["error"]
    assert child._placement_label == "none (not started, no pool host: no_capacity)"
    assert dpp.counters() == {"not_started:no_capacity": 1}
    (verb, args), = quick_wait["pages"]
    assert verb == "page" and args[1].startswith("1 delegated child failed: no pool host within")
    n, line = dpp.batch_summary([child._placement_outcome, dpp.Outcome("ace-ai", True)])
    assert n == 0 and line == "NO POOL HOST: 1 of 2 children did not start: no_capacity 1."


def test_a_host_that_fails_its_probe_is_left_out_of_the_next_ask(quick_wait, monkeypatch):
    """Prism ba6c77c92e1b: the allocator ranks the broken host first every time."""
    import hermes_cli.kanban_worker_hosts as kwh

    broken = types.SimpleNamespace(**{**vars(_HOST), "name": "nas-fleet"})
    monkeypatch.setattr(dpp, "_pool_hosts", lambda: [broken, _HOST])
    asked, down = [], {"nas-fleet"}

    def admit(cid, hosts, cancelled=None, skip=()):
        hosts = [h for h in hosts if h.name not in skip] or hosts
        asked.append([h.name for h in hosts])
        return hosts[0], f"rid-{len(asked)}"

    def probe(host, _ws):
        if host.name in down:
            raise RuntimeError("read-only file system")

    monkeypatch.setattr(dpp, "_admit", admit)
    monkeypatch.setattr(kwh, "prepare_remote_workspace", probe)
    lease, _note, outcome = dpp.acquire("sa-1", None)
    assert lease is not None and outcome.host == "ace-ai" and quick_wait["release"] == ["rid-1"]
    assert asked == [["nas-fleet", "ace-ai"], ["ace-ai"]]
    asked.clear()
    down.add("ace-ai")
    assert dpp.acquire("sa-2", None)[2].host == dpp.NOT_STARTED
    assert asked[:3] == [["nas-fleet", "ace-ai"], ["ace-ai"], ["nas-fleet", "ace-ai"]]  # all bad: ask for all again


def test_a_host_that_recovers_is_asked_again_while_the_others_are_full(quick_wait, monkeypatch):
    """Prism ba6c77c92e1b, a14504dbe429: the real admission loop outlasts the wait here, so a failed host must be back
    in its second ask, not only in the next loop."""
    import hermes_cli.kanban_worker_hosts as kwh
    from hermes_cli.fleet_placement import alloc_client

    full = types.SimpleNamespace(**{**vars(_HOST), "name": "nas-fleet"})
    monkeypatch.setattr(dpp, "_pool_hosts", lambda: [_HOST, full])
    monkeypatch.setattr(dpp, "_candidates", lambda hosts: (None, [h.name for h in hosts]))
    monkeypatch.setattr(dpp, "_admit", quick_wait["real_admit"])
    for name in ("ASK_SPACING_S", "_BACKOFF_FIRST_S", "_BACKOFF_MAX_S"):
        monkeypatch.setattr(dpp, name, getattr(dpp, name) / 100)
    monkeypatch.setattr(dpp, "_pool_wait_s", lambda: 2.0)
    assert dpp.ASK_BUDGET_S > 2.0
    asked, probes = [], []

    def admit(_consumer, *, job_id, candidates, **_kw):
        asked.append(candidates)
        host = "ace-ai" if "ace-ai" in candidates else None
        return types.SimpleNamespace(host=host, reservation_id=host and job_id, reason="no_headroom")

    def probe(host, _ws):
        probes.append(host.name)
        if len(probes) == 1:
            raise RuntimeError("ssh: connect timed out")

    monkeypatch.setattr(alloc_client, "admit", admit)
    monkeypatch.setattr(kwh, "prepare_remote_workspace", probe)
    assert dpp.acquire("sa-1", None)[2].host == "ace-ai"
    assert asked == [["ace-ai", "nas-fleet"], ["nas-fleet"], ["ace-ai", "nas-fleet"]]


def test_a_cancelled_waiter_stops_and_pages_nobody(quick_wait, monkeypatch):
    asks = _refuse(monkeypatch)
    lease, _note, outcome = dpp.acquire("sa-1", None, cancelled=lambda: bool(asks))
    assert lease is None and outcome.reason == "cancelled" and len(asks) == 1 and quick_wait["pages"] == []


def test_the_wait_is_ten_minutes_unless_configured(monkeypatch):
    import agent.subagents.config as dt

    from hermes_cli.config_defaults import DEFAULT_CONFIG
    monkeypatch.setattr(dt, "_load_config", lambda: {})
    assert dpp._pool_wait_s() == 600 == DEFAULT_CONFIG["delegation"]["pool_wait_seconds"]
    monkeypatch.setattr(dt, "_load_config", lambda: {"pool_wait_seconds": 30})
    assert dpp._pool_wait_s() == 30


def test_the_refusal_carries_each_hosts_state(burst, monkeypatch):
    from hermes_cli.fleet_placement import alloc_client

    for detail in ({"reasons": ["ace-ai closed: cpu", "nas-fleet stale"]},
                   {"hosts": {"ace-ai": {"reason": "closed: cpu"}, "nas-fleet": {"reason": "stale"}}}):
        monkeypatch.setattr(alloc_client, "admit", lambda *_a, detail=detail, **_kw: types.SimpleNamespace(
            host=None, reservation_id=None, reason="no headroom", detail=detail))
        host, refusal = dpp._admit("sa-1", [_HOST])
        assert host is None and refusal.hosts == "ace-ai closed: cpu; nas-fleet stale"


def test_opt_in_fallback_is_counted_and_labelled(pool, monkeypatch):
    monkeypatch.setattr(dpp, "_admit", lambda *_a, **_kw: (None, dpp.Refusal("no_capacity", "no lease")))
    monkeypatch.setattr(dpp, "_pager", lambda *_a: None)
    lease, note, fell = dpp.acquire("sa-1", "pool")
    assert lease is None and "LOCALLY" in note and fell.local_fallback
    placed = dpp.Outcome("ace-ai", True)
    n, line = dpp.batch_summary([fell, placed, fell])
    assert n == 2 and line.startswith("POOL FALLBACK: 2 of 3 children ran on ") and "no_capacity 2" in line
    assert dpp.batch_summary([placed]) == (0, None)
    assert dpp.batch_summary([dpp.Outcome("h", False), object()]) == (None, None)


def _shadow(monkeypatch, answer):
    from hermes_cli.fleet_placement import alloc_client
    asked = []

    def ask(consumer, *, candidates, timeout):
        asked.append(candidates)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(alloc_client, "shadow_admit", ask)
    return asked


def test_dispatch_warning_names_the_fault_and_is_silent_when_the_pool_can_take_the_child(by_default, monkeypatch):
    monkeypatch.setattr(dpp, "_shown", lambda _h: "studio")
    asked = _shadow(monkeypatch, {"host": "ace-ai", "reason": ""})
    assert dpp.dispatch_warning([None, "studio"]) is None and asked == [["ace-ai"]]
    assert dpp.dispatch_warning(["studio"]) is None and len(asked) == 1  # nothing bound for the pool: no ask
    _shadow(monkeypatch, {"host": None, "reason": "no_headroom"})
    line = dpp.dispatch_warning([None, "studio"])
    assert line.startswith("NO POOL HOST NOW: 1 of 2 children wait for one for up to 600 s") and "no_headroom" in line
    _shadow(monkeypatch, ConnectionRefusedError("refused"))
    assert "the allocator did not answer" in dpp.dispatch_warning([None])
    monkeypatch.setattr(dpp, "_pool_hosts", lambda: [])
    assert "no active pool host" in dpp.dispatch_warning([None])
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OPT_IN)
    assert dpp.dispatch_warning(["pool", None]).startswith("POOL FALLBACK: 1 of 2 children will run on studio unless")
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OFF)
    assert "pool_placement is off" in dpp.dispatch_warning(["pool"]) and dpp.dispatch_warning([None]) is None


def test_schema_says_the_pool_is_the_default_only_in_default_mode(monkeypatch):
    import tools.delegate_task_tool as dt

    def texts():
        out = dt._build_dynamic_schema_overrides()
        props = out["parameters"]["properties"]["tasks"]["items"]["properties"]
        return out["description"], props["placement"]["description"], props["studio_reason"]["description"]

    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_OPT_IN)
    top, placement, _ = texts()
    assert "by default" not in top and "the default" not in placement
    monkeypatch.setattr(dpp, "mode", lambda: dpp.MODE_DEFAULT)
    top, placement, reason = texts()
    assert "fleet pool host by default" in top and "studio_reason" in top
    assert "Omitted = 'pool', the default" in placement and "refused without" in placement and "never runs here" in placement and "Required" in reason


def test_a_shell_hook_learns_the_childs_pool_host(pool, monkeypatch, tmp_path):
    """t_a69dbad4: the push guard is a shell hook on this host. It finds the repository's host in TERMINAL_*; the
    child's were only in a context scope, so the guard read this host and refused the child's `git push`."""
    from agent.delegation_context import delegated_child_context
    from agent.shell_hooks.spawn import spawn_hook
    from agent.shell_hooks.spec import ShellHookSpec
    for name in dpp._HOOK_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    script = tmp_path / "hook.sh"
    script.write_text('#!/bin/sh\necho "$TERMINAL_ENV|$TERMINAL_SSH_USER@$TERMINAL_SSH_HOST:$TERMINAL_SSH_PORT|'
                      '${HERMES_DELEGATED_CHILD_CONTEXT:+child}"\n')
    script.chmod(0o755)
    spec = ShellHookSpec(event="pre_tool_call", command=str(script), timeout=10)

    def run():
        return spawn_hook(spec, "{}")["stdout"].strip()

    lease = dpp.acquire("sa-1", "pool")[0]
    with delegated_child_context(), dpp.bound(lease):
        assert run() == "ssh|kanbanw@192.0.2.16:22|child"
    assert run() == "|@:|"


# ── what the brief needs, and a child that says its host lacks it (t_c524f8b0) ────────────────────────────


@pytest.fixture
def mounts(by_default, monkeypatch, tmp_path):
    """Two active hosts, ace-ai first; only ci-box has the mount. ``asked`` holds the hosts each ask was given."""
    import hermes_cli.kanban_db as kb
    import hermes_cli.kanban_db_dispatch as kbd
    import hermes_cli.kanban_host_capabilities as khc

    hosts = [_HOST, types.SimpleNamespace(**{**vars(_HOST), "name": "ci-box", "ssh_host": "192.0.2.17"})]
    asked = []

    def _admit(cid, offered, cancelled=None, skip=()):
        asked.append([h.name for h in offered])
        return offered[0], f"rid-{cid}"

    (tmp_path / "fleet").mkdir()
    (tmp_path / "fleet" / "host-capabilities.json").write_text(json.dumps({
        "schema": 1,
        "capabilities": {"files": {"what": "a mount", "sniff": [r"(?<![\w:/.-])/mnt/files(?![\w-])"], "soft": False},
                         "docker": {"what": "docker", "sniff": [r"\bdocker run\b"], "soft": False}},
        "hosts": {"ace-ai": {"capabilities": []}, "ci-box": {"capabilities": ["files", "docker"]}}}))
    # Without a verified skill index the layer only warns, for cards too: stand in for the generator's output.
    monkeypatch.setattr(khc, "effective_mode", lambda mode, cmap: mode)
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    monkeypatch.setattr(kbd, "_root_kanban_cfg", lambda: {"placement": {"capabilities": "enforce"}})
    monkeypatch.setattr(dpp, "_pool_hosts", lambda: hosts)
    monkeypatch.setattr(dpp, "_admit", _admit)
    return types.SimpleNamespace(hosts=hosts, asked=asked)


@pytest.mark.parametrize("task, offered", [
    ({"goal": "read /mnt/files/a.md"}, ["ci-box"]),
    ({"goal": "g", "context": "Shared files: /mnt/files/"}, ["ci-box"]),
    ({"goal": "g\nrequires: docker"}, ["ci-box"]),
    ({"goal": "why does docker run fail?"}, ["ace-ai", "ci-box"]),  # prose does not narrow
    ({"goal": "explain /mnt/files\nrequires: none"}, ["ace-ai", "ci-box"]),
    ({"goal": "g"}, ["ace-ai", "ci-box"]),
])
@pytest.mark.usefixtures("fleet_home")
def test_a_child_is_offered_only_hosts_that_have_what_its_brief_needs(mounts, task, offered):
    import agent.subagents.spawn as dt

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-cap", parent=parent, behavior=_child_that_reports({}))
    dt._attach_placement(child, task)
    assert dt._run_single_child(0, task["goal"], child, parent)["status"] == "completed"
    assert mounts.asked == [offered]


def test_a_brief_no_host_can_serve_fails_at_once_and_names_what_is_missing(mounts):
    mounts.hosts.pop()
    began = time.monotonic()
    lease, note, outcome = dpp.acquire("sa-1", None, brief="read /mnt/files/a.md")
    assert lease is None and outcome.host == dpp.NOT_STARTED and time.monotonic() - began < 5
    assert "no active pool host has files" in note and mounts.asked == []


@pytest.mark.parametrize("answer, status", [
    ("Blocked on **ace-ai**: `/mnt` does not exist, so the brief is not readable.", "failed"),
    ("**BLOCKED on ace-ai:** no docker", "failed"),
    ("BLOCKED on tests only. The text is pushed.", "completed"),
    ("Blocked on ace-ai-2, which is not this host.", "completed"),
    ("Done. Earlier I was blocked on ace-ai.", "completed"),
])
@pytest.mark.usefixtures("fleet_home", "by_default")
def test_an_answer_that_the_host_blocked_the_task_is_a_failure(answer, status):
    import agent.subagents.spawn as dt

    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-blk", parent=parent, behavior=lambda *_a, **_k: {
        "final_response": answer, "completed": True, "api_calls": 1, "messages": []})
    dt._attach_placement(child, {"goal": "g"})
    entry = dt._run_single_child(0, "g", child, parent)
    assert entry["status"] == status and entry["summary"] == answer
    assert ("error" in entry) == (status == "failed")


@pytest.mark.parametrize("answer, failed", [
    ("Blocked on ci-box: no mount", True),  # the fleet name
    ("Blocked on ci: test", True),  # the OS hostname (deleg_a8a8905b task 2)
    ("**Blocked on `ci.ace`:** no mount", True),
    ("Blocked on ci-ssh: no mount", True),
    ("Blocked on gpu: no mount", False),  # another host's name
    ("Blocked on gpu-box: no mount", False),
    ("Done. Earlier it was Blocked on ci: no mount", False),
    ("Blocked on CI: the run is red", False),  # the CI system, not the host
    ("Blocked on ci runs that are still queued", False),
])
def test_a_host_block_under_any_of_the_hosts_names_is_a_failure(monkeypatch, tmp_path, answer, failed):
    from hermes_cli import kanban_db as kb

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "fleet-hosts.json").write_text(json.dumps({"hosts": {
        "ci-box": {"aliases": ["ci", "ci.ace"], "net": {"ssh_alias": "ci-ssh"}},
        "gpu-box": {"aliases": ["gpu"], "net": {"ssh_alias": "gpu-box"}}}}), encoding="utf-8")
    monkeypatch.setattr(kb, "kanban_home", lambda: tmp_path)
    lease = dpp.PoolLease(host="ci-box", reservation_id="r", env_key="k", workspace="/w", values={})
    result = {"final_response": answer}
    got = dpp.mark_blocked(lease, result)
    assert got.get("failure_reason") == "host_blocked" if failed else got is result


@pytest.mark.usefixtures("fleet_home", "by_default")
def test_a_host_block_is_not_sent_back_for_schema_correction():
    """The correction's JSON would replace the words that say the host blocked the task (Prism 98351dc35972)."""
    import agent.subagents.spawn as dt

    answers = iter(["Blocked on ace-ai: no mount", '{"blocked": true}'])
    parent = _Agent(None, depth=0)
    child = _Agent("sa-0-sch", parent=parent, behavior=lambda *_a, **_k: {
        "final_response": next(answers), "completed": True, "api_calls": 1, "messages": []})
    child._delegate_output_schema = {"type": "object"}
    dt._attach_placement(child, {"goal": "g"})
    entry = dt._run_single_child(0, "g", child, parent)
    assert entry["status"] == "failed" and entry["failure_reason"] == "host_blocked"
    assert "no mount" in entry["error"] and next(answers) == '{"blocked": true}'
