"""The runner names the limit that stopped a file, and when.

It printed the file limit for every kill: 16 lint walks stopped by the silence limit at 484 to 514 s read
"killed at 956s" or "killed at 1047s" (t_14c325b6).

A file that then passed alone also kept its 124 in the result file, so the slice verdict gated on it (t_afb2f34d).
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
from concurrent.futures import Future
from pathlib import Path

import pytest

from scripts import run_tests_parallel as runner
from scripts.ci.flake_quarantine import slice_verdict
from tests.scripts.test_run_tests_parallel import _probe_root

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


def _run(tmp_path: Path, first_run: str, *limits: str, retries: str = "1", rc: int = 0) -> str:
    probe = tmp_path / "test_probe.py"
    probe.write_text(_PROBE.format(ran=str(tmp_path / "ran"), first_run=first_run), encoding="utf-8")
    # A copy of the runner: it keeps its duration cache in its own checkout, which must not be this one.
    root = _probe_root(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "-j", "1", *limits,
         "--file-retries", retries, "--files", str(probe), "--result-file", str(tmp_path / "result.json"), "--", "-s"],
        cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == rc, proc.stdout
    assert str(probe) not in runner._load_durations(Path(runner.__file__).resolve().parents[1])
    return proc.stdout


@pytest.mark.parametrize("first_run, limits, cause, least", [
    # the line at 2 s restarts the silence clock, as pytest's stack dump did for the lint walk
    (_SILENT, ("--file-timeout", "90", "--idle-timeout", "7.9"), "no output for 7.9s", 9.9),
    (_STREAMS, ("--file-timeout", "8.9", "--idle-timeout", "80"), "8.9s file limit", 8.9),
])
def test_a_stopped_file_reports_its_time_and_the_limit_that_stopped_it(tmp_path, first_run, limits, cause, least):
    out = _run(tmp_path, first_run, *limits)
    stops = re.findall(r"stopped after ([\d.]+)s \((.*?)\) in the pool(; retried in isolation|, [\d.]+s alone)", out)
    assert [(why, then.split()[-1]) for _, why, then in stops] == [(cause, "isolation"), (cause, "alone")], out
    assert all(least <= float(secs) < 60 for secs, _, _ in stops), out
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert [(f["rc"], f["timed_out"]) for f in result["files"]] == [(0, False)], result


@pytest.mark.parametrize("first_run, limits, verdict, least", [
    (_SILENT, ("--file-timeout", "90", "--idle-timeout", "3.9"),
     r"HUNG: no test progress for 3\.9s, stopped after ([\d.]+)s", 5.9),
    (_STREAMS, ("--file-timeout", "3.9", "--idle-timeout", "80"),
     r"TIMED OUT after ([\d.]+)s \(3\.9s file limit, still progressing\)", 3.9),
])
def test_the_final_verdict_gives_the_measured_time_beside_the_limit(tmp_path, first_run, limits, verdict, least):
    out = _run(tmp_path, first_run, *limits, retries="0", rc=1)
    assert "(no test progress for 3.9s" in out or "(3.9s exceeded" in out, out
    found = re.search(verdict, out)
    assert found and least <= float(found[1]) < 60, out
    result = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert [(f["rc"], f["timed_out"]) for f in result["files"]] == [(124, True)], result


_STOP, _FAIL, _PASS = (124, {"timed_out": 1}), (1, {"failed": 1}), (0, {"passed": 1})


@pytest.mark.parametrize("pool, alone, rc, timed_out", [
    ([_STOP], [_PASS], 0, False),
    ([_STOP, _PASS], [_PASS], 0, False),
    # another chunk of the same file failed, or the runner crashed on it: that failure stays
    ([_STOP, _FAIL], [_PASS], 1, False),
    ([_FAIL, _STOP], [_PASS], 1, False),
    ([_STOP, RuntimeError("no fork")], [_PASS], -1, False),
    # one stopped chunk passes alone, the other does not
    ([_STOP, _STOP], [_PASS, _STOP], 124, True),
    ([_STOP, _STOP], [_STOP, _PASS], 124, True),
    ([_STOP, _STOP], [_PASS, _PASS], 0, False),
    # the retry failed: still a stopped file, which a quarantined test cannot excuse
    ([_STOP], [_FAIL], 124, False),
    ([_STOP], [_STOP], 124, True),
    ([_STOP], None, 124, True),  # --file-retries 0
])
def test_only_a_passed_retry_clears_its_own_stop(tmp_path, monkeypatch, pool, alone, rc, timed_out):
    probe = tmp_path / "test_probe.py"
    probe.write_text("def test_ok():\n    pass\n", encoding="utf-8")

    def dispatch(files, _args, _passthrough, _root, _record, on_done):
        for outcome in pool:
            done: Future = Future()
            if isinstance(outcome, Exception):
                done.set_exception(outcome)
            else:
                done.set_result((files[0], outcome[0], "", dict(outcome[1]), 1.0))
            on_done(files[0], 0.0, done)

    retries = iter(alone or [])

    def run_alone(file, *_a):
        code, summary = next(retries)
        return file, code, "", dict(summary), 1.0

    monkeypatch.setattr(runner, "_dispatch_suite_work", dispatch)
    monkeypatch.setattr(runner, "_run_one_file_once", run_alone)
    monkeypatch.setattr(runner, "_prepare_process", lambda: None)
    monkeypatch.setattr(runner, "_save_durations", lambda *_a: None)
    result_file = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["run_tests_parallel.py", "-j", "1", "--file-retries", "0" if alone is None else "1",
                                      "--files", str(probe), "--result-file", str(result_file)])
    assert runner.main() == (1 if rc else 0)
    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert [(f["rc"], f["timed_out"]) for f in result["files"]] == [(rc, timed_out)]
    assert next(retries, None) is None
    green, why = slice_verdict(result, tmp_path, {"entries": []}, dt.date(2026, 12, 30))
    assert green == (rc == 0), why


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
