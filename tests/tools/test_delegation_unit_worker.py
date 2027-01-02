"""The kanban-runtime unit runner (``hermes -p <profile> delegation-unit``), option C P2 §5.3.

Spec: docs/dev/delegate-background-on-kanban-runtime.md §5.3 and §9 P2 (card t_da065db9). The
runner runs in-process here with its card on a real sandboxed ``delegations`` board; the model is
replaced by ``runner_factory`` so a test can count model calls.
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.subagents import background as ad
from agent.subagents import live_log
from agent.subagents.live_log import create_live_transcripts, live_transcript_root, update_manifest_statuses
from tools import async_delegation_kanban as akb
from tools import async_delegation_store as store
from tools import delegation_unit_worker as duw

BOOT = "100:1.0"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    root = tmp_path / ".hermes"
    root.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(root))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_KANBAN_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "delegations")
    from hermes_cli import kanban_db as kb

    kb._INITIALIZED_PATHS.clear()
    kb.create_board("delegations")
    ad._reset_for_tests()
    monkeypatch.setattr(duw, "_isolate_process_checkpoint", lambda task_id: None)
    yield root
    ad._reset_for_tests()


def _spec(cwd):
    return {
        "profile": "default",
        "source": {"kind": "single", "tasks": [{"goal": "g", "role": "leaf"}], "shared_context": None},
        "execution": {"model": "m", "provider": "p", "toolsets": ["file"], "max_iterations": 5,
                      "workspace_hint": str(cwd), "runtime": "kanban",
                      "route": {"requested_provider": None, "model": "m", "explicit_base_url": None}},
        "route": {"session_key": "k", "parent_session_id": "parent-1", "platform": "telegram",
                  "profile": "default"},
    }


@pytest.fixture
def unit(home, tmp_path, monkeypatch):
    """A dispatched unit: durable record + its claimed running card; the env a spawned runner has."""
    from hermes_cli import kanban_db as kb

    rec, _ = store.persist_dispatch(delegation_id="deleg_u1", durable_spec=_spec(tmp_path), boot_id=BOOT,
                                    dispatched_at=time.time())
    attempt = rec["attempt"]["attempt_id"]
    with kb.connect_closing(board="delegations") as conn:
        tid = kb.create_task(conn, title="deleg deleg_u1: g", assignee="default", workspace_kind="dir",
                             workspace_path=str(tmp_path), board="delegations",
                             body=akb.card_body("deleg_u1", attempt, home))
        claimed = kb.claim_task(conn, tid)
    store.set_kanban_block("deleg_u1", attempt, {"board": "delegations", "task_id": tid})
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock or "")
    return SimpleNamespace(did="deleg_u1", attempt=attempt, task_id=tid)


class Model:
    """Counts model calls; ``block`` holds the call until released (to cancel mid-run)."""

    def __init__(self, result=None, block=None, raises=None):
        self.calls, self.result, self.block, self.raises = 0, result, block, raises
        self.started = threading.Event()

    def factory(self, record, parent):
        def runner():
            self.calls += 1
            self.started.set()
            if self.block is not None:
                self.block.wait(30)
            if self.raises:
                raise self.raises
            return self.result or {"status": "completed", "summary": "unit answer", "api_calls": 1}
        return runner


def _parent(record):
    return SimpleNamespace(interrupt=lambda msg: None)


def _record(did):
    with store.locked_registry(write=False) as reg:
        return json.loads(json.dumps(reg["records"][did]))


def _card(task_id):
    from hermes_cli import kanban_db as kb

    with kb.connect_closing(board="delegations") as conn:
        return kb.get_task(conn, task_id)


def test_each_start_step_is_logged_with_its_seconds(unit, monkeypatch, capsys):
    """A unit slow before its first child names the step: process start and code load are steps too."""
    from tools import delegate_pool_placement, delegation_code_pin

    def factory(record, parent):
        def runner():
            for _ in range(2):  # two children: the first one ends the start
                delegate_pool_placement.child_host_recorder(delegate_pool_placement.Outcome("h", False, None))
            return {"status": "completed", "summary": "ok", "api_calls": 1}
        return runner

    class Clock:
        ahead = 0.0
        __getattr__ = staticmethod(lambda name: getattr(time, name))

        def time(self):
            return time.time() + self.ahead

    run, clock = duw.run, Clock()
    monkeypatch.setattr(duw, "time", clock)
    monkeypatch.setattr(delegation_code_pin, "pin_code", lambda **_kw: setattr(clock, "ahead", 754.0))
    monkeypatch.setattr(duw, "run", lambda **kw: run(runner_factory=factory, parent_factory=_parent, **kw))
    assert duw.cmd_delegation_unit(None) == 0
    lines = [dict(field.split("=") for field in line.split()[2:])
             for line in capsys.readouterr().out.splitlines() if "start step=" in line]
    assert [x["step"] for x in lines] == ["cli", "load_code", "read_card", "hooks", "parent", "first_child"]
    assert float(lines[0]["seconds"]) > 0 and float(lines[1]["seconds"]) >= 754
    assert float(lines[-1]["total"]) >= float(lines[0]["total"]) + 754


def test_runner_writes_the_terminal_unqueued_and_completes_the_card(unit):
    model = Model()
    assert duw.run(runner_factory=model.factory, parent_factory=_parent) == 0
    assert model.calls == 1
    rec = _record(unit.did)
    assert rec["state"] == "done"
    terminal = [e for e in rec["outbox"] if e["type"] == "async_delegation"]
    assert len(terminal) == 1 and terminal[0]["queued_boot_id"] is None
    assert terminal[0]["payload"]["summary"] == "unit answer"
    assert _card(unit.task_id).status == "done"


def test_superseded_card_runner_exits_at_step_2_with_zero_model_calls(unit):
    assert store.supersede_attempt(unit.did, unit.attempt) is not None
    model = Model()
    assert duw.run(runner_factory=model.factory, parent_factory=_parent) == 0
    assert model.calls == 0
    assert _card(unit.task_id).status == "done"
    assert _record(unit.did)["state"] == "running", "the in-process attempt still owns the record"


def test_unit_cancelled_before_the_runner_reads_it_makes_zero_model_calls(unit):
    assert store.cancel_matching(parent_session_id="parent-1", reason="/stop") == 1
    model = Model()
    built = []
    assert duw.run(runner_factory=model.factory, parent_factory=lambda r: built.append(r)) == 0
    assert model.calls == 0 and built == [], "no parent, no model call"
    assert _record(unit.did)["state"] == "cancelled"
    assert not [e for e in _record(unit.did)["outbox"] if e["type"] == "async_delegation"]


def test_card_archived_mid_run_interrupts_and_writes_nothing(unit, monkeypatch):
    monkeypatch.setattr(duw, "CARD_POLL_SECONDS", 0.1)
    gate = threading.Event()
    interrupted = []
    model = Model(block=gate)

    def parent(record):
        return SimpleNamespace(interrupt=lambda msg: (interrupted.append(msg), gate.set()))

    beat_cls = duw._Beat
    monkeypatch.setattr(duw, "_Beat", lambda tid, cb: beat_cls(tid, cb, poll=0.1))
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("rc", duw.run(runner_factory=model.factory,
                                                                     parent_factory=parent)))
    t.start()
    assert model.started.wait(10)
    from hermes_cli import kanban_db as kb

    with kb.connect_closing(board="delegations") as conn:
        conn.execute("UPDATE tasks SET status='archived' WHERE id=?", (unit.task_id,))
        conn.commit()
    t.join(30)
    assert out.get("rc") == 0 and interrupted
    rec = _record(unit.did)
    assert rec["state"] == "running" and rec["outbox"] == [], "a cancelled unit writes nothing"


def test_exception_fails_the_attempt_with_the_traceback_and_completes_the_card(unit):
    model = Model(raises=RuntimeError("provider exploded"))
    assert duw.run(runner_factory=model.factory, parent_factory=_parent) == 0
    rec = _record(unit.did)
    assert rec["state"] == "failed"
    err = [e for e in rec["outbox"] if e["type"] == "async_delegation"][0]["payload"]["error"]
    assert "provider exploded" in err and "Traceback" in err
    assert _card(unit.task_id).status == "done"


def test_parent_build_failure_is_delivered_as_an_error(unit):
    def broken(record):
        raise ValueError("no credentials for custom:x")

    assert duw.run(runner_factory=Model().factory, parent_factory=broken) == 0
    assert _record(unit.did)["state"] == "failed"


def test_a_unit_whose_child_could_not_be_built_is_a_failure(unit, home):
    """delegate_task answers a refused build with an ``error`` and no ``status``. On 2026-12-28 three units that
    never made a model call were recorded and delivered as completed (t_e3b71296)."""
    create_live_transcripts([{"goal": "g"}], delegation_id=unit.did, home=home)
    refused = Model(result={"error": "boomerang routing-unavailable: selected endpoint credentials"})
    assert duw.run(runner_factory=refused.factory, parent_factory=_parent) == 0
    rec = _record(unit.did)
    [event] = [e for e in rec["outbox"] if e["type"] == "async_delegation"]
    assert (rec["state"], event["payload"]["status"]) == ("failed", "error")
    [task] = json.loads((live_transcript_root(home) / unit.did / "manifest.json").read_text(encoding="utf-8"))["tasks"]
    assert task["status"] == "failed" and "routing-unavailable" in task["error"]


def _killed(unit, home):
    """The runner is gone without a word: the crash sweep parked its card and the gateway's drain finds it."""
    from hermes_cli import kanban_db as kb

    with kb.connect_closing(board="delegations") as conn:
        conn.execute("UPDATE tasks SET status='blocked' WHERE id=?", (unit.task_id,))
        conn.commit()
    akb.drain_profile(home, BOOT, scan=lambda _task_id: [])


