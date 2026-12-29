"""Fork canary: background delegation that outlives its gateway, and no endpoint credentials in logs (audit L02).

Surfaces, all in files upstream owns:

* ``hermes_cli/main.py`` registers the hidden ``delegation-unit`` command the kanban dispatcher spawns;
* ``gateway/run_notifications.py`` drains finished units back into the chat that asked, from its watcher loop;
* ``tools/delegate_tool.py`` runs a unit in its own process when ``delegation.detached_background`` is on;
* ``agent/model_metadata.py`` and ``agent/client_lifecycle.py`` pass endpoint URLs through
  ``async_delegation_store.redact_url`` before logging them.

A merge that drops any of them raises nothing: the unit never starts, its answer never arrives, a restart kills it,
or a password in a base_url lands in ``agent.log``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from tests.tools.test_delegation_unit_worker import Model, _parent, home, unit  # noqa: F401 -- fixtures
from agent.subagents import background as ad
from tools import delegate_detached as dd
from tools import delegation_unit_worker as duw
from terminal_backends.process_registry import process_registry

_SECRET = "hunter2"
_URL = f"http://ace:{_SECRET}@127.0.0.1:9/v1"
_SAFE = "http://127.0.0.1:9/v1"


def _completions():
    out = []
    while not process_registry.completion_queue.empty():
        out.append(process_registry.completion_queue.get_nowait())
    return out


# ── the unit starts, and its answer comes back ─────────────────────────────


def test_the_dispatchers_command_line_runs_the_unit(unit, monkeypatch, capsys):  # noqa: F811
    """RED-PROVABLE: drop ``build_delegation_unit_parser(subparsers)`` from ``hermes_cli/main.py``: argparse
    refuses the command the dispatcher spawns."""
    from agent.subagents import spawn as delegate_tool
    from hermes_cli.main import _build_cli_parser, _parse_cli_args
    from tools import delegation_code_pin

    # Pinning the code is for a fresh unit process. This one is pytest: a repo file saved since it started (or in the
    # second before, which its start time may miss) reads as a checkout move, and pin_code would exec pytest again.
    pinned = []
    monkeypatch.setattr(delegation_code_pin, "pin_code", lambda **_kw: pinned.append(1))
    model = Model()
    monkeypatch.setattr(duw, "build_parent", _parent)
    monkeypatch.setattr(delegate_tool, "build_recovered_delegation_runner",
                        lambda record, continuation, parent, **kw: model.factory(record, parent))
    parser, subparsers = _build_cli_parser()
    args = _parse_cli_args(parser, subparsers, ["delegation-unit"])
    assert args.func(args) == 0
    assert (pinned, model.calls) == ([1], 1), "the unit never ran"
    assert "delegation-unit" not in parser.format_help(), "an internal command is listed in --help"


def test_the_gateway_delivers_a_finished_units_answer(unit, monkeypatch):  # noqa: F811
    """RED-PROVABLE: drop the ``_drain_kanban_delegation_cards`` call from ``_async_delegation_watcher`` (its only
    production caller), or the ``drain_profile`` call inside it: the finished unit's answer stays on disk and the
    chat never hears back."""
    from gateway import admitted_completion_sweep
    from gateway.run_notifications import GatewayNotificationsMixin

    delivered, ticks = [], []

    class Gateway(GatewayNotificationsMixin):
        _running = True

        def _current_boot_id(self):
            return "200:2.0"

        def _retain_background_task(self, task):
            return task

        def _sweep_orphaned_completion_ledgers(self):  # a different recovery path; it must not deliver the unit
            pass

        def _enrich_async_delegation_routing(self, evt):  # needs the session store
            pass

        async def _drain_watch_notifications(self, _queue):  # process pattern events
            pass

        async def _deliver_async_delegation_group(self, group):  # boundary: the platform adapter
            delivered.extend(group)
            return True

    gateway = Gateway()

    async def _sleep(_delay):  # the start-up wait, then one pass of the loop
        ticks.append(_delay)
        gateway._running = len(ticks) < 2

    async def _no_sweep(_gateway):
        return None

    assert duw.run(runner_factory=Model().factory, parent_factory=_parent) == 0
    _completions()
    monkeypatch.setattr(admitted_completion_sweep, "sweep_admitted_completions", _no_sweep)
    monkeypatch.setattr(asyncio, "sleep", _sleep)
    asyncio.run(gateway._async_delegation_watcher(interval=0))
    assert [e["summary"] for e in delivered if e.get("delegation_id") == unit.did] == ["unit answer"]


def test_a_detached_unit_runs_outside_the_gateway_process(home, tmp_path, monkeypatch):  # noqa: F811
    """RED-PROVABLE: in ``_delegate_task_impl`` drop the ``spawn_mode`` block: the unit runs on a gateway thread
    and dies with the gateway."""
    from gateway import status as gateway_status
    from gateway.session_context import clear_session_vars, set_session_vars
    from agent.subagents import spawn as dt
    from tests.tools.test_delegate_detached import _fake_child

    procs = []

    def spawn(*, attempt_id, profile_home, **_kw):  # process boundary: a real process, not a real agent
        job_dir = dd.job_dir_for(profile_home, attempt_id)
        proc = _fake_child(procs, job_dir, seconds=0.2, summary="from its own process")
        return dd.DetachedSpawn(job_dir, proc.pid, dd.process_create_time(proc.pid), proc)

    (home / "config.yaml").write_text("delegation:\n  detached_background: true\n", encoding="utf-8")
    monkeypatch.delenv("HERMES_KANBAN_BOARD", raising=False)
    monkeypatch.setattr(dd, "spawn_child", spawn)
    monkeypatch.setattr(dd, "spawn_mode", lambda: "in_process")  # host probe (systemd user bus)
    monkeypatch.setattr(gateway_status, "get_current_boot_id", lambda: "boot-a:1.0")
    monkeypatch.setattr(dt, "_build_child_preserving_parent_tools", lambda **kw: SimpleNamespace(
        _subagent_id=None, provider="p", model="m", prefill_messages=None))
    monkeypatch.setattr(dt, "_run_single_child", lambda *a, **kw: {
        "task_index": 0, "status": "completed", "summary": "from a gateway thread", "api_calls": 1,
        "duration_seconds": 0})
    parent = SimpleNamespace(model="m", provider="p", base_url=None, api_mode=None, session_id="parent-1",
                             enabled_toolsets=["file"], _delegate_depth=0, terminal_cwd=str(tmp_path))
    tokens = set_session_vars(platform="telegram", source="gateway", chat_id="1", async_delivery=True,
                              session_key="agent:main:telegram:dm:1", session_id="parent-1", profile="default")
    _completions()
    try:
        out = json.loads(dt.delegate_task(goal="port the module", background=True, parent_agent=parent))
        assert out.get("status") == "dispatched", out
        got, deadline = [], time.monotonic() + 8
        while not got and time.monotonic() < deadline:
            got = [e for e in _completions() if e.get("delegation_id") == out["delegation_id"]]
            time.sleep(0.05)
    finally:
        clear_session_vars(tokens)
        for proc in procs:
            proc.wait(timeout=5)
    assert got and "from its own process" in json.dumps(got[0], default=str), got


# ── endpoint credentials stay out of the log ───────────────────────────────


@pytest.fixture
def log(caplog):
    caplog.set_level(logging.DEBUG)
    yield caplog


def _assert_redacted(log, phrase):
    lines = [r.getMessage() for r in log.records if phrase in r.getMessage()]
    assert lines, f"no {phrase!r} line was logged; the canary proves nothing"
    assert all(_SECRET not in line and _SAFE in line for line in lines), lines


@pytest.mark.parametrize("live,phrase", [(8_192, "invalidating stale cache"), (131_072, "Reconciling stale")])
def test_context_reconcile_log_hides_the_url_password(log, monkeypatch, live, phrase):
    """RED-PROVABLE: log the bare ``base_url`` in either branch of ``_reconcile_local_cached_context_length``."""
    from agent import model_metadata as mm

    mm.save_context_length("canary-local-model", _URL, 200_000)
    monkeypatch.setattr(mm, "_query_local_context_length", lambda *a, **k: live)  # the HTTP probe
    assert mm.get_model_context_length("canary-local-model", base_url=_URL, provider="custom") == live
    _assert_redacted(log, phrase)


def test_codex_route_log_hides_the_url_password(log):
    """RED-PROVABLE: log the bare ``base_url`` in ``_resolve_custom_codex_route_context_length``."""
    from agent import model_metadata as mm

    providers = [{"name": "canary", "base_url": _URL, "api_mode": "codex_responses"}]
    assert mm.get_model_context_length("gpt-5.3-codex", base_url=_URL, provider="custom", custom_providers=providers)
    _assert_redacted(log, "Using Codex OAuth context length")


def _agent(base_url):
    from run_agent import AIAgent

    agent = object.__new__(AIAgent)
    agent.provider = agent.requested_provider = "openai-api"
    agent.api_mode, agent.model = "chat_completions", "canary"
    agent.base_url, agent.api_key = base_url, "sk-old"
    agent._client_kwargs = {"base_url": base_url, "api_key": "sk-old"}
    agent._fallback_activated = False
    return agent


def test_client_log_hides_the_url_password(log, monkeypatch):
    """RED-PROVABLE: use the bare ``base_url`` in ``_client_log_context``."""
    monkeypatch.setattr("run_agent.OpenAI", MagicMock())
    agent = _agent(_URL)
    agent._create_openai_client(dict(agent._client_kwargs), reason="canary", shared=True)
    _assert_redacted(log, "OpenAI client created (canary")


def test_env_refresh_log_hides_the_url_password(log, monkeypatch):
    """RED-PROVABLE: log the bare ``self.base_url`` in ``_try_refresh_env_client_credentials``."""
    env = {"OPENAI_API_KEY": "sk-old", "OPENAI_BASE_URL": _URL}
    monkeypatch.setattr("agent.credential_pool.get_env_prefer_dotenv", lambda key: env.get(key, ""))
    agent = _agent("https://api.openai.com/v1")
    agent._replace_primary_openai_client = MagicMock(return_value=True)
    agent._reapply_route_client_config = MagicMock()
    assert agent._try_refresh_env_client_credentials() is True
    assert agent.base_url == _URL  # the client still gets the real one
    _assert_redacted(log, "Applied updated .env credentials")
