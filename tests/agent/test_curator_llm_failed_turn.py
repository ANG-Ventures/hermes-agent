"""Curator review fork: a ``failed: True`` run_conversation result is an LLM-pass error (t_8b5d483e).

Dec 15 run 20261215-202643: the review provider was exhausted after 3 attempts, run_conversation
returned the failure copy in ``final_response`` with ``failed: True``, and the curator wrote it as
successful prose (``llm_error: null``, metric outcome ``success``). The discriminator is the
structured ``failed`` flag only; final_response text is never matched.
"""

from __future__ import annotations

import importlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest


@pytest.fixture
def curator(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    (home / "skills").mkdir(parents=True)
    (home / "logs").mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    import hermes_constants
    importlib.reload(hermes_constants)
    from agent import curator as mod
    importlib.reload(mod)
    cfg = {"model": {"provider": "custom:gateway", "default": "gateway"}}
    monkeypatch.setattr("hermes_cli.config.load_config", lambda: cfg)
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", lambda: cfg)
    monkeypatch.setattr(
        "hermes_cli.runtime_provider.resolve_runtime_provider",
        lambda **_kw: {"provider": "custom", "api_key": "k", "base_url": "https://gateway.invalid/v1",
                       "api_mode": "chat_completions"},
    )
    return mod


def _stub(monkeypatch, result):
    calls = []

    class _StubAgent:
        def __init__(self, **_kw):
            self._session_messages = []

        def run_conversation(self, **_kw):
            calls.append(1)
            return result

        def close(self):
            pass

    monkeypatch.setattr("run_agent.AIAgent", _StubAgent)
    return calls


def _exhausted_result():
    """The real terminal shape from agent/turn_recovery.py for retries exhausted (Dec 15 run)."""
    from agent.turn_failure_copy import exhausted_copy
    from agent.turn_recovery import _failed_turn_result

    summary = "HTTP 503: relay unavailable"
    final = exhausted_copy("server_error", label="Claude ALR", attempts=3, summary=summary)
    res = _failed_turn_result(final, [], 3, summary)
    res.update(failure_reason="server_error", failure_retryable=True)
    return res


@pytest.mark.parametrize("make_result, error, summary", [
    (_exhausted_result, "server_error: HTTP 503: relay unavailable",
     "error: API call failed (server_error): HTTP 503: relay unavailable"),
    # Reason already leads the error text: not prefixed twice.
    (lambda: {"final_response": "blocked", "completed": False, "failed": True,
              "error": "content_policy_blocked: flagged", "failure_reason": "content_policy_blocked"},
     "content_policy_blocked: flagged", "error: API call failed (content_policy_blocked): flagged"),
])
def test_failed_turn_is_recorded_as_error_in_meta_report_and_metric(curator, monkeypatch, make_result, error, summary):
    res = make_result()
    calls = _stub(monkeypatch, res)

    meta = curator._run_llm_review("review prompt")

    assert calls == [1], "no retry: exactly one run_conversation"
    assert meta["error"] == error
    assert meta["summary"] == summary
    assert meta["final"] == res["final_response"].strip()  # what came back is still kept for the report

    run_dir = curator._write_run_report(
        started_at=datetime.now(timezone.utc), elapsed_seconds=9.43,
        auto_counts={"checked": 0, "marked_stale": 0, "archived": 0, "reactivated": 0},
        auto_summary="no changes", before_report=[], before_names=set(), after_report=[], llm_meta=meta,
    )
    payload = json.loads((run_dir / "run.json").read_text())
    assert payload["llm_error"] == meta["error"]
    assert "LLM pass error" in (run_dir / "REPORT.md").read_text()

    recorded = {}
    monkeypatch.setattr("hermes_cli.observability.shared_metrics_loop.record_curator_run",
                        lambda **kw: recorded.update(kw))
    curator._record_run_metric("auto", False, {}, [], [], meta, None)
    assert recorded["outcome"] == "failed"


@pytest.mark.parametrize("result, summary", [
    ({"final_response": "", "completed": True}, "no change"),  # normal no-change pass
    ({"final_response": "no change", "completed": True}, "no change"),
    # A model's prose refusal is a completed turn, not a failure.
    ({"final_response": "I won't archive these skills.", "completed": True}, "I won't archive these skills."),
    # Failure-looking prose without the structured flag is NOT an error: no text matcher.
    ({"final_response": "Claude ALR didn't answer after 3 attempts", "completed": True},
     "Claude ALR didn't answer after 3 attempts"),
    # Truthy but not ``True`` is not the contract.
    ({"final_response": "ok", "failed": "yes"}, "ok"),
])
def test_non_failed_results_stay_successful(curator, monkeypatch, result, summary):
    calls = _stub(monkeypatch, result)
    meta = curator._run_llm_review("p")
    assert calls == [1]
    assert meta["error"] is None
    assert meta["summary"] == summary

    recorded = {}
    monkeypatch.setattr("hermes_cli.observability.shared_metrics_loop.record_curator_run",
                        lambda **kw: recorded.update(kw))
    curator._record_run_metric("auto", False, {}, [], [], meta, None)
    assert recorded["outcome"] == "success"


# hermes-home scripts/curator-health-guard.py pages when `hermes curator status` carries one of its
# ERROR_TELLS; "api call failed" is the one the failed-turn summary emits on purpose.
GUARD_TELL = "api call failed"


def _status_text(curator, capsys, llm_summary):
    from hermes_cli.curator import _print_curator_config

    curator.save_state({**curator.load_state(), "last_run_summary": f"auto: no changes; llm: {llm_summary}"})
    capsys.readouterr()
    _print_curator_config(curator)
    return capsys.readouterr().out


def test_failed_turn_status_carries_the_health_guard_tell(curator, monkeypatch, capsys):
    _stub(monkeypatch, _exhausted_result())
    meta = curator._run_llm_review("p")
    assert GUARD_TELL in _status_text(curator, capsys, meta["summary"]).lower()


def test_successful_turn_status_has_no_health_guard_tell(curator, monkeypatch, capsys):
    _stub(monkeypatch, {"final_response": "Merged 2 skills into an umbrella.", "completed": True})
    meta = curator._run_llm_review("p")
    assert GUARD_TELL not in _status_text(curator, capsys, meta["summary"]).lower()


def test_long_multiline_diagnostic_is_bounded_in_summary_and_kept_in_error(curator, monkeypatch, capsys):
    detail = ("HTTP 503: {\"error\": {\"message\": \"upstream\n\x1b[2J\x1b]0;pwned\x07\rdown\t" + "x" * 5000
              + "\x00\x9b\"}}")
    _stub(monkeypatch, {"final_response": "", "completed": False, "failed": True, "error": detail,
                        "failure_reason": "server_error"})
    meta = curator._run_llm_review("p")
    assert meta["error"] == f"server_error: {detail}"  # full diagnostic kept for llm_error
    summary = meta["summary"]
    assert summary.startswith("error: API call failed (server_error): HTTP 503:")
    assert len(summary) <= 240 and summary.endswith("…")
    assert summary.isprintable() and "\x1b" not in summary and "pwned" not in summary
    out = _status_text(curator, capsys, summary)
    assert len([ln for ln in out.splitlines() if "API call failed" in ln]) == 1
    assert GUARD_TELL in out.lower()