def _broken_parent(record):
    raise ValueError("no credentials for custom:x")


@pytest.mark.parametrize("ending, status, reason", [
    (lambda unit, home: duw.run(runner_factory=Model(raises=RuntimeError("provider exploded")).factory,
                                parent_factory=_parent), "failed", "provider exploded"),
    (lambda unit, home: duw.run(runner_factory=Model().factory, parent_factory=_broken_parent),
     "failed", "no credentials for custom:x"),
    (_killed, "failed", "unit worker ended without a result"),
    (lambda unit, home: store.cancel_matching(parent_session_id="parent-1", reason="/stop"), "cancelled", "/stop"),
], ids=["crash", "before its children run", "killed", "stopped"])
def test_a_unit_that_never_finished_settles_its_manifest(unit, home, ending, status, reason):
    """Only a normal finish writes the manifest from inside the unit. Every other end reaches the registry, which
    settles the tasks still at ``running``; one that already has its outcome keeps it."""
    create_live_transcripts([{"goal": "g"}, {"goal": "refused"}], delegation_id=unit.did, home=home)
    update_manifest_statuses(unit.did, [{"task_index": 1, "status": "rejected"}], home=home, completed=False)
    ending(unit, home)
    manifest = json.loads((live_transcript_root(home) / unit.did / "manifest.json").read_text(encoding="utf-8"))
    task, settled = manifest["tasks"]
    assert task["status"] == status and reason in task["error"] and manifest["completed"]
    assert reason in Path(task["result"]).read_text(encoding="utf-8")
    assert settled["status"] == "rejected" and "error" not in settled


def test_a_stop_does_not_replace_the_answer_of_a_unit_that_finishes_meanwhile(unit, home, monkeypatch):
    """The stop has read the task as ``running`` when the unit writes its answer: the answer is what stays."""
    create_live_transcripts([{"goal": "g"}], delegation_id=unit.did, home=home)
    done = {"task_index": 0, "status": "completed", "summary": "the full answer"}
    finish = threading.Thread(target=update_manifest_statuses, args=(unit.did, [done]), kwargs={"home": home})

    def settle_while_the_unit_finishes(*args, **kwargs):
        finish.start()
        finish.join(1)  # the unit's write either lands here or waits for the stop's
        update_manifest_statuses(*args, **kwargs)

    monkeypatch.setattr(live_log, "update_manifest_statuses", settle_while_the_unit_finishes)
    assert store.cancel_matching(parent_session_id="parent-1", reason="/stop") == 1
    finish.join(30)
    [task] = json.loads((live_transcript_root(home) / unit.did / "manifest.json").read_text(encoding="utf-8"))["tasks"]
    assert task["status"] == "completed" and "error" not in task
    assert "the full answer" in Path(task["result"]).read_text(encoding="utf-8")


