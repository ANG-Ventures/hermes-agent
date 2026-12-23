"""t_b948c89e: a refusal for a file too big to scan names the file, the limit it broke with the
measured size, and says how to read a data file. Message-only: every case here is still refused.

Reproduction (2026-11-20, Studio): a python heredoc that json.load-ed a 111,627-char one-line
spillover file was refused with "text at depth 1" and a message pointing at the 1 MiB limit. The
limit that trips is the 64 KiB longest-line cap, at depth 1 (the file, not the command).
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from cron.lifecycle_guard import (
    _MAX_LIFECYCLE_SCAN_LINE_BYTES,
    _MAX_LIFECYCLE_SCAN_LINES,
    _MAX_REFERENCED_SCRIPT_BYTES,
    scan_gateway_lifecycle_detail,
)
from tools.terminal_tool_guards import gateway_lifecycle_block

HINT = "If that file is data, not a script, read it with read_file or execute_code instead of a terminal command"
KEPT = "Nothing in the command is known to contain a gateway lifecycle command"


@pytest.fixture(autouse=True)
def _supervised(monkeypatch):
    from terminal_backends import process_registry

    monkeypatch.setattr(process_registry, "_is_supervised_gateway_process", lambda: True)


class _Env:
    def __init__(self, cwd):
        self.cwd = cwd
        self.env = {}

    def execute(self, command, **_kwargs):  # pragma: no cover - local reads never shell out
        raise AssertionError(f"local scan shelled out: {command}")


def _scan(command: str, cwd: Path):
    unsafe, refusal, _hit = scan_gateway_lifecycle_detail(
        command, cwd=str(cwd), read_remote_script_is_local=True,
    )
    return unsafe, refusal


def _block(command: str, cwd: Path) -> str:
    out = gateway_lifecycle_block(
        command=command, env=_Env(str(cwd)), env_type="local", cwd=str(cwd), workdir=None,
        session_key=f"budget-text-{time.monotonic_ns()}",
    )
    assert out is not None, "the guard must still refuse"
    return out


def _one_long_line(tmp_path: Path) -> Path:
    path = tmp_path / "toolu_x.txt"
    path.write_text('{"content": "' + "x" * (100 * 1024) + '"}', encoding="utf-8")
    return path


def test_heredoc_reading_one_100k_line_trips_the_line_cap_at_depth_1(tmp_path):
    data = _one_long_line(tmp_path)
    command = f"python3 - <<'EOF'\nimport json, sys\nd = json.load(open('{data}'))\nprint(len(d))\nEOF"
    unsafe, refusal = _scan(command, tmp_path)
    assert unsafe
    assert "text at depth 1" in refusal
    assert f"`{data}`" in refusal
    assert f"over the {_MAX_LIFECYCLE_SCAN_LINE_BYTES}-char longest-line cap" in refusal
    assert f"a {len(data.read_text())}-char line" in refusal
    assert HINT in refusal
    message = _block(command, tmp_path)
    assert HINT in message and KEPT in message and str(data) in message


def test_executed_file_with_one_long_line_names_path_limit_and_hint(tmp_path):
    data = _one_long_line(tmp_path)
    unsafe, refusal = _scan(f"bash {data}", tmp_path)
    assert unsafe
    assert f"`{data}`" in refusal and "longest-line cap" in refusal
    assert HINT in refusal


def test_executed_file_over_the_line_budget_names_path_limit_and_hint(tmp_path):
    script = tmp_path / "lines.sh"
    count = _MAX_LIFECYCLE_SCAN_LINES + 100
    script.write_text("e\n" * count, encoding="utf-8")
    unsafe, refusal = _scan(f"bash {script}", tmp_path)
    assert unsafe
    assert f"`{script}`" in refusal
    assert f"{count + 1} lines, over the" in refusal
    assert f"{_MAX_LIFECYCLE_SCAN_LINES}-line walk cap" in refusal
    assert HINT in refusal
    message = _block(f"bash {script}", tmp_path)
    assert HINT in message and KEPT in message


def test_executed_file_over_the_byte_cap_names_path_size_limit_and_hint(tmp_path):
    script = tmp_path / "big.sh"
    script.write_text("echo hi\n" * 140_000, encoding="utf-8")
    size = script.stat().st_size
    assert size > _MAX_REFERENCED_SCRIPT_BYTES
    unsafe, refusal = _scan(f"bash {script}", tmp_path)
    assert unsafe
    assert f"`{script}` is larger than the scan cap ({_MAX_REFERENCED_SCRIPT_BYTES} bytes)" in refusal
    assert f"it is {size} bytes" in refusal
    assert HINT in refusal
    message = _block(f"bash {script}", tmp_path)
    assert HINT in message and KEPT in message


def test_command_text_over_the_cap_names_no_file_and_is_still_refused(tmp_path):
    command = "echo " + "x" * (_MAX_LIFECYCLE_SCAN_LINE_BYTES + 10)
    unsafe, refusal = _scan(command, tmp_path)
    assert unsafe
    assert "text at depth 0" in refusal
    assert HINT not in refusal
