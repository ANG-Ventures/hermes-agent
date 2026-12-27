"""What a pool-host loop starts dies of memory before the loop does (t_541afab7)."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from terminal_backends import loop_oom_order

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.platforms("linux")

# A process that protects itself as the loop does, then starts one command by each route a model has.
LOOP = """
import json, pathlib, sys
from terminal_backends import loop_oom_order as order
read = "cat /proc/self/oom_score_adj"
adj = lambda: int(pathlib.Path("/proc/self/oom_score_adj").read_text())
if sys.argv[1] == "loop":
    order.protect_loop()
from terminal_backends.local import LocalEnvironment
from terminal_backends.process_registry import ProcessRegistry
from tools.code_execution_tool import execute_code
env = LocalEnvironment(cwd="/tmp", timeout=30)
seen = {"loop": adj(), "terminal": int(env.execute(read)["output"].split()[-1])}
jobs = ProcessRegistry()
job = jobs.spawn_local(read, cwd="/tmp")
seen["background"] = int(jobs.wait(job.id, timeout=30)["output"].split()[-1])
cell = json.loads(execute_code("print(open('/proc/self/oom_score_adj').read())", task_id="oom-order"))
seen["execute_code"] = int(cell["output"].split()[0])
from browser import launcher
launcher._spawn(["/bin/cat", "/proc/self/oom_score_adj"], {}, sys.argv[2]).wait(timeout=30)
seen["browser_exec's Chromium"] = int(pathlib.Path(sys.argv[2], launcher._LAUNCH_LOG).read_text())
print(json.dumps(seen))
"""


def _run(role: str, tmp_path: Path, start: int) -> dict:
    script = f"echo {start} > /proc/self/oom_score_adj; exec \"$@\""
    env = {**os.environ, "HERMES_HOME": str(tmp_path), "PYTHONPATH": str(ROOT)}
    done = subprocess.run(["/bin/sh", "-c", script, "sh", sys.executable, "-c", LOOP, role, str(tmp_path)], env=env, cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.splitlines()[-1])


def test_every_command_of_a_loop_ranks_before_the_loop(tmp_path):
    start = max(500, int(Path("/proc/self/oom_score_adj").read_text()))
    seen = _run("loop", tmp_path, start)
    loop = seen.pop("loop")
    assert set(seen.values()) == {loop + loop_oom_order.STEP}, (loop, seen)
    assert seen["terminal"] >= start      # fleet work as a whole is never ranked lower than the login put it


def test_a_process_that_is_no_loop_changes_nothing(tmp_path):
    start = max(500, int(Path("/proc/self/oom_score_adj").read_text()))
    assert set(_run("other", tmp_path, start).values()) == {start}
    assert loop_oom_order.command_prefix() == []


def _split(tmp_path, monkeypatch, own="/user.slice/user-1000.slice/fleetwork-session-4.scope/loop"):
    """A connection scope split in two, as files; the process's own adj is a file too."""
    proc, scope = tmp_path / "proc", tmp_path / "cg/user.slice/user-1000.slice/fleetwork-session-4.scope"
    for d in (proc, scope / "loop", scope / "cmds"):
        d.mkdir(parents=True)
    (proc / "cgroup").write_text(f"0::{own}\n")
    (proc / "oom_score_adj").write_text("500\n")
    (scope / "cmds/cgroup.procs").write_text("")
    monkeypatch.setattr(loop_oom_order, "_PROC", proc)
    monkeypatch.setattr(loop_oom_order, "_CGROUPS", tmp_path / "cg")
    monkeypatch.setattr(loop_oom_order, "_prefix", [])
    loop_oom_order.protect_loop()
    return proc, scope / "cmds/cgroup.procs"


def test_in_a_split_scope_a_command_also_moves_to_the_commands_part(tmp_path, monkeypatch):
    proc, procs = _split(tmp_path, monkeypatch)
    assert (proc / "oom_score_adj").read_text() == "400"
    done = subprocess.run([*loop_oom_order.command_prefix(), "sh", "-c", 'echo "$1"; exit 7', "sh", "a  b"],
                          capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (7, "a  b\n", "")
    assert procs.read_text() == "0\n"


def test_the_prefix_hands_on_the_whole_environment(tmp_path, monkeypatch):
    """dash as the wrapper dropped exported functions; one named like a builtin must not replace the wrapper's own."""
    _split(tmp_path, monkeypatch)
    env = {"PATH": os.environ["PATH"], "a.b": "1", "BASH_FUNC_greet%%": "() { printf function-ok; }",
           "BASH_FUNC_exec%%": "() { return 0; }", "BASH_FUNC_echo%%": "() { return 0; }"}
    argv = [*loop_oom_order.command_prefix(), "bash", "-c", "greet; env | grep -c '^a.b=1'"]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, "function-ok1\n", "")


def test_a_language_server_is_looked_up_as_its_child_will_be(tmp_path, monkeypatch):
    """Found only on the server's own PATH, or only below its cwd: started before, and unmarked."""
    from agent.lsp.client import LSPClient
    _, procs = _split(tmp_path, monkeypatch)
    server = tmp_path / "bin" / "oom-order-server"
    server.parent.mkdir()
    server.write_text("#!/bin/sh\nexit 0\n")
    server.chmod(0o755)

    async def start(command, env):
        client = LSPClient(server_id="x", workspace_root=str(tmp_path), command=[command], env=env)
        await client._spawn()
        await client._proc.wait()
        await client._cleanup_process()

    for command, env in ((server.name, {"PATH": f"{server.parent}:/usr/bin:/bin"}), (f"bin/{server.name}", None)):
        procs.write_text("")
        asyncio.run(start(command, env))
        assert procs.read_text() == "0\n", command


@pytest.mark.parametrize("own", ["/user.slice/user-1000.slice/session-4.scope", "/system.slice/x.service/loop"])
def test_an_unsplit_connection_moves_nothing(tmp_path, monkeypatch, own):
    _split(tmp_path, monkeypatch, own)
    assert "cgroup.procs" not in " ".join(loop_oom_order.command_prefix())


def test_a_vanished_commands_part_does_not_stop_the_command(tmp_path, monkeypatch):
    _, procs = _split(tmp_path, monkeypatch)
    procs.unlink()
    procs.parent.rmdir()
    done = subprocess.run([*loop_oom_order.command_prefix(), "echo", "ran"], capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, "ran\n", "")
