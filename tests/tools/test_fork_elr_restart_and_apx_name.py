"""t_ffb9bf3e fix round r1 (orchestrator 2026-12-10 01:07).

- item 2: a background claude-elr fork child persists the relay FACE in its durable route, not its /pin
  URL, so a gateway restart refuses the rebuilt fork as every other lane does (seat_known, PR 837), instead
  of failing the whole unit on the URL compare in recover_route_parent.
- item 3: the claude-apx lane name takes 0 or a number with no leading zero (claude-apx-00 is no lane).
"""
from __future__ import annotations

import json
import logging
from contextlib import ExitStack
from unittest.mock import patch

import pytest

import agent.fork_ext.relay_headers as rh
from run_agent import AIAgent
from agent.subagents import spawn as dt
from tools import delegate_tool_fork as fork
from tests.tools.test_delegate_tool_fork_mode import _make_parent, _patches

pytestmark = pytest.mark.usefixtures("no_endpoint_probes")  # AIAgent init probes its lane-door base_url (t_cb24c786)

_FACE = "http://127.0.0.1:18821/face/claude-elr/anthropic"
_PIN = "http://127.0.0.1:18821/pin/sub-vps-6/anthropic"


def _elr_parent():
    parent = _make_parent()
    parent.provider = "claude-elr"
    parent.base_url = _FACE
    parent._anthropic_base_url = _FACE
    parent.last_served_by = "credit:sub-vps-6"
    parent._session_messages = [{"role": "assistant", "content": "parent context"}]
    return parent


def _elr_runtime(*a, **kw):
    return {"provider": "claude-elr", "api_mode": "anthropic_messages", "api_key": "test-key", "base_url": _FACE}


def _durable_elr_fork_record(monkeypatch):
    """A real claude-elr fork child (built by the real build_fork_runtime), persisted as restart recovery does."""
    from gateway.session_context import restore_session_vars, set_session_vars
    parent = _elr_parent()
    monkeypatch.setattr(fork, "fork_eligible", lambda *a: (True, ""))
    monkeypatch.setattr("agent.subagents.spawn._resolve_child_runtime",
                        lambda *a, **kw: {**_elr_runtime(), "model": parent.model, "command": None, "args": []})
    with ExitStack() as stack:
        _patches(stack)
        stack.enter_context(patch("agent.subagents.config._load_config", return_value={"model": "w", "fallback_providers": []}))
        child = dt._build_child_agent(task_index=0, goal="verify", context=None, toolsets=None, model=None,
                                      max_iterations=4, task_count=1, parent_agent=parent,
                                      inherit_mode="fork", inherit_parent_route=True)
    assert child.base_url == _PIN   # the live child dials the parent's key (hard pin, unchanged)
    tokens = set_session_vars(platform="discord", source="gateway", chat_id="synthetic",
                              session_key="agent:main:discord:group:synthetic", session_id=parent.session_id)
    try:
        record, _ = dt._build_durable_background_spec(
            task_list=[{"goal": "verify", "inherit_mode": "fork"}], shared_context=None, top_role="leaf",
            inherit_context=True, cfg={"model": "wrong-worker-default", "fallback_providers": []},
            creds={"model": None, "provider": None, "base_url": None, "api_mode": None},
            parent_agent=parent, children=[child], session_key="agent:main:discord:group:synthetic",
            parent_session_id=parent.session_id, origin_ui_session_id="", max_iterations=4)
    finally:
        restore_session_vars(tokens)
        parent.close()
    monkeypatch.undo()
    return json.loads(json.dumps(record))


def test_elr_fork_child_persists_the_face_not_the_pin(monkeypatch):
    restored = _durable_elr_fork_record(monkeypatch)
    assert restored["source"]["tasks"][0]["parent_route"]["base_url"] == _FACE


def test_elr_fork_child_rebuilt_after_a_restart_is_refused_as_seat_known(monkeypatch, caplog):
    """Same outcome as every other lane (PR 837): refused at build, no request, not a raised URL compare."""
    from tools.delegate_detached import build_parent_and_runner
    restored = _durable_elr_fork_record(monkeypatch)
    requests = []
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs_for_provider", _elr_runtime)
    with ExitStack() as stack, caplog.at_level(logging.INFO, logger="agent.subagents.spawn"):
        _patches(stack)
        stack.enter_context(patch.object(AIAgent, "_anthropic_messages_create",
                                         lambda self, kwargs, **kw: requests.append(kwargs)))
        recovered, _, rebuilt = build_parent_and_runner(restored, None, {"model": "new-worker-default"},
                                                        resolve_default=_elr_runtime, resolve_for_provider=_elr_runtime)
        try:
            data = recovered()
        finally:
            rebuilt.close()
    assert requests == []
    assert "boomerang.fork_ineligible reason=seat_known" in caplog.text, caplog.text[-2000:]
    assert "routing-unavailable" not in json.dumps(data), data
    assert "seat is unknown" in json.dumps(data) and "lane=claude-elr reason=seat_known" in json.dumps(data), data


@pytest.mark.parametrize("name,lane", [
    ("claude-apx-0", "apx"), ("claude-apx-16", "apx"), ("claude-apx-10", "apx"),
    ("claude-apx-00", ""), ("claude-apx-016", ""), ("claude-apx-", ""), ("claude-apx-1a", ""),
])
def test_apx_lane_name_has_no_leading_zero(name, lane):
    assert rh.fork_seat_lane(name) == lane


def test_apx_00_records_no_seat():
    from types import SimpleNamespace
    agent = SimpleNamespace(provider="claude-apx-00", base_url="http://127.0.0.1:18801/anthropic",
                            last_served_by=None, last_served_at=None)
    rh.note_main_turn_served_by(agent, "claude-apx-00", {})
    assert agent.last_served_by is None
