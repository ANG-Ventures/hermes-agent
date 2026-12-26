"""What the test_search*.py files share: a local home, and the engine (``lane``) a search runs on."""

import json

import pytest

from tools.builtin.files import tool as file_tool


def _j(raw: str) -> dict:
    return json.loads(raw)


def _bind_local(monkeypatch, tmp_path):
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setenv("TERMINAL_CWD", str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))


def _lane_ops(monkeypatch, lane, task):
    monkeypatch.setenv("HERMES_NATIVE_FILE_READ", "1" if lane == "native" else "0")
    ops = file_tool._get_file_ops(task_id=task)
    engine = "grep" if lane == "grep" else "rg"
    if not ops.shell.has_command(engine):
        pytest.skip(f"{engine} not installed")
    if lane == "grep":
        real_has = ops.shell.has_command
        monkeypatch.setattr(ops.shell, "has_command", lambda cmd, cwd=None: cmd != "rg" and real_has(cmd, cwd))
    return ops
