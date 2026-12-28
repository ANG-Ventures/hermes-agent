"""A delegation unit runs on one commit when the runtime checkout moves under it (t_1f47915f).

2026-12-24: a unit started 11 s before the checkout fast-forwarded. It held the old ``agent.interrupt_control``, then
lazily read the new ``agent.conversation_loop``, and all six children died on the same ImportError.
A unit that sees the move while it loads starts again on the new code (t_aaa3b910).
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from agent.completion_notices.rendering import format_process_notification
from gateway.boot_preload import PRELOAD_PACKAGES
from tests.integration.test_boomerang_parent_routing_http import endpoints
from tools import delegate_detached as dd, delegation_code_pin

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVER = Path(__file__).parent / "fixtures" / "delegation_unit_checkout_move.py"
RESTARTS = pytest.mark.slow_test(400, reason="a real unit loads all first-party code two or three times")


def _git(tree: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module")
def commits(tmp_path_factory):
    """A scratch checkout on commit A. Branch ``after`` is B, which adds a symbol and a lazy import of it. Branches
    ``loop`` and ``gateway`` rewrite one module each, which then fails to import: no rewritten module is loaded.
    Branch ``symbol`` takes a function out of a module that still imports; the one that needs it, ``agent.tool_executor``, is untouched
    and only the preload imports it."""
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
    for branch, name in (("loop", "agent/conversation_loop.py"), ("gateway", "gateway/run.py")):
        _git(tree, "checkout", "-qb", branch, "main")
        with (tree / name).open("a") as module:
            module.write("\nfrom agent.interrupt_control import not_there\n")
        _git(tree, "commit", "-qam", branch)
    _git(tree, "checkout", "-qb", "symbol", "main")
    text, site = control.read_text(), "def cancellation_metadata("
    assert site in text
    control.write_text(text.replace(site, "def renamed_in_symbol("))
    _git(tree, "commit", "-qam", "symbol")
    return tree, _git(tree, "rev-parse", "main")


def _run_unit(commits, tmp_path, when, target="after", *, entry="unit"):
    tree, before = commits
    _git(tree, "checkout", "-q", "-B", "main", before)
    for name in ("agent/interrupt_control.py", "agent/conversation_loop.py", "gateway/run.py"):
        os.utime(tree / name, (1, 1))  # that reset is not the move under test
    home = tmp_path / "home" / ".hermes"
    home.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_TEST_ISOLATION="1", HOME=str(home.parent))
    if entry == "detached":
        env[dd.WORKER_BOOT_MARKER] = "1"
    with endpoints("ANSWER") as (base, trace):
        (home / "config.yaml").write_text(
            "model:\n  provider: custom:selected\n  default: m\ncustom_providers:\n- name: selected\n"
            f"  base_url: {base}/cross-vendor/v1\n  api_key: k\n  api_mode: chat_completions\n"
            "  models:\n    m:\n      context_length: 256000\n")
        proc = subprocess.run([sys.executable, "-P", str(DRIVER), str(tree), str(home), base, when, target, entry],
                              env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=400)
    assert proc.returncode == 0, proc.stdout[-3000:] + proc.stderr[-3000:]
    out = json.loads((home / "out.json").read_text())
    pids = (home / "starts").read_text().split()
    assert len(set(pids)) == 1, "the unit must keep its pid: its card and supervisor know it by that"
    assert out["env"] == [], "what a restart carries must not reach a child"
    return {**out, "starts": len(pids), "home": home}, len(trace)


def test_a_checkout_move_under_a_running_unit_does_not_reach_its_children(commits, tmp_path):
    out, model_calls = _run_unit(commits, tmp_path, "running")
    assert [(r["status"], r["summary"]) for r in out["results"]] == [("completed", "ANSWER")] * 3, out
    assert model_calls == 3


@RESTARTS
@pytest.mark.platforms("posix")
@pytest.mark.parametrize("entry", ["unit", "detached"])
def test_a_checkout_move_while_the_unit_starts_starts_it_again_on_the_new_code(commits, tmp_path, entry):
    out, model_calls = _run_unit(commits, tmp_path, "before", entry=entry)
    assert [(r["status"], r["summary"]) for r in out["results"]] == [("completed", "ANSWER")] * 3, out
    assert not out["error"] and model_calls == 3 and out["starts"] == 2, out
    if entry == "detached":
        assert len((out["home"] / "boots").read_text().splitlines()) == 2, "a restarted unit boots its dependencies too"


@RESTARTS
@pytest.mark.platforms("posix")
def test_a_checkout_that_moves_on_every_try_stops_the_unit_once(commits, tmp_path):
    out, model_calls = _run_unit(commits, tmp_path, "every")
    assert out["results"] == [] and model_calls == 0 and out["starts"] == 3, out
    tree, _ = commits
    assert f"from {_git(tree, 'rev-parse', 'HEAD~1')[:11]} to {_git(tree, 'rev-parse', 'HEAD')[:11]}" in out["error"]
    assert "on the last of 3 tries" in out["error"] and "\n" not in out["error"]


@RESTARTS
@pytest.mark.platforms("posix")
@pytest.mark.parametrize("target", ["loop", "gateway", "symbol"])
def test_a_move_to_a_commit_that_does_not_import_stops_the_unit_with_one_line(commits, tmp_path, target):
    out, model_calls = _run_unit(commits, tmp_path, "before", target)
    assert out["results"] == [] and model_calls == 0 and out["starts"] == 2, out
    tree, before = commits
    assert f"from {before[:11]} to {_git(tree, 'rev-parse', target)[:11]}" in out["error"]
    assert "did not load" in out["error"] and "ImportError" in out["error"] and "\n" not in out["error"]


def test_a_loader_that_dies_without_a_move_stops_the_unit_with_its_error(monkeypatch):
    def dies():
        raise ImportError("no such\nsymbol")

    monkeypatch.setattr(delegation_code_pin, "_load_all", dies)
    monkeypatch.setattr(delegation_code_pin, "_written_since", lambda since: None)
    line = delegation_code_pin.pin_code()
    assert "ImportError: no such symbol" in line and "moved" not in line


@pytest.mark.parametrize("number", [1, 2])
def test_a_module_that_does_not_import_stops_only_a_unit_that_started_again(monkeypatch, number):
    """Without a move the unit runs and only what needs that module fails, as before. After a move the first start's
    errors cannot tell which of these are old: the move may have caused them already there."""
    start = delegation_code_pin._Start(pid=os.getpid(), since=0.0, number=number, move="from A to B")
    monkeypatch.setenv(delegation_code_pin._RESTART_ENV, json.dumps(asdict(start)))
    monkeypatch.setattr(delegation_code_pin, "_load_all", lambda: {"agent.x": "ImportError"})
    monkeypatch.setattr(delegation_code_pin, "_written_since", lambda since: None)
    line = delegation_code_pin.pin_code()
    if number == 1:
        assert line is None
    else:
        assert "on try 2, after the Hermes checkout moved from A to B (agent.x: ImportError)" in line


STARTS_AGAIN = """
import os, sys, time
sys.path.insert(0, sys.argv[1])
from tools import delegation_code_pin as pin
print(pin.__file__, flush=True)
sys.orig_argv[1:] = ["-P", "-c", "import tools.delegation_code_pin as pin; print(pin.__file__)"]
pin._restart(pin._Start(pid=os.getpid(), since=time.time(), number=2), dict(os.environ))
"""


@pytest.mark.platforms("posix")
def test_a_unit_starts_again_on_its_own_checkout(tmp_path):
    """The dependency boot can take the checkout off PYTHONPATH (``activate_dependencies``, when the supervisor named
    a venv this interpreter is not in). The next start then found another checkout, here the one left on the path."""
    other = tmp_path / "other"
    for package in ("tools", "agent"):
        (other / package).mkdir(parents=True)
        (other / package / "__init__.py").write_text("")
    (other / "tools" / "delegation_code_pin.py").write_text("")
    env = {**os.environ, "HERMES_HOME": str(tmp_path / "home"), "PYTHONPATH": str(other)}
    out = subprocess.run([sys.executable, "-P", "-c", STARTS_AGAIN, str(REPO_ROOT)], env=env, cwd=tmp_path,
                         check=True, capture_output=True, text=True, timeout=50).stdout.splitlines()
    assert out == [str(REPO_ROOT / "tools" / "delegation_code_pin.py")] * 2


KANBAN_UNIT = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
import hermes_cli.main as cli
from tools import delegation_code_pin as pin, delegation_unit_worker as duw
again = pin._RESTART_ENV in os.environ
def show():
    print("START", os.environ["FROM_FILE"], os.environ["FROM_DOTENV"], flush=True)
    return {}
pin._load_all = show
pin._written_since = lambda since: None if again else "agent.x"
pin._name_move = lambda since, known_head="": ("from A to B", "B")
duw.main = lambda **_kw: 0
cli.main()
"""