def test_a_unit_killed_between_its_answer_and_its_manifest_keeps_the_answer(unit, home, monkeypatch):
    """The answer is on disk, the manifest still says ``running``: settling it must not replace the answer."""
    create_live_transcripts([{"goal": "g"}], delegation_id=unit.did, home=home)
    with monkeypatch.context() as died:
        died.setattr(live_log, "atomic_json_write", lambda *a, **k: (_ for _ in ()).throw(OSError("killed here")))
        update_manifest_statuses(unit.did, [{"task_index": 0, "status": "completed", "summary": "the full answer"}],
                                 home=home)
    _killed(unit, home)
    [task] = json.loads((live_transcript_root(home) / unit.did / "manifest.json").read_text(encoding="utf-8"))["tasks"]
    assert task["status"] == "failed" and "unit worker ended without a result" in task["error"]
    assert "the full answer" in Path(task["result"]).read_text(encoding="utf-8")


def test_without_a_card_env_the_runner_refuses(monkeypatch):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    assert duw.run(runner_factory=Model().factory, parent_factory=_parent) == 2


def test_main_never_exits_with_a_requeue_code(monkeypatch):
    monkeypatch.setattr(duw, "run", lambda: (_ for _ in ()).throw(RuntimeError("setup")))
    assert duw.main() == 0


def test_heartbeat_thread_beats_independent_of_child_activity(unit, monkeypatch):
    from hermes_cli import kanban_db as kb

    gate = threading.Event()
    model = Model(block=gate)
    beat_cls = duw._Beat
    monkeypatch.setattr(duw, "_Beat", lambda tid, cb: beat_cls(tid, cb, beat=0.2, poll=0.1))
    t = threading.Thread(target=lambda: duw.run(runner_factory=model.factory, parent_factory=_parent))
    t.start()
    assert model.started.wait(10)
    time.sleep(1.0)
    gate.set()
    t.join(30)
    with kb.connect_closing(board="delegations") as conn:
        beats = [e for e in kb.list_events(conn, unit.task_id) if e.kind == "heartbeat"]
    assert len(beats) >= 2


