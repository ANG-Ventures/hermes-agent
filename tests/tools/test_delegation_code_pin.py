"""A delegation unit runs on one commit when the runtime checkout moves under it (t_1f47915f).

2026-12-24: a unit started 11 s before the checkout fast-forwarded. It held the old ``agent.interrupt_control``, then
lazily read the new ``agent.conversation_loop``, and all six children died on the same ImportError.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent.completion_notices.rendering import format_process_notification
from gateway.boot_preload import PRELOAD_PACKAGES
from tests.integration.test_boomerang_parent_routing_http import endpoints
from tools import delegate_detached as dd

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVER = Path(__file__).parent / "fixtures" / "delegation_unit_checkout_move.py"


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module")
def commits(tmp_path_factory):
    """A scratch checkout on commit A; branch ``after`` is B, which adds a symbol and a lazy import of it."""
    tree = tmp_path_factory.mktemp("checkout") / "tree"
    tree.mkdir()
    skip = shutil.ignore_patterns("__pycache__", "node_modules")
    for path in REPO_ROOT.iterdir():
        if path.name in PRELOAD_PACKAGES:
            shutil.copytree(path, tree / path.name, ignore=skip, symlinks=True)
        elif path.is_file() and path.suffix in (".py", ".toml", ".lock", ".json"):
            shutil.copy2(path, tree / path.name)
    _git(tree, "init", "-q", "-b", "main")
    _git(tree, "add", "-A", "-f")
    _git(tree, "commit", "-qm", "A")
    _git(tree, "checkout", "-qb", "after")
    control, loop = tree / "agent/interrupt_control.py", tree / "agent/conversation_loop.py"
    control.write_text(control.read_text() + "\n\ndef added_in_b():\n    return None\n")
    text, site = loop.read_text(), "    from agent.interrupt_control import "
    assert site in text
    loop.write_text(text.replace(site, "    from agent.interrupt_control import added_in_b\n" + site))
    _git(tree, "commit", "-qam", "B")
    return tree, _git(tree, "rev-parse", "main"), _git(tree, "rev-parse", "after")


def _run_unit(commits, tmp_path, when):
    tree, before, _after = commits
    _git(tree, "checkout", "-q", "-B", "main", before)
    for name in ("interrupt_control.py", "conversation_loop.py"):  # that reset is not the move under test
        os.utime(tree / "agent" / name, (1, 1))
    home = tmp_path / "home" / ".hermes"
    home.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_TEST_ISOLATION="1", HOME=str(home.parent))
    with endpoints("ANSWER") as (base, trace):
        (home / "config.yaml").write_text(
            "model:\n  provider: custom:selected\n  default: m\ncustom_providers:\n- name: selected\n"
            f"  base_url: {base}/cross-vendor/v1\n  api_key: k\n  api_mode: chat_completions\n"
            "  models:\n    m:\n      context_length: 256000\n")
        proc = subprocess.run([sys.executable, "-P", str(DRIVER), str(tree), str(home), base, when],
                              env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=200)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    return json.loads((home / "out.json").read_text()), len(trace)


def test_a_checkout_move_under_a_running_unit_does_not_reach_its_children(commits, tmp_path):
    out, model_calls = _run_unit(commits, tmp_path, "running")
    assert [(r["status"], r["summary"]) for r in out["results"]] == [("completed", "ANSWER")] * 3, out
    assert model_calls == 3


def test_a_checkout_move_while_the_unit_starts_stops_it_once_naming_both_commits(commits, tmp_path):
    out, model_calls = _run_unit(commits, tmp_path, "before")
    assert out["results"] == [] and model_calls == 0, out
    assert commits[1][:11] in out["error"] and commits[2][:11] in out["error"]
    assert "\n" not in out["error"]


def test_the_detached_child_reports_the_move_as_its_one_result(tmp_path):
    assert dd._child_main(tmp_path, code_moved="moved from A to B") == 0
    result = json.loads((tmp_path / "result.json").read_text())
    assert result["status"] == "error" and result["error"] == "moved from A to B" and "results" not in result


ERROR = "cannot import name 'export_intervention' from 'agent.interrupt_control'"


def _notice(*results):
    return format_process_notification({
        "type": "async_delegation", "delegation_id": "d", "is_batch": True, "status": "error",
        "goals": [f"goal {i}" for i in range(len(results))],
        "results": [{"task_index": i, "status": "error", "summary": None, "error": ERROR, "duration_seconds": 1.2, **r}
                    for i, r in enumerate(results)]})


def test_children_that_all_died_at_once_on_one_error_are_one_line():
    text = _notice({}, {}, {"duration_seconds": 9.9})
    assert text.count(ERROR) == 1 and "ALL 3 SUBAGENTS FAILED within 9.9s" in text
    assert "no summary" not in text and "TASK 1/3" not in text


@pytest.mark.parametrize("odd", [
    {"status": "completed", "summary": "done", "error": None}, {"error": "another error"}, {"duration_seconds": 10.0},
    {"summary": "partial work"}, {"status": "interrupted"}])
def test_any_other_batch_keeps_a_block_per_child(odd):
    text = _notice({}, {}, odd)
    assert all(f"TASK {i}/3" in text for i in (1, 2, 3))