@pytest.mark.platforms("posix")
def test_a_restarted_kanban_unit_applies_the_profile_env_files_to_the_environment_it_was_started_with(tmp_path):
    """Both kinds of env file, each with a line built from its own earlier value (Prism ae7ef6a631fc on #1889)."""
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "overlay.sh").write_text('export FROM_FILE="$FROM_FILE:file"\n')
    (home / ".env").write_text("FROM_DOTENV=${FROM_DOTENV}:dotenv\n")
    (home / "config.yaml").write_text(f"agent:\n  process_env_files: [{home / 'overlay.sh'}]\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_", "KANBAN_"))}
    env.update(HERMES_TEST_ISOLATION="1", HOME=str(tmp_path), HERMES_HOME=str(home), FROM_FILE="a", FROM_DOTENV="b")
    proc = subprocess.run([sys.executable, "-P", "-c", KANBAN_UNIT, str(REPO_ROOT), "delegation-unit"], env=env,
                          cwd=tmp_path, capture_output=True, text=True, timeout=100)
    starts = [line for line in proc.stdout.splitlines() if line.startswith("START")]
    assert starts == ["START a:file b:dotenv"] * 2, proc.stdout[-2000:] + proc.stderr[-2000:]


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("retries, restarts", [(0, 0), (1, 1)])
def test_a_unit_starts_again_only_as_often_as_allowed(monkeypatch, retries, restarts):
    """The exec is faked to fail, as a missing interpreter would: the unit then reports the move."""
    execs = []
    monkeypatch.setattr(delegation_code_pin, "MOVE_RETRIES", retries)
    monkeypatch.setattr(delegation_code_pin, "_load_all", dict)
    monkeypatch.setattr(delegation_code_pin, "_written_since", lambda since: "agent.x")
    monkeypatch.setattr(delegation_code_pin, "_name_move", lambda since, known_head="": ("from A to B", "B"))

    def execve(*args):
        execs.append(args)
        raise OSError("no such interpreter")

    monkeypatch.setattr(delegation_code_pin.os, "execve", execve)
    assert delegation_code_pin.pin_code() == (
        "Delegation unit stopped before any subagent started: the Hermes checkout moved from A to B while the unit "
        "was loading its code (agent.x was rewritten). Nothing ran; dispatch it again.")
    assert len(execs) == restarts and delegation_code_pin._RESTART_ENV not in os.environ


