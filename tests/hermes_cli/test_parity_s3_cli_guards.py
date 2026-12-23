"""Fork behaviour of the classic CLI and the gateway service client that parity slice 3 re-applied by hand and
that no test named (the lanes' NO-GUARD lists, ledger-20261222-s3 lanes 03, 10, 11 and 39)."""
import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("held_by_parent", [True, False])
def test_the_route_baseline_follows_a_compression_child(held_by_parent):
    """A turn that compressed ends on a child id. Left keyed to the parent, the next ``/model`` rebuild drops the
    baseline and the served model is never told that the route changed."""
    from hermes_cli.cli_abandoned_turn import adopt_turn_state

    known = object()
    cli = SimpleNamespace(session_id="parent", conversation_history=[], _pending_title=None,
                          _write_terminal_breadcrumb=lambda: None,
                          _route_known_held=("parent" if held_by_parent else "another", known))
    adopt_turn_state(cli, SimpleNamespace(result=None), SimpleNamespace(session_id="child"))
    assert cli.session_id == "child"
    assert cli._route_known_held == (("child", known) if held_by_parent else ("another", known))


def test_the_usage_file_reports_the_tier_the_provider_served(tmp_path):
    from hermes_cli.oneshot import _write_usage_file

    out = tmp_path / "usage.json"
    _write_usage_file(str(out), {"service_tier": "priority", "service_tier_served": "default",
                                 "served_model": "gpt-6-sol"})
    report = json.loads(out.read_text(encoding="utf-8"))
    assert (report["service_tier"], report["service_tier_served"]) == ("priority", "default")
    assert report["served_model"] == "gpt-6-sol"


@pytest.mark.parametrize("domain, verb", [("gui/501", "launchd_install"), ("system", "launchd_start")])
def test_an_operator_owned_launch_daemon_is_never_written(monkeypatch, tmp_path, domain, verb):
    from hermes_cli import gateway, gateway_launchd

    plist = tmp_path / "ai.hermes.gateway.plist"
    monkeypatch.setattr(gateway, "get_launchd_label", lambda: "ai.hermes.gateway")
    monkeypatch.setattr(gateway, "get_launchd_plist_path", lambda: plist)
    monkeypatch.setattr(gateway, "_launchd_domain", lambda: domain)
    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "is_file", lambda self, **k: (
        True if str(self) == "/Library/LaunchDaemons/ai.hermes.gateway.plist" else real_is_file(self, **k)))
    monkeypatch.setattr(gateway_launchd.subprocess, "run", lambda *a, **k: pytest.fail(f"ran {a}"))
    with pytest.raises(SystemExit, match="operator-owned daemon"):
        getattr(gateway_launchd, verb)()
    assert not plist.exists()


def test_the_migration_preflight_does_not_log_a_siblings_missing_token_as_an_error(tmp_path, monkeypatch, caplog):
    from hermes_cli.gateway_migrate import _multiplex_read_mode, _profile_gateway_config

    for name in ("DISCORD_BOT_TOKEN", "TELEGRAM_BOT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "config.yaml").write_text("platforms:\n  discord:\n    enabled: true\n", encoding="utf-8")
    with caplog.at_level(logging.DEBUG), _multiplex_read_mode():
        _profile_gateway_config(tmp_path)
    missing = [r for r in caplog.records if "TOKEN MISSING" in r.getMessage()]
    assert missing, "premise: the read notices the missing token"
    assert {r.levelno for r in missing} == {logging.DEBUG}


@pytest.mark.parametrize("typed, primary, supported, accepted", [
    ("persistent", {"provider": "openai-codex"}, True, True),
    ("persistent", {"provider": "openai-codex"}, False, False),
    ("persistent", None, True, False),  # the primary route resolves only through a fallback
    ("persistent --global", {"provider": "openai-codex"}, True, False),  # session only, never saved
])
def test_cli_reasoning_persistent_is_a_session_mode_on_the_primary_route(
        monkeypatch, typed, primary, supported, accepted):
    from agent import persistent_reasoning
    from hermes_cli import cli_commands_mixin as mixin

    monkeypatch.setattr(persistent_reasoning, "selection_verdict",
                        lambda *a, **k: SimpleNamespace(supported=supported, reason="r"))
    monkeypatch.setattr(mixin, "_cp", lambda *a: None)
    monkeypatch.setattr(mixin, "_save", lambda *a, **k: pytest.fail(f"saved {a}"))
    before = {"enabled": True, "effort": "high"}
    stub = SimpleNamespace(provider="openai-codex", model="gpt-6.3-astra", base_url=None, api_mode="codex_responses",
                           agent=None, reasoning_config=before,
                           _resolve_primary_runtime_readonly=lambda: primary)
    mixin.CLICommandsMixin._handle_reasoning_command(stub, f"/reasoning {typed}")
    assert persistent_reasoning.is_persistent_config(stub.reasoning_config) is accepted
    assert accepted or stub.reasoning_config is before


def test_a_denied_repeat_call_counts_as_a_detected_loop(monkeypatch):
    """``deny`` is the fork's guardrail verdict (lane 03): the harness refused the call, as ``block`` does."""
    from hermes_cli.observability import shared_metrics_harness as harness

    recorded = []
    monkeypatch.setattr(harness, "_active", lambda _agent: True)
    monkeypatch.setattr(harness, "_record_guard", lambda _agent, signal, detector: recorded.append((signal, detector)))
    code, detector = next(iter(harness._GUARD_DETECTORS.items()))
    harness.record_guardrail_decision(object(), "deny", code)
    assert recorded == [("loop_detected", detector)]


def test_a_reworded_objective_keeps_its_progress_although_the_edit_was_a_save():
    """The fork counts saves in ``revision`` (lane 39), so the edit moves it along with the goal text."""
    from hermes_cli.goals.progress import objective_changed_only

    before = {"goal": "ship it", "edited_round_key": None, "revision": 3, "status": "active", "turns_used": 2}
    reworded = {**before, "goal": "ship the notes", "edited_round_key": "r1", "revision": 4}
    assert objective_changed_only(before, reworded)
    assert not objective_changed_only(before, {**reworded, "turns_used": 3})


def test_service_status_answers_before_the_worker_grant_is_claimed():
    """The dispatcher's grant is single-use: a read-only probe run first must not bind it to its own pid (lane 10)."""
    probe = "\n".join([
        "import sys, types",
        "ctx = types.ModuleType('agent.delegation_context')",
        "ctx.claim_kanban_worker_authority = lambda: print('CLAIMED')",
        "sys.modules['agent.delegation_context'] = ctx",
        "import hermes_cli.gateway_runtime_cli as rc",
        "def answer(_args): print('ANSWERED'); raise SystemExit(0)",
        "rc.cmd_gateway_service_status = answer",
        "sys.argv = ['hermes', 'gateway', 'service-status', '--json']",
        "import hermes_cli.main",
    ])
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, encoding="utf-8",
                          cwd=Path(__file__).resolve().parents[2], timeout=60, check=False)
    assert done.stdout.split() == ["ANSWERED"], done.stderr[-800:]
