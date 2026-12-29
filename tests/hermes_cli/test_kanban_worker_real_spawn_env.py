"""A dispatcher-spawned worker is the CLI with the in-process agent, started with the card's spawn environment.

Operator ruling (parity slice 2): the fork's launch stays. Upstream runs a worker's turn in the shared gateway,
where the pool placement, the browser lease and the capability modes of the spawn would be lost. The child here
is a real process started by the real ``_default_spawn``; only its program is a stub that writes down what it got.
"""

import json
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_host_capabilities as khc
from hermes_cli import kanban_worker_hosts as kwh
from hermes_cli.kanban_worker_pool import PoolHost

REPO = Path(__file__).resolve().parents[2]

_STUB = """
import json, os, sys
sys.path.insert(0, @REPO@)  # the pinned test environment has no installed hermes_cli
from agent.execution import enter_process_from_env
from hermes_cli.cli_agent_setup_mixin import kanban_worker_in_process
enter_process_from_env()  # as hermes_cli.main does
out = sys.argv[1]
with open(out + ".tmp", "w", encoding="utf-8") as f:
    json.dump({"argv": sys.argv[2:], "env": dict(os.environ), "in_process": kanban_worker_in_process()}, f)
os.replace(out + ".tmp", out)
"""


@pytest.mark.platforms("linux", "macos")
def test_the_real_spawn_carries_placement_lease_and_capabilities(tmp_path, monkeypatch):
    stub, out = tmp_path / "stub.py", tmp_path / "seen.json"
    stub.write_text(_STUB.replace("@REPO@", repr(str(REPO))), encoding="utf-8")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: [sys.executable, str(stub), str(out)])
    monkeypatch.setattr(kbd, "_retag_legacy_worker_sessions", lambda _root: None)
    monkeypatch.setattr(kb, "worker_logs_dir", lambda board=None: tmp_path / "logs")
    # The two steps that need the other host.
    monkeypatch.setattr(kwh, "prepare_remote_workspace", lambda *a, **k: None)
    monkeypatch.setattr(kwh, "check_worker_identity", lambda *a, **k: None)
    monkeypatch.setattr(khc, "spawn_env", lambda *a, **k: khc.env_value(khc.WARN, ()))
    host = PoolHost(name="pool-1", ssh_host="pool-1.test", ssh_user="worker", slots=None, capacity_pct=100.0,
                    absence="", profiles=("default",), state="up", enabled=True, priority=1,
                    ssh_identity=str(tmp_path / "key"))
    task = kb.Task(id="t_0a1b2c3d", title="slice", body=None, assignee="default", status="running", priority=0,
                   created_by=None, created_at=0, started_at=None, completed_at=None, workspace_kind="scratch",
                   workspace_path=None, claim_lock=None, claim_expires=None, tenant=None)

    kbd._default_spawn(task, str(workspace), placement=host, browser_env={"BROWSER_LEASE_URL": "http://lease.test"})
    deadline = time.monotonic() + 60
    while not out.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    seen = json.loads(out.read_text(encoding="utf-8"))

    env = seen["env"]
    assert env["HERMES_KANBAN_TASK"] == task.id
    assert json.loads(env[kwh.PLACEMENT_ENV])["host"] == "pool-1"
    assert env["BROWSER_LEASE_URL"] == "http://lease.test"
    assert env[khc.CAPS_ENV] == khc.env_value(khc.WARN, ())
    assert "chat" in seen["argv"] and seen["in_process"] is True
