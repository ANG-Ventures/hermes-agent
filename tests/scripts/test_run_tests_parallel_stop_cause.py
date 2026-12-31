"""The runner names the limit that stopped a file, and when.

It printed the file limit for every kill: 16 lint walks stopped by the silence limit at 484 to 514 s read
"killed at 956s" or "killed at 1047s" (t_14c325b6).

A file that then passed alone also kept its 124 in the result file, so the slice verdict gated on it (t_afb2f34d).

A retry that ran no test cleared the stop, and the stopped time was saved as the file's healthy one (t_3cd14dbc).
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
    checkout = Path(runner.__file__).resolve().parents[1]
    # An older run may have left an entry for this very path (pytest reuses its temp names): compare, not absence.
    cached = runner._load_durations(checkout).get(str(probe))
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "-j", "1", *limits,
         "--file-retries", retries, "--files", str(probe), "--result-file", str(tmp_path / "result.json"), "--", "-s"],
        cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == rc, proc.stdout
    assert runner._load_durations(checkout).get(str(probe)) == cached
    return proc.stdout


@pytest.mark.parametrize("first_run, limits, cause, least", [
    # the line at 2 s restarts the silence clock, as pytest's stack dump did for the lint walk
    (_SILENT, ("--file-timeout", "90", "--idle-timeout", "7.9"), "no output for 7.9s", 9.9),
    (_STREAMS, ("--file-timeout", "8.9", "--idle-timeout", "80"), "8.9s file limit", 8.9),
])
def test_a_stopped_file_reports_its_time_and_the_limit_that_stopped_it(
        tmp_path, monkeypatch, first_run, limits, cause, least):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    out = _run(tmp_path, first_run, *limits)
    # The run stays green, so the run page has to name the file (t_c066af23).
    named = re.findall(r"^::warning title=SLOW test file::(.+?) stopped after [\d.]+s \((.*?)\)", out, re.M)
    assert named == [(str(tmp_path / "test_probe.py"), cause)], out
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


_SLOW_ONCE = "def test_slow():\n    if not again: time.sleep(60)\n"
_GONE = "if not again:\n    def test_slow(): time.sleep(60)\n"
_SKIPS = "def test_slow():\n    if again: pytest.skip('no')\n    time.sleep(60)\n"
_XFAILS = "@pytest.mark.xfail(again, run=False, reason='probe')\n" + _SLOW_ONCE
_AT_EXIT = "import atexit\nif again: atexit.register(print, 'cleanup: {}')\n"
_QUICK = "def test_quick(): time.sleep(0.1)\n"


@pytest.mark.parametrize("body, mode, extra, stopped", [
    pytest.param(_GONE, "junit", (), True, id="retry-collects-nothing"),
    pytest.param(_SKIPS, "junit", (), True, id="retry-skips-all"),
    pytest.param(_XFAILS, "junit", (), True, id="retry-xfails-without-running"),
    # the other -k chunk passes, which says nothing about the stopped one
    pytest.param(_SKIPS + _QUICK, "split", (), True, id="chunk-retry-skips-all"),
    # a line printed at exit is the last one with counts in it, and it is not pytest's
    pytest.param(_SKIPS + _AT_EXIT.format("1 passed"), "junit", (), True, id="retry-skips-all-then-logs-a-pass"),
    pytest.param(_SKIPS + _AT_EXIT.format("1 passed"), "local", (), True, id="the-same-without-junit"),
    pytest.param(_SLOW_ONCE + _AT_EXIT.format("1 skipped"), "junit", (), False, id="retry-passes-then-logs-a-skip"),
    pytest.param(_SLOW_ONCE + _AT_EXIT.format("1 skipped"), "local", (), False, id="that-without-junit"),
    pytest.param(_SLOW_ONCE + _AT_EXIT.format("1 failed"), "junit", (), False, id="retry-passes-then-logs-a-failure"),
    pytest.param(_SLOW_ONCE + _AT_EXIT.format("1 error"), "local", (), False, id="retry-passes-then-logs-an-error"),
    pytest.param(_SLOW_ONCE, "junit", (), False, id="retry-passes"),
    pytest.param(_SLOW_ONCE + _QUICK, "split", (), False, id="chunk-retry-passes"),
    pytest.param("@pytest.mark.integration\n" + _SLOW_ONCE, "junit", ("-m", "not integration"), False,
                 id="filtered-from-the-start"),
])
def test_only_a_retry_that_ran_the_stopped_unit_clears_its_stop(tmp_path, body, mode, extra, stopped):
    root = _probe_root(tmp_path)
    tests, junit = root / "tests", tmp_path / "junit"
    probe, other, gone = (str(Path("tests", f"test_{n}.py")) for n in ("probe", "other", "gone"))  # as the runner writes them
    tests.mkdir()
    # `again` turns true once a test of the first run is stopped, whichever chunk that is
    (tests / "test_probe.py").write_text(
        "import pathlib, time, pytest\nnap, mark = time.sleep, pathlib.Path(__file__ + '.stopped')\nagain = mark.exists()\n"
        "def _sleep(secs):\n    if secs > 1: mark.touch()\n    nap(secs)\ntime.sleep = _sleep\n" + body, encoding="utf-8")
    (tests / "test_other.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    cache = root / "test_durations.json"
    cache.write_text(json.dumps({probe: 1.5, gone: 5.5}), encoding="utf-8")
    (root / "scripts" / "run_tests_slice_weights.json").write_text('{"tests/test_probe.py": 1000}', encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "-j", "2", "--file-timeout", "6",
         "--file-retries", "1", "--result-file", str(junit / "result.json"),
         *{"junit": ["--junit-dir", str(junit)], "split": ["--split-over", "500"], "local": []}[mode],
         "tests/test_probe.py", "tests/test_other.py", "--", *extra],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    out = proc.stdout
    assert proc.returncode == (1 if stopped else 0), out
    assert ("runs as 2 parallel chunks" in out) == (mode == "split"), out
    assert re.search(r"=== Summary: 2 files, \d tests passed, 0 failed[,; ]", out) and ", 1 error" not in out, out
    assert ("1 timed-out file" in out and "TIMED OUT after 6" in out) == stopped, out
    result = json.loads((junit / "result.json").read_text(encoding="utf-8"))
    files = {f["path"]: (f["rc"], f["timed_out"]) for f in result["files"]}
    assert files == {probe: (124 if stopped else 0, stopped), other: (0, False)}, out
    # quarantining the test cannot excuse a stop
    quarantined = {"entries": [{"node_id": f"{probe}::test_slow", "owner": "o", "card": "t_00000000",
                                "until": "2026-12-30"}]}
    assert slice_verdict(result, junit, quarantined, dt.date(2026, 12, 30))[0] is not stopped
    durations = json.loads(cache.read_text(encoding="utf-8"))
    assert durations[gone] == 5.5 and 0 < durations[other] < 6
    # the red file keeps its last healthy time; a rescued one gets the time it passed in, not the 6 s of the stop
    assert (durations[probe] == 1.5) if stopped else (0 < durations[probe] < 6), durations
    # the printed distribution still shows what the stop cost
    assert extra or float(re.search(r"Max: ([\d.]+)s", out)[1]) >= 6, out


_STOP, _FAIL, _PASS = (124, {"timed_out": 1, "pytest_args": []}), (1, {"failed": 1}), (0, {"passed": 1, "passed_ids": ["t"]})
_EMPTY, _SKIPPED, _XFAILED = (0, {"noop_exit5": 1}), (0, {"skipped": 1}), (0, {"xfailed": 1})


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
    # the retry ran nothing
    ([_STOP], [_EMPTY], 124, True),
    ([_STOP, _PASS], [_SKIPPED], 124, True),
    ([_STOP, _STOP], [_PASS, _EMPTY], 124, True),
    ([_STOP], [_XFAILED], 124, True),
    ([_STOP, _PASS], [(0, {"xpassed": 1, "passed_ids": ["t"]})], 0, False),
    # pytest had recorded a failure before the stop, and that test did not pass alone
    ([(124, {**_STOP[1], "failed_ids": ["t"]})], [_PASS], 0, False),
    ([(124, {**_STOP[1], "failed_ids": ["other"]})], [_PASS], 124, True),
    ([_EMPTY, _STOP], [_PASS], 0, False),  # a chunk filtered to nothing from the start is no failure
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

    def run_alone(file, _args, *_a):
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
