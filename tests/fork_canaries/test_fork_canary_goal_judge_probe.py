"""Fork canary: the goal-judge stage trace still sees every stage of a judged goal (audit S06).

Surface: ``plans/goal-judge-fallback/stage_probe.py::pytest_sessionstart``, the diagnostic plugin that says where
a slow or failed judge call spent its time. It hooks ``goal_judge_chain`` by name (``run_attempt``, ``_stop``, the
``-m hermes_cli.goal_judge_chain`` child), so a merge that renames or drops one of those leaves an empty trace.
The chain itself is held by ``tests/hermes_cli/test_goal_judge_fallback.py``.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from http.server import ThreadingHTTPServer
from pathlib import Path

import agent.deadline
from tests.hermes_cli.test_goal_judge_fallback import configure, endpoint  # noqa: F401 -- ``endpoint`` is a fixture
from hermes_cli import goal_judge_chain, goals

_PROBE = Path(__file__).resolve().parents[2] / "plans" / "goal-judge-fallback" / "stage_probe.py"


def test_a_judged_goal_leaves_a_complete_stage_trace(tmp_path, monkeypatch, endpoint):  # noqa: F811
    """RED-PROVABLE: in ``pytest_sessionstart`` drop ``chain.run_attempt = attempt``, ``chain._stop = stop`` or
    the ``TracedPopen`` child swap: that stage is missing from the trace."""
    url, calls, replies = endpoint
    replies["primary"] = '{"verdict":"done","reason":"evidence"}'
    home, trace = tmp_path / "home", tmp_path / "trace.jsonl"
    configure(home, url)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("JUDGE_STAGE_TRACE", str(trace))
    # The plugin patches these in place for a whole pytest session; have monkeypatch put them back.
    for owner, name in ((subprocess, "Popen"), (goal_judge_chain, "_stop"), (goal_judge_chain, "run_attempt"),
                        (agent.deadline, "kill_process_tree"), (ThreadingHTTPServer, "finish_request")):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    spec = importlib.util.spec_from_file_location("canary_stage_probe", _PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    probe.pytest_sessionstart(None)

    verdict = goals.judge_goal("verify", "evidence")

    assert verdict[0] == "done" and calls == ["primary"], verdict
    rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    stages = {row["stage"] for row in rows}
    assert {"attempt_begin", "attempt_result"} <= stages, "run_attempt is not traced"
    assert {"spawn_begin", "spawn_end", "child_start", "auxiliary_import_end", "child_result_written"} <= stages, \
        "the judge child is not traced"
    assert "http_arrival" in stages
    assert "reap_return" in stages, "_stop is not traced"
    assert [r["category"] for r in rows if r["stage"] == "attempt_result"] == ["ok"]
