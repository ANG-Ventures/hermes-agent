"""Fork canary K09: who a kanban worker is on the board, and how its run ends.

* A card pinned to one provider refuses a mid-turn failover; the failed run must then exit 75 (requeue), not 1
  (a counted task failure). Both one-shot drivers (``-Q`` and ``-q``) decide that through
  ``kanban_worker_route.apply_pin_refusal_to_result``.
* A process that only CLAIMS an operator profile through its environment is stored as ``unverified:<name>``
  by the triage specifier (``kanban_specify._profile_author``).

``oneshot._run_agent`` and the dashboard's ``add_comment`` have executing tests of their own
(``test_oneshot_chat_identity.py``, ``test_kanban_comment_provenance_api.py``).

RED: drop the ``apply_pin_refusal_to_result`` call in ``_run_quiet_single_query`` or in
``_run_single_query_mode``, or return the raw profile name from ``kanban_specify._profile_author``.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import cli
from hermes_cli import kanban_db as kb

REQUEUE, COUNTED_FAILURE = 75, 1


def _one_shot_exit_code(monkeypatch, *, quiet: bool, pin_refused: bool) -> int:
    """Exit code of the real one-shot driver for a worker whose provider failed in a retryable, unclassed way."""
    result = {"failed": True, "failure_reason": "unknown", "failure_retryable": True, "error": "connection reset"}
    agent = SimpleNamespace(run_conversation=lambda **_kw: dict(result), session_id="s1")
    if pin_refused:  # what kanban_worker_route.refuse_runtime_failover leaves on the agent
        agent._kanban_pin_refused_failover = {"provider": "openai-codex", "to_provider": "claude-bpr"}
    worker = SimpleNamespace(
        agent=agent, session_id="s1", model="m", conversation_history=[],
        console=SimpleNamespace(print=lambda *a, **k: None),
        _active_agent_route_signature="sig", _last_turn_result=dict(result),
        _claim_active_session=lambda *a, **k: True,
        _ensure_runtime_credentials=lambda: True,
        _resolve_turn_agent_config=lambda _q: {"signature": "sig", "model": "m", "runtime": {}},
        _init_agent=lambda **_kw: True,
        _show_security_advisories=lambda: None,
        _print_exit_summary=lambda **_kw: None,
        chat=lambda *a, **k: "",
    )
    worker.start_preloaded_skills = cli.HermesCLI.start_preloaded_skills.__get__(worker)
    monkeypatch.setattr(cli, "_finalize_single_query", lambda _c: None)
    with pytest.raises(SystemExit) as exit_:
        cli._run_single_query_mode(worker, "work the card", None, quiet, True)
    return exit_.value.code


@pytest.mark.parametrize("quiet", [True, False], ids=["-Q", "-q"])
def test_pinned_worker_that_refused_failover_is_requeued_not_failed(monkeypatch, quiet):
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_abc123")
    monkeypatch.delenv("HERMES_KANBAN_GOAL_MODE", raising=False)
    assert _one_shot_exit_code(monkeypatch, quiet=quiet, pin_refused=True) == REQUEUE
    # Control: the same failure without a refused failover is a counted failure.
    assert _one_shot_exit_code(monkeypatch, quiet=quiet, pin_refused=False) == COUNTED_FAILURE


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    home = tmp_path / ".hermes"
    home.mkdir()
    for key in [k for k in os.environ if k.startswith(("HERMES_KANBAN", "HERMES_PROFILE"))]:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    plugin = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("fork_canary_kanban_plugin_api", plugin)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router)
    return TestClient(app)


@pytest.mark.parametrize("profile,stored", [("apollo", "unverified:apollo"), ("coder", "coder")])
def test_specifier_does_not_sign_as_an_operator_it_cannot_prove(dashboard, monkeypatch, profile, stored):
    reply = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content='{"title": "A clear title", "body": "A clear body"}'))])
    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda **_kw: reply)
    monkeypatch.setenv("HERMES_PROFILE", profile)
    with kb.connect_closing(board="default") as conn:
        card = kb.create_task(conn, title="rough idea", triage=True)

    answer = dashboard.post(f"/tasks/{card}/specify?board=default", json={})

    assert answer.json()["ok"] is True, answer.text
    with kb.connect_closing(board="default") as conn:
        assert [c.author for c in kb.list_comments(conn, card)] == [stored]