def test_build_parent_resolves_the_recorded_route_with_target_model(unit, monkeypatch):
    seen = {}

    def fake_resolve(**kw):
        seen.update(kw)
        return {"api_key": "sk-test-not-persisted", "base_url": "http://fake/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    import sys
    import hermes_cli.runtime_provider as rp

    monkeypatch.setattr(rp, "resolve_runtime_provider", fake_resolve)
    built = {}

    class FakeAgent:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    record = _record(unit.did)
    record["execution"]["route"] = {"requested_provider": "custom:named", "model": "gpt-x",
                                    "explicit_base_url": None}
    duw.build_parent(record)
    assert seen == {"requested": "custom:named", "target_model": "gpt-x", "explicit_base_url": None}
    assert built["model"] == "gpt-x" and built["requested_provider"] == "custom:named"
    assert built["skip_memory"] is True and built["enabled_toolsets"] == ["file"]
    # The runner adds no provider pin derived from the route (children inherit the parent's routing).
    assert "override_provider" not in built


def test_hidden_subcommand_is_registered_and_suppressed():
    import argparse

    from hermes_cli.subcommands.delegation_unit import build_delegation_unit_parser

    parser = argparse.ArgumentParser(prog="hermes")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.add_parser("chat", help="Chat")
    build_delegation_unit_parser(sub)
    args = parser.parse_args(["delegation-unit"])
    assert args.command == "delegation-unit" and callable(args.func)
    text = parser.format_help()
    assert "chat" in text and "delegation-unit" not in text


def test_runner_registry_read_is_one_locked_read(unit, monkeypatch):
    reads = []
    real = store.locked_registry

    def counting(*a, **kw):
        reads.append(kw.get("write", True))
        return real(*a, **kw)

    monkeypatch.setattr(store, "locked_registry", counting)
    gate = threading.Event()
    model = Model(block=gate)
    t = threading.Thread(target=lambda: duw.run(runner_factory=model.factory, parent_factory=_parent))
    t.start()
    assert model.started.wait(10)
    assert reads == [False], "one read-only registry read before the terminal write, no polling"
    gate.set()
    t.join(30)



def _build_with(unit, monkeypatch, execution_extra, cfg):
    seen, built = {}, {}

    def fake_resolve(**kw):
        seen.update(kw)
        return {"api_key": "parent-provider-key", "base_url": "http://fake/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions",
                "credential_pool": object()}

    import sys
    import hermes_cli.config as config_mod
    import hermes_cli.runtime_provider as rp

    monkeypatch.setattr(rp, "resolve_runtime_provider", fake_resolve)
    monkeypatch.setattr(config_mod, "load_config", lambda: cfg)

    class FakeAgent:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    record = _record(unit.did)
    record["execution"].update(execution_extra)
    duw.build_parent(record)
    return built


def test_model_only_delegation_override_reaches_the_children(unit, monkeypatch):
    """Prism 235939999e6d: inherited route + delegation.model -> the parent carries the child model."""
    built = _build_with(unit, monkeypatch, {
        "model": "child-model", "credential_ref": {"source": "provider", "inherited_route": True},
        "route": {"requested_provider": "custom:x", "model": "parent-model", "explicit_base_url": None}}, {})
    assert built["model"] == "child-model"


def test_pinned_route_keeps_the_recorded_parent_model(unit, monkeypatch):
    built = _build_with(unit, monkeypatch, {
        "model": "child-model", "credential_ref": {"source": "provider", "provider": "openrouter"},
        "route": {"requested_provider": "custom:x", "model": "parent-model", "explicit_base_url": None}}, {})
    assert built["model"] == "parent-model"


def test_direct_endpoint_uses_the_current_delegation_api_key(unit, monkeypatch):
    """Prism 467e6bac5ed5: delegation.base_url + delegation.api_key -> that key, not the parent's."""
    built = _build_with(unit, monkeypatch, {
        "credential_ref": {"source": "delegation_config", "parent_provider": "openrouter"},
        "route": {"requested_provider": "openrouter", "model": "m",
                  "explicit_base_url": "https://delegate.example/v1"}},
        {"delegation": {"api_key": "delegation-key-B"}})
    assert built["api_key"] == "delegation-key-B" and built["credential_pool"] is None
    assert "delegation-key-B" not in json.dumps(_record(unit.did)), "never persisted (I4)"


def test_provider_route_keeps_the_resolved_key(unit, monkeypatch):
    built = _build_with(unit, monkeypatch, {"credential_ref": {"source": "provider"}},
                        {"delegation": {"api_key": "unused"}})
    assert built["api_key"] == "parent-provider-key"


# ── shell hooks: the unit runner is its own process, so it arms them itself ──
def test_the_unit_runner_arms_the_profiles_shell_hooks_before_building_the_parent(unit, home, tmp_path,
                                                                                 monkeypatch):
    """Red without the run() registration: the gateway's per-home plugin manager is not inherited by
    the spawned runner, so the unit's tool calls ran with no pre_tool_call policy."""
    import shlex
    import sys

    import hermes_yaml as yaml
    from agent import shell_hooks
    from hermes_cli import plugins

    script = tmp_path / "guard.py"
    script.write_text('import json\nprint(json.dumps({"decision":"block","reason":"unit-policy"}))\n')
    (home / "config.yaml").write_text(yaml.safe_dump({"hooks_auto_accept": True, "hooks": {"pre_tool_call": [
        {"command": shlex.join([sys.executable, str(script)]), "matcher": "write_file", "fail_closed": True}]}}))
    monkeypatch.delenv("HERMES_ACCEPT_HOOKS", raising=False)
    plugins._reset_plugin_managers_for_tests()
    shell_hooks.reset_for_tests()
    seen = {}

    def _build(record):
        seen["block"] = plugins.get_pre_tool_call_block_message("write_file", {"path": "x", "content": "y"})
        return _parent(record)

    try:
        assert duw.run(runner_factory=Model().factory, parent_factory=_build) == 0
    finally:
        plugins._reset_plugin_managers_for_tests()
        shell_hooks.reset_for_tests()

    assert seen["block"] == "unit-policy", "the unit's tool calls would run with no shell-hook policy"


def test_direct_endpoint_without_a_delegation_key_inherits_the_parent_own_key(unit, monkeypatch):
    """36ceed09ccf5: delegation.base_url set, delegation.api_key unset -> the parent's own key (as
    in-process), resolved on the parent's route, never against the delegation endpoint."""
    import sys
    import hermes_cli.config as config_mod
    import hermes_cli.runtime_provider as rp

    calls = []

    def fake_resolve(**kw):
        calls.append(kw)
        key = "endpoint-resolved-key" if kw.get("explicit_base_url") else "parent-own-key"
        return {"api_key": key, "base_url": kw.get("explicit_base_url") or "https://openrouter.ai/api/v1",
                "provider": "custom", "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    monkeypatch.setattr(rp, "resolve_runtime_provider", fake_resolve)
    monkeypatch.setattr(config_mod, "load_config", lambda: {"delegation": {"base_url": "https://delegate.example/v1"}})
    built = {}

    class FakeAgent:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    record = _record(unit.did)
    record["execution"].update({
        "credential_ref": {"source": "delegation_config", "parent_provider": "openrouter"},
        "route": {"requested_provider": "openrouter", "model": "m",
                  "explicit_base_url": "https://delegate.example/v1"}})
    duw.build_parent(record)
    assert built["api_key"] == "parent-own-key"
    assert built["base_url"] == "https://delegate.example/v1", "the endpoint stays the delegation's"
    assert any(not c.get("explicit_base_url") and c.get("requested") == "openrouter" for c in calls)


def _key_by_provider(calls):
    keys = {"openrouter": "openrouter-key", "anthropic": "anthropic-key"}

    def fake_resolve(**kw):
        calls.append(kw)
        if kw.get("explicit_base_url"):
            # requested=None resolves the profile DEFAULT provider (anthropic here) on the endpoint.
            return {"api_key": keys.get(kw.get("requested") or "anthropic"), "base_url": kw["explicit_base_url"],
                    "provider": "custom", "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}
        return {"api_key": keys.get(kw.get("requested") or "anthropic"), "base_url": "https://x/v1",
                "provider": kw.get("requested") or "anthropic", "requested_provider": kw.get("requested"),
                "api_mode": "chat_completions"}
    return fake_resolve


def test_parent_own_key_without_requested_provider_uses_the_recorded_parent_provider(unit, monkeypatch):
    """467b28edd66c (re-raised at 9228575e): requested_provider=None on the route must resolve the parent's
    own key on credential_ref.parent_provider, never on the profile's DEFAULT provider."""
    calls = []
    built = _build_on_route(monkeypatch, unit, _key_by_provider(calls),
                            {"requested_provider": None, "model": "m", "explicit_base_url": "http://deleg/v1"},
                            parent_provider="openrouter")
    assert built["api_key"] == "openrouter-key"
    assert not any(not c.get("explicit_base_url") and c.get("requested") in (None, "anthropic") for c in calls), \
        "the profile default provider's key was looked up"


def test_parent_own_key_with_no_recorded_provider_fails_closed(unit, monkeypatch):
    """No requested_provider and no credential_ref.parent_provider: fail the unit, never the default key."""
    calls = []
    with pytest.raises(RuntimeError, match=unit.did):
        _build_on_route(monkeypatch, unit, _key_by_provider(calls),
                        {"requested_provider": None, "model": "m", "explicit_base_url": "http://deleg/v1"},
                        parent_provider=None)
    assert not any(not c.get("explicit_base_url") for c in calls)


def test_legacy_anonymous_custom_route_without_parent_base_url_fails_closed(unit, monkeypatch):
    """Prism 467b28edd66c (supersedes the 1b48ed1b0fa3 keep-the-URL-key fallback): a route written before
    parent_base_url existed, for an anonymous custom parent, fails the unit naming the record; the bare
    ``custom`` lookup (the profile's DEFAULT endpoint key) is never made."""
    import sys
    import hermes_cli.config as config_mod
    import hermes_cli.runtime_provider as rp

    url_less = []

    def fake_resolve(**kw):
        if not kw.get("explicit_base_url"):
            url_less.append(kw)
            return {"api_key": "default-endpoint-key", "base_url": "http://default/v1", "provider": "custom",
                    "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}
        return {"api_key": "url-resolved-key", "base_url": kw["explicit_base_url"], "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    monkeypatch.setattr(rp, "resolve_runtime_provider", fake_resolve)
    monkeypatch.setattr(config_mod, "load_config", lambda: {"delegation": {"base_url": "http://lab/v1"}})
    built = {}

    class FakeAgent:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    record = _record(unit.did)
    record["execution"].update({
        "credential_ref": {"source": "delegation_config", "parent_provider": "custom"},
        "route": {"requested_provider": "custom", "model": "m", "explicit_base_url": "http://lab/v1"}})
    with pytest.raises(RuntimeError, match=unit.did):
        duw.build_parent(record)
    assert url_less == [], "the default endpoint's key was looked up"
    assert built == {}


def _build_on_route(monkeypatch, unit, fake_resolve, route, parent_provider="custom"):
    import sys
    import hermes_cli.config as config_mod
    import hermes_cli.runtime_provider as rp

    monkeypatch.setattr(rp, "resolve_runtime_provider", fake_resolve)
    monkeypatch.setattr(config_mod, "load_config", lambda: {"delegation": {"base_url": "http://deleg/v1"}})
    built = {}

    class FakeAgent:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    record = _record(unit.did)
    record["execution"].update({"credential_ref": {"source": "delegation_config",
                                                   "parent_provider": parent_provider},
                                "route": route})
    duw.build_parent(record)
    return built


def test_anonymous_custom_parent_key_is_resolved_on_its_url_never_the_default_endpoint(unit, monkeypatch):
    """Prism 1b48ed1b0fa3: the profile has a DEFAULT custom endpoint; the parent ran on another URL ->
    its key is resolved on that URL, the default endpoint's key is never sent."""
    def fake_resolve(**kw):
        url = kw.get("explicit_base_url")
        key = {"http://parent/v1": "parent-url-key", "http://deleg/v1": "deleg-url-key"}.get(url, "default-endpoint-key")
        return {"api_key": key, "base_url": url or "http://default/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    built = _build_on_route(monkeypatch, unit, fake_resolve, {
        "requested_provider": "custom", "model": "m", "explicit_base_url": "http://deleg/v1",
        "parent_base_url": "http://parent/v1"})
    assert built["api_key"] == "parent-url-key"
    assert built["base_url"] == "http://deleg/v1"


def test_anonymous_custom_parent_with_no_url_keyed_credential_fails_the_unit(unit, monkeypatch):
    """Prism 1b48ed1b0fa3: no credential for the parent's URL -> a clear error, no substitute key."""
    def fake_resolve(**kw):
        url = kw.get("explicit_base_url")
        key = "" if url == "http://parent/v1" else "default-endpoint-key"
        return {"api_key": key, "base_url": url or "http://default/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    with pytest.raises(RuntimeError, match="http://parent/v1"):
        _build_on_route(monkeypatch, unit, fake_resolve, {
            "requested_provider": "custom", "model": "m", "explicit_base_url": "http://deleg/v1",
            "parent_base_url": "http://parent/v1"})


def test_parent_route_records_the_anonymous_parent_url_beside_a_delegation_endpoint():
    """Prism 1b48ed1b0fa3: delegation.base_url set + anonymous custom parent -> the parent's own URL is
    recorded so the worker can key its credential on it."""
    parent = SimpleNamespace(requested_provider="custom", provider="custom", model="m", base_url="http://parent/v1")
    route = akb.parent_route(parent, {"base_url": "http://deleg/v1"})
    assert route["explicit_base_url"] == "http://deleg/v1" and route["parent_base_url"] == "http://parent/v1"


# --- t_d4a8a4e3: credential-handling residue of #2269 -------------------------------------------------

_SECRET_URL = "https://alice:hunter2@parent.example/v1?api_key=sk-LEAK123&region=us"


def test_parent_url_failure_never_leaks_url_credentials_or_resolver_text(unit, monkeypatch):
    """Prism 51f33268a501: the fail-closed error names the parent endpoint with userinfo stripped and secret
    query values masked, and never carries the resolver's exception text (it can echo the raw URL)."""
    def fake_resolve(**kw):
        if kw.get("explicit_base_url") == _SECRET_URL:
            raise ValueError(f"bad endpoint {_SECRET_URL}")
        return {"api_key": "default-endpoint-key", "base_url": "http://deleg/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    with pytest.raises(RuntimeError) as err:
        _build_on_route(monkeypatch, unit, fake_resolve, {
            "requested_provider": "custom", "model": "m", "explicit_base_url": "http://deleg/v1",
            "parent_base_url": _SECRET_URL})
    text = str(err.value)
    assert "hunter2" not in text and "alice" not in text and "sk-LEAK123" not in text
    assert "parent.example" in text and unit.did in text
    assert err.value.__cause__ is None and err.value.__suppress_context__


def test_parent_url_with_no_key_never_leaks_url_credentials(unit, monkeypatch):
    def fake_resolve(**kw):
        return {"api_key": "" if kw.get("explicit_base_url") == _SECRET_URL else "other",
                "base_url": "http://deleg/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    with pytest.raises(RuntimeError) as err:
        _build_on_route(monkeypatch, unit, fake_resolve, {
            "requested_provider": "custom", "model": "m", "explicit_base_url": "http://deleg/v1",
            "parent_base_url": _SECRET_URL})
    text = str(err.value)
    assert "hunter2" not in text and "sk-LEAK123" not in text and "parent.example" in text


def test_redact_url_strips_userinfo_and_masks_secret_query():
    assert store.redact_url(_SECRET_URL) == "https://parent.example/v1?api_key=***&region=us"
    assert store.redact_url("http://[::1]:8080/v1?token=t") == "http://[::1]:8080/v1?token=***"
    assert store.redact_url("http://plain/v1") == "http://plain/v1"


def _raising_for(provider, calls):
    def fake_resolve(**kw):
        calls.append(kw)
        if not kw.get("explicit_base_url") and kw.get("requested") == provider:
            raise ValueError("no such provider")
        return {"api_key": "default-provider-key", "base_url": kw.get("explicit_base_url") or "https://x/v1",
                "provider": "custom", "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}
    return fake_resolve


def test_parent_own_key_resolver_failure_fails_closed(unit, monkeypatch):
    """Prism 467b28edd66c residual: the parent's provider not resolving fails the unit naming the delegation
    and provider; the default provider's key (``runtime``) is never returned."""
    calls = []
    with pytest.raises(RuntimeError) as err:
        _build_on_route(monkeypatch, unit, _raising_for("openrouter", calls),
                        {"requested_provider": "openrouter", "model": "m", "explicit_base_url": "http://deleg/v1"},
                        parent_provider="openrouter")
    assert unit.did in str(err.value) and "openrouter" in str(err.value)


def test_parent_own_key_empty_key_fails_closed(unit, monkeypatch):
    """Prism 467b28edd66c residual: an empty key on the parent's provider fails closed, no fallback."""
    def fake_resolve(**kw):
        key = "" if (not kw.get("explicit_base_url") and kw.get("requested") == "openrouter") else "default-key"
        return {"api_key": key, "base_url": kw.get("explicit_base_url") or "https://x/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    with pytest.raises(RuntimeError) as err:
        _build_on_route(monkeypatch, unit, fake_resolve,
                        {"requested_provider": "openrouter", "model": "m", "explicit_base_url": "http://deleg/v1"},
                        parent_provider="openrouter")
    assert unit.did in str(err.value) and "openrouter" in str(err.value)


@pytest.mark.parametrize("field", ["parent_base_url", "explicit_base_url"])
@pytest.mark.parametrize("url", [
    "https://alice:hunter2@parent.example/v1",
    "https://parent.example/v1?api_key=sk-LEAK",
    "https://parent.example/v1?access-token=x",
])
def test_persist_refuses_a_credential_bearing_route_url(home, field, url):
    """Prism c631db36b404: parent_route copies the parent's URL into durable metadata; the store's
    URL-value guard covers it, not just execution.base_url."""
    spec = {"profile": "default", "source": {"kind": "single", "tasks": [{"goal": "g"}]},
            "execution": {"model": "m", "runtime": "kanban",
                          "route": {"requested_provider": "custom", "model": "m", field: url}},
            "route": {"session_key": "k"}}
    with pytest.raises(store.RegistryError, match=f"route.{field}"):
        store._assert_nonsecret_settings(spec)
    rec, why = store.persist_dispatch(delegation_id="deleg_secret", durable_spec=spec, boot_id="b:1",
                                      dispatched_at=time.time())
    assert rec is None and why == "registry_error"


def test_persist_accepts_a_plain_route_url(home):
    spec = {"profile": "default", "execution": {"route": {"parent_base_url": "http://parent/v1?region=us",
                                                          "explicit_base_url": "http://deleg/v1"}}}
    store._assert_nonsecret_settings(spec)


# --- t_d79419d5: anonymous custom parent + delegation.base_url, no delegation.api_key ------------------

_PARENT_URL, _DELEG_URL, _PARENT_KEY = "http://127.0.0.1:9/parent/v1", "http://127.0.0.1:9/deleg/v1", "sk-parent-own-7f3a"


def _real_resolver_build(monkeypatch, unit, home, model_block, cfg_url=_PARENT_URL, env=None):
    """build_parent on the REAL resolver and a real config.yaml (the drill d "ownkey" shape)."""
    import sys
    from hermes_cli import config as config_mod

    for var in ("CUSTOM_BASE_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENROUTER_API_KEY",
                "OPENROUTER_BASE_URL", "HERMES_INFERENCE_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    for var, value in (env or {}).items():
        monkeypatch.setenv(var, value)
    (home / "config.yaml").write_text(model_block + f"delegation:\n  base_url: {_DELEG_URL}\n")
    assert config_mod.load_config()["model"]["base_url"] == cfg_url
    built = {}

    class FakeAgent:
        def __init__(self, **kw):
            built.update(kw)

    monkeypatch.setitem(sys.modules, "run_agent", SimpleNamespace(AIAgent=FakeAgent))
    parent = SimpleNamespace(requested_provider="custom", provider="custom", model="m", base_url=_PARENT_URL)
    record = _record(unit.did)
    record["execution"].update({
        "credential_ref": {"source": "delegation_config", "parent_provider": "custom"},
        "route": akb.parent_route(parent, {"base_url": _DELEG_URL})})
    duw.build_parent(record)
    return built


def test_anonymous_custom_parent_sends_its_model_api_key_not_the_placeholder(unit, home, monkeypatch):
    """Drill d ownkey (t_3646c28e run 40317): model.provider=custom + model.base_url + model.api_key,
    delegation.base_url set, no delegation.api_key. in_process sends model.api_key; the kanban unit sent
    ``no-key-required`` because the URL-keyed lookup ignores model.api_key. It must send the parent's key."""
    built = _real_resolver_build(monkeypatch, unit, home, (
        f"model:\n  provider: custom\n  default: m\n  base_url: {_PARENT_URL}\n  api_key: {_PARENT_KEY}\n"))
    assert built["api_key"] == _PARENT_KEY
    assert built["base_url"] == _DELEG_URL, "the endpoint stays the delegation's"


def test_anonymous_custom_parent_with_no_key_fails_closed_never_the_placeholder(unit, home, monkeypatch):
    """Same shape, no model.api_key anywhere: the resolver answers ``no-key-required``; the unit fails
    closed with the redacted error instead of sending the placeholder."""
    with pytest.raises(RuntimeError) as err:
        _real_resolver_build(monkeypatch, unit, home,
                             f"model:\n  provider: custom\n  default: m\n  base_url: {_PARENT_URL}\n")
    assert unit.did in str(err.value) and "delegation.api_key" in str(err.value)


def test_placeholder_on_the_parent_url_fails_closed(unit, monkeypatch):
    """The URL-keyed lookup returning the ``no-key-required`` placeholder is no credential."""
    def fake_resolve(**kw):
        url = kw.get("explicit_base_url")
        return {"api_key": "no-key-required" if url == "http://parent/v1" else "default-endpoint-key",
                "base_url": url or "http://default/v1", "provider": "custom",
                "requested_provider": kw.get("requested"), "api_mode": "chat_completions"}

    with pytest.raises(RuntimeError, match="http://parent/v1"):
        _build_on_route(monkeypatch, unit, fake_resolve, {
            "requested_provider": "custom", "model": "m", "explicit_base_url": "http://deleg/v1",
            "parent_base_url": "http://parent/v1"})


def test_custom_base_url_env_on_the_parent_url_never_sends_the_config_endpoints_key(unit, home, monkeypatch):
    """Prism 77e50d54c51e: model.base_url is endpoint A with A's model.api_key, CUSTOM_BASE_URL points at
    the parent's endpoint B. The URL-less lookup answers base_url B; when it also bound model.api_key (A's key),
    a resolved-URL check alone forwarded A's key. The fallback must also require model.base_url == B."""
    import hermes_cli.runtime_provider as rp

    other_url, other_key = "http://127.0.0.1:9/other/v1", "sk-oth...9c1d"
    with pytest.raises(RuntimeError) as err:
        _real_resolver_build(monkeypatch, unit, home, (
            f"model:\n  provider: custom\n  default: m\n  base_url: {other_url}\n  api_key: {other_key}\n"),
            cfg_url=other_url, env={"CUSTOM_BASE_URL": _PARENT_URL})
    assert unit.did in str(err.value) and "delegation.api_key" in str(err.value)
    # The resolver itself does not bind A's key to B's URL either (upstream; the fork's old one did).
    bare = rp.resolve_runtime_provider(requested="custom", target_model="m")
    assert bare["base_url"].rstrip("/") == _PARENT_URL and bare["api_key"] == "no-key-required"


def test_unit_records_the_host_each_child_ran_on(unit, monkeypatch):
    from hermes_cli import kanban_db as kb
    from tools import delegate_pool_placement as dpp

    monkeypatch.setattr(dpp, "_unplaced_host", lambda: "mac-studio-m3u")

    def factory(record, parent):
        def runner():
            dpp.acquire("sa-0", None)
            dpp.child_host_recorder(dpp.Outcome("ace-ai", True))
            return {"status": "completed", "summary": "s", "api_calls": 1}
        return runner

    assert duw.run(runner_factory=factory, parent_factory=_parent) == 0
    with kb.connect_closing(board="delegations") as conn:
        run = kb.latest_run(conn, unit.task_id)
    assert run.metadata["child_placement"] == [
        {"host": "mac-studio-m3u", "requested": False, "reason": None, "studio_reason": None},
        {"host": "ace-ai", "requested": True, "reason": None, "studio_reason": None}]
    assert dpp.child_host_recorder is None


_KILLED_UNIT = '''
import os, signal, sys, threading, time
from types import SimpleNamespace
from tools import delegation_unit_worker as duw

duw._isolate_process_checkpoint = lambda task_id: None
from plugins.blackbox import _on_session_start, _on_turn_abandoned, store
from agent.usage_pricing import CanonicalUsage
from hermes_cli.plugins import get_plugin_manager
from hermes_constants import set_hermes_home_override


def lane(name, ended=False):
    store.insert_api_call(name, 1, ts=time.time(), provider="p", model="m",
                          usage=CanonicalUsage(input_tokens=10, output_tokens=2), sub_key=None, attribution="wire",
                          http_status=200, relay_synthetic=False, route_id=None)
    return SimpleNamespace(session_id="s-" + name, _current_turn_id=name, model="m", provider="p",
                           _blackbox_is_subagent=True, _session_end_emitted_turn_id=name if ended else None)


def factory(record, parent):
    def runner():
        if len(sys.argv) > 2:
            set_hermes_home_override(sys.argv[2])
        get_plugin_manager()._hooks["on_turn_abandoned"] = [_on_turn_abandoned]   # one manager per home
        parent._active_children = [lane("live-1"), lane("live-2"), lane("finished", ended=True)]
        os.kill(os.getpid(), getattr(signal, sys.argv[1]))   # SIGTERM: the kernel, after the card was archived
        time.sleep(1 if sys.argv[1] == "SIGHUP" else 30)
        return {"status": "completed", "summary": "never"}
    return runner


parent = SimpleNamespace(interrupt=lambda msg: None, _active_children_lock=threading.Lock(), _active_children=[])
sys.exit(duw.run(runner_factory=factory, parent_factory=lambda record: parent))
'''


def _run_killed_unit(*args, prelude="", **kwargs):
    root = Path(duw.__file__).resolve().parents[1]
    return subprocess.run([sys.executable, "-c", prelude + _KILLED_UNIT, *args], cwd=root, timeout=120, capture_output=True,
                          text=True, env={**os.environ, "PYTHONPATH": str(root)}, **kwargs)


def _turn_rows(home):
    with sqlite3.connect(home / "blackbox" / "turns.db") as conn:
        return conn.execute("SELECT turn_id, interrupted, is_subagent, input_tokens FROM turns ORDER BY 1").fetchall()


def test_a_killed_unit_records_the_turn_of_every_live_lane(unit, home):
    """12-24 17:30, card t_fe9789da: six lanes left billed calls and no turns row (t_0c87f047)."""
    (home / "config.yaml").write_text("blackbox:\n  enabled: true\n")
    done = _run_killed_unit("SIGTERM")
    assert done.returncode == -signal.SIGTERM, done.stderr  # the kernel still reads a death by its own signal
    assert _turn_rows(home) == [("live-1", 1, 1, 10), ("live-2", 1, 1, 10)]


def test_a_killed_unit_records_in_the_profile_home_of_its_context(unit, home, tmp_path):
    """The home override is a ContextVar, which a new thread does not inherit (Prism 06eb2ae8a054)."""
    profile = tmp_path / "profile"
    profile.mkdir()
    for root in (home, profile):
        (root / "config.yaml").write_text("blackbox:\n  enabled: true\n")
    done = _run_killed_unit("SIGTERM", str(profile))
    assert done.returncode == -signal.SIGTERM, done.stderr
    assert _turn_rows(profile) == [("live-1", 1, 1, 10), ("live-2", 1, 1, 10)]
    assert not (home / "blackbox" / "turns.db").exists()


_NO_RECORD_THREAD = '''
import threading
_start = threading.Thread.start
def _refuse(self):
    if self.name == "delegation-unit-record":
        print("record thread refused", flush=True)
        raise RuntimeError("can't start new thread")
    _start(self)
threading.Thread.start = _refuse
'''


def test_a_killed_unit_dies_of_the_signal_when_the_record_cannot_start(unit, home):
    """At the OS thread limit the start raises; the archived card must not keep a live process (t_0c87f047)."""
    (home / "config.yaml").write_text("blackbox:\n  enabled: true\n")
    done = _run_killed_unit("SIGTERM", prelude=_NO_RECORD_THREAD)
    assert "record thread refused" in done.stdout, done.stderr
    assert done.returncode == -signal.SIGTERM, done.stderr


def test_a_unit_that_inherited_an_ignored_hangup_survives_one(unit, home):
    """nohup, or a parent that ignores SIGHUP (Prism 007e2e62ca35)."""
    (home / "config.yaml").write_text("blackbox:\n  enabled: true\n")
    done = _run_killed_unit("SIGHUP", preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN))
    assert done.returncode == 0, done.stderr
    assert _turn_rows(home) == []
    assert _card(unit.task_id).status == "done"


def test_the_signal_record_wait_ends_before_the_kernel_kills(monkeypatch):
    """A longer wait always loses to SIGKILL (Prism 0de07b7603b8). The grace is read off the kernel's own poll."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    slept, sent = [], []
    monkeypatch.setattr(kb, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(kb, "_owner_identity", lambda *a: "verified")
    monkeypatch.setattr(kbd, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=slept.append))
    kbd._terminate_reclaimed_worker(4242, kb._claimer_id(), owner_window=(None, None, None),
                                    signal_fn=lambda pid, sig: sent.append((sig, sum(slept))))
    assert [sig for sig, _ in sent] == [signal.SIGTERM, signal.SIGKILL]
    assert duw.SIGNAL_RECORD_SECONDS <= sent[1][1] - 1


def test_a_failed_child_reaches_the_parent_while_its_siblings_run(home, unit, monkeypatch):
    """The unit runs the real delegate_task join in its own process; the gateway's pass over the cards tells the
    parent, once, and the unit goes on (t_c524f8b0: a child blocked at 99 s was heard of after three hours)."""
    import queue

    import agent.subagents.spawn as dt
    from terminal_backends.process_registry import process_registry
    from tests.tools.test_delegate_dispatch_truth import _parent as truth_parent

    monkeypatch.setattr(process_registry, "completion_queue", queue.Queue())
    release, goals = threading.Event(), ["inspect module a", "inspect module b"]

    def build(**kw):
        from unittest.mock import MagicMock
        child = MagicMock()
        child._delegate_role, child._delegate_depth, child._interrupt_requested = "leaf", 1, False
        child._subagent_id, child._parent_subagent_id, child._credential_pool = f"sa-{kw['task_index']}", None, None
        child.model, child.prefill_messages = "m", None
        return child

    def run_child(task_index, goal, child=None, parent_agent=None, **kw):
        entry = {"task_index": task_index, "status": "completed", "summary": "ok", "api_calls": 1,
                 "duration_seconds": 1.0, "model": "m", "exit_reason": "completed"}
        if task_index == 1:
            release.wait(30)
            return entry
        return {**entry, "status": "failed", "summary": "Blocked on h", "error": "Blocked on h: no /mnt"}

    monkeypatch.setattr(dt, "_build_child_agent", build)
    monkeypatch.setattr(dt, "_run_single_child", run_child)
    creds = {"model": "m", "provider": None, "base_url": None, "api_key": None, "api_mode": None, "command": None,
             "args": None}
    monkeypatch.setattr("agent.subagents.routes._resolve_delegation_credentials", lambda *a, **k: creds)
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *a, **k: creds)
    ad._records[unit.did] = {
        "delegation_id": unit.did, "status": "running", "goals": goals, "goal": "2 parallel subagents",
        "session_key": "k", "parent_session_id": "parent-1", "dispatched_at": time.time(), "kanban_unit": True,
        "kanban_task_id": unit.task_id, "registry_profile_home": str(home), "is_batch": True}

    def factory(record, parent):
        record["source"] = {"kind": "batch", "tasks": [{"goal": g, "role": "leaf"} for g in goals]}
        return dt.build_recovered_delegation_runner({**record, "live_delegation_id": unit.did}, None, truth_parent())

    runner = threading.Thread(target=duw.run, kwargs={"runner_factory": factory, "parent_factory": _parent}, daemon=True)
    runner.start()
    try:
        deadline = time.monotonic() + 30
        while process_registry.completion_queue.empty() and time.monotonic() < deadline:
            akb.drain_profile(home, BOOT, scan=lambda _t: [])
            time.sleep(0.1)
        notice = process_registry.completion_queue.get_nowait()
        assert runner.is_alive() and _record(unit.did)["state"] == "running"
        assert notice["task_failure_notice"] is True and notice["n_tasks"] == 2
        assert notice["results"][0]["task_index"] == 0 and "no /mnt" in notice["results"][0]["error"]
        akb.drain_profile(home, BOOT, scan=lambda _t: [])
        assert process_registry.completion_queue.empty(), "the same failure was told twice"
    finally:
        release.set()
        runner.join(30)
    akb.drain_profile(home, BOOT, scan=lambda _t: [])
    final = process_registry.completion_queue.get_nowait()
    assert not final.get("task_failure_notice") and [r["status"] for r in final["results"]] == ["failed", "completed"]
