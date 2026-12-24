"""A gateway keeps running the code it booted from after its checkout moves under it (t_a9b48c67).

A real ``gateway.run`` boots from a scratch copy of this tree, the copy is then moved to a new
commit that touches every first-party file, and five turns run (one plain, four calling a tool).
The gateway process logs each file of the tree it executes. With the boot preload none is first
executed after the move; with ``HERMES_GATEWAY_BOOT_PRELOAD=0`` some are, which proves both the
switch and that this test can see the fault (2026-12-21: 5 h 50 min of refused kanban claims).
"""

from __future__ import annotations

import json
import secrets
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.e2e.core.parity._drive_gateway import (
    TURN_TIMEOUT, _append_env, _await_own_api_server, _free_loopback_port, _http, _log_tail, _spawn, _stop)
from tests.e2e.core.parity._helpers import build_parity_home, kill_tagged
from tests.e2e.environ_snapshot import environ_snapshot
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall

REPO_ROOT = Path(__file__).resolve().parents[2]
# Nothing a gateway imports or reads; leaving them out keeps the copy small.
SKIP = {"tests", "website", "apps", "docs", "node_modules", "ui-tui", "infographic", "nix", "docker"}

TURNS = [
    ("plain", None),
    ("terminal", {"command": "echo hi"}),
    ("read_file", {"path": "/etc/hostname"}),
    ("execute_code", {"code": "print(1)"}),
    ("delegate_task", {"goal": "say ok"}),
]

# importlib runs every module body through ``exec``, whatever name it is loaded under.
CHILD = """
import os, sys
tree, log = os.environ["PRELOAD_TREE"] + os.sep, open(os.environ["PRELOAD_LOG"], "a", buffering=1)
def hook(event, args):
    if event == "exec" and getattr(args[0], "co_name", "") == "<module>" and args[0].co_filename.startswith(tree):
        log.write(args[0].co_filename[len(tree):] + "\\n")
sys.addaudithook(hook)
sys.path.insert(0, tree)
import gateway.run
sys.argv = ["gateway.run"]
gateway.run.main()
"""

pytestmark = [
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process-tree cleanup uses /proc"),
    pytest.mark.live_system_guard_bypass,
    pytest.mark.slow_test(180, reason="a tree copy, two commits of it, a gateway boot and five turns: about 41 s on a "
                          "32-thread pool host, past 60 s on both 4-vCPU canary runs of the 2026-12-23 sync"),
]


def _git(tree: Path, *args: str) -> None:
    # Without GIT_*: an inherited GIT_DIR/GIT_INDEX_FILE (a git hook) would aim this at the real repo.
    env = {k: v for k, v in environ_snapshot().items() if not k.startswith("GIT_")}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-c", "core.hooksPath=/dev/null", *args],
        cwd=tree, env=env, check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=120)


def _copy_tree(tree: Path) -> None:
    def ignore(directory: str, names: list[str]) -> set[str]:
        top = Path(directory) == REPO_ROOT
        return {n for n in names if n == "__pycache__" or n == "node_modules"
                or (top and (n in SKIP or (n.startswith(".") and n != ".env.example") or "venv" in n))}

    shutil.copytree(REPO_ROOT, tree, ignore=ignore, symlinks=True)
    _git(tree, "init", "-q")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-qm", "boot")


def _move_checkout(tree: Path) -> None:
    for path in tree.rglob("*.py"):
        if path.is_file() and not path.is_symlink():
            with path.open("a", encoding="utf-8") as fh:
                fh.write("\n# moved\n")
    _git(tree, "commit", "-qam", "moved")


def _respond(record: dict) -> Text | ToolCall:
    messages = record["body"]["messages"]
    if messages[-1]["role"] == "user" and "CALL " in str(messages[-1]["content"]):
        name = str(messages[-1]["content"]).split("CALL ", 1)[1].split()[0]
        return ToolCall(name, dict(TURNS)[name])
    return Text("ok")


def _first_executed_after_move(tmp_path: Path, env: dict[str, str]) -> set[str]:
    tree, log = tmp_path / "tree", tmp_path / "executed.log"
    _copy_tree(tree)
    child = tmp_path / "child.py"
    child.write_text(CHILD, encoding="utf-8")
    with FakeLLMServer(_respond) as srv:
        ph = build_parity_home(tmp_path, srv.base_url, grandchild=False)
        ph.pin_terminal_cwd()
        port, key = _free_loopback_port(), secrets.token_hex(32)
        _append_env(ph, {"API_SERVER_ENABLED": "true", "API_SERVER_KEY": key,
                         "API_SERVER_HOST": "127.0.0.1", "API_SERVER_PORT": str(port)})
        proc = _spawn(ph, [sys.executable, str(child)], "gateway.stderr.log",
                      {"PYTHONPATH": str(tree), "PRELOAD_TREE": str(tree), "PRELOAD_LOG": str(log), **env})
        try:
            base = f"http://127.0.0.1:{port}"
            assert _await_own_api_server(proc, base, key), "lost the port race"
            before = log.read_text(encoding="utf-8").splitlines()
            _move_checkout(tree)
            for name, args in TURNS:
                prompt = "hello" if args is None else f"CALL {name} now"
                status, raw = _http(
                    "POST", f"{base}/v1/chat/completions", key=key, timeout=TURN_TIMEOUT,
                    body={"model": "hermes-agent", "messages": [{"role": "user", "content": prompt}]})
                assert status == 200, f"{name}: {status} {raw[-1000:]}\n{_log_tail(proc)}"
            after = log.read_text(encoding="utf-8").splitlines()[len(before):]
            ran = {c["function"]["name"] for r in srv.main_requests() for m in r["messages"]
                   for c in m.get("tool_calls") or []}
            assert ran == {name for name, args in TURNS if args is not None}
        finally:
            _stop(ph, proc)
            kill_tagged(ph)
    return set(after) - set(before)


def test_no_first_party_file_is_first_executed_after_the_checkout_moves(tmp_path: Path) -> None:
    assert _first_executed_after_move(tmp_path, {}) == set()


def test_with_the_preload_off_the_same_turns_execute_files_from_the_moved_checkout(tmp_path: Path) -> None:
    assert _first_executed_after_move(tmp_path, {"HERMES_GATEWAY_BOOT_PRELOAD": "0"})
