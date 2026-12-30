"""The runner names the limit that stopped a file, and when.

It printed the file limit for every kill: 16 lint walks stopped by the silence limit at 484 to 514 s read
"killed at 956s" or "killed at 1047s" (t_14c325b6).
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import run_tests_parallel as runner

# Slow on its first run only, so the retry alone passes.
_PROBE = """
import time
from pathlib import Path

def test_slow_once():
    ran = Path({ran!r})
    if ran.exists():
        return
    ran.touch()
    {first_run}
"""
_SILENT = "time.sleep(2); print('one line', flush=True); time.sleep(120)"
_STREAMS = "[(print('line', flush=True), time.sleep(0.2)) for _ in range(600)]"
_FAILS = "assert False"


def _run(tmp_path: Path, first_run: str, *limits: str) -> str:
    probe = tmp_path / "test_probe.py"
    probe.write_text(_PROBE.format(ran=str(tmp_path / "ran"), first_run=first_run), encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, runner.__file__, "-j", "1", *limits, "--file-retries", "1", "--files", str(probe), "--", "-s"],
        cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == 0, proc.stdout
    return proc.stdout


@pytest.mark.parametrize("first_run, limits, cause, least", [
    # the line at 2 s restarts the silence clock, as pytest's stack dump did for the lint walk
    (_SILENT, ("--file-timeout", "90", "--idle-timeout", "8"), "no output for 8s", 10),
    (_STREAMS, ("--file-timeout", "9", "--idle-timeout", "80"), "9s file limit", 9),
])
def test_a_stopped_file_reports_its_time_and_the_limit_that_stopped_it(tmp_path, first_run, limits, cause, least):
    out = _run(tmp_path, first_run, *limits)
    stops = re.findall(r"stopped after (\d+)s \((.*?)\) in the pool(; retried in isolation|, [\d.]+s alone)", out)
    assert [(why, then.split()[-1]) for _, why, then in stops] == [(cause, "isolation"), (cause, "alone")], out
    assert all(least <= int(secs) < 60 for secs, _, _ in stops), out


def test_a_file_that_fails_and_passes_on_retry_is_not_called_stopped(tmp_path):
    out = _run(tmp_path, _FAILS, "--file-timeout", "90")
    assert "FLAKY" in out and "stopped after" not in out and "SLOW" not in out, out


def test_a_stop_for_an_unknown_reason_names_no_limit(tmp_path, monkeypatch):
    probe = tmp_path / "test_probe.py"
    probe.write_text("def test_ok():\n    pass\n", encoding="utf-8")
    monkeypatch.setattr(runner, "_wait_with_progress", lambda *_a: ("", "other", lambda: ""))
    _file, rc, output, summary, _wall = runner._run_one_file_once(probe, [], tmp_path, 77.0, 66.0)
    said = output + runner._stop_cause(summary) + runner._format_timeout_verdict(output, summary)
    assert rc == 124 and summary["timed_out"] == 1
    assert "cause not recorded" in said and "77" not in said and "66" not in said, said
