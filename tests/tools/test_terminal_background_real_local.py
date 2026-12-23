"""One real local background command through the terminal tool (parity slice 2).

``spawn_local`` takes arguments from both parents (fork ``durable_output``, upstream ``restore_login_path``);
with either missing every local background command fails. ``_completion_required`` is what bot DM delivery
passes: on the fork tip before the merge that call raised TypeError.
"""

import json

import pytest

from terminal_backends.process_registry import process_registry
from tools.terminal_tool import terminal_tool


@pytest.mark.platforms("linux", "macos")
@pytest.mark.parametrize("required", [False, True])
def test_a_local_background_command_runs_and_keeps_its_completion_mark(tmp_path, monkeypatch, required):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    result = json.loads(terminal_tool(
        "echo real-background-output", background=True, workdir=str(tmp_path),
        task_id=f"t-bg-{required}", _completion_required=required))
    assert not result.get("error"), result
    session = process_registry.get(result["session_id"])
    assert session.completion_required is required
    done = process_registry.wait(result["session_id"], timeout=30)
    assert done["exit_code"] == 0 and "real-background-output" in done["output"]