HANDS_OVER = """
import os, sys
from agent import shell_hook_spawner as spawner
if sys.argv[-1] != "again":
    os.environ[spawner.ENV] = f"{os.getpid()}:{sys.argv[1]}"
spawner.claim()
if sys.argv[-1] == "again":
    sys.exit(spawner._sock.sendall(b"alive"))
env = dict(os.environ)
assert spawner.ENV not in env
spawner.keep_for_exec(env)
os.execve(sys.executable, [*sys.orig_argv, "again"], env)
"""


@pytest.mark.platforms("posix")
def test_the_socket_to_the_hook_spawner_survives_the_restart():
    """A deprioritised worker starts its hook servers at normal priority through one inherited socket."""
    ours, theirs = socket.socketpair()
    with ours, theirs:
        subprocess.run([sys.executable, "-c", HANDS_OVER, str(theirs.fileno())], cwd=REPO_ROOT,
                       pass_fds=[theirs.fileno()], check=True, timeout=50)
        ours.settimeout(5)
        assert ours.recv(5) == b"alive"


def test_only_a_rewritten_module_counts_when_it_is_not_loaded(monkeypatch, tmp_path):
    (tmp_path / "agent").mkdir()
    for name in ("__init__.py", "broken.py"):
        (tmp_path / "agent" / name).write_text("")
        os.utime(tmp_path / "agent" / name, (100, 100))
    monkeypatch.setattr(delegation_code_pin, "_ROOT", tmp_path)
    assert delegation_code_pin._written_since(200) is None  # broken in the commit itself: no reason to stop
    assert delegation_code_pin._written_since(50) == "agent.broken"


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
