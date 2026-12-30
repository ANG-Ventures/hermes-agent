"""A failed file whose retry passes no test stays failed.

The retry's exit 0 replaced the failure: with one other passing file the run exited 0 and the slice verdict was
green (t_ffac09d0). test_run_tests_parallel_stop_cause.py has the same rule for a file the runner stopped.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import run_tests_parallel as runner
from scripts.ci.flake_quarantine import slice_verdict
from tests.scripts.test_run_tests_parallel import _probe_root
from tests.scripts.test_run_tests_parallel_stop_cause import record_counts

# `again` turns true once a test of the first run has failed, whichever -k chunk that is
_HEAD = """
import os, pathlib, pytest
mark = pathlib.Path(__file__ + '.failed')
again = mark.exists()
def fail():
    mark.touch()
    raise RuntimeError('first failure')
"""
_FAILS = "def test_a(): again or fail()\n"
_GONE = "if not again:\n    def test_a(): fail()\n"
_SKIPS = "def test_a(): pytest.skip('no') if again else fail()\n"
_XFAILS = "@pytest.mark.xfail(again, run=False, reason='probe')\ndef test_a(): fail()\n"
_IMPORT = "again or fail()\n"
_DIES = "if not again:\n    def test_a(): mark.touch(); print('first failure', flush=True); os._exit(3)\n"
_AT_EXIT = "import atexit\nif again: atexit.register(print, 'cleanup: {}')\n"
_LEAVES = "def test_a():\n    if again: print('1 passed', flush=True); os._exit(0)\n    print('first failure'); fail()\n"
_OTHER = "def test_b(): pass\n"


@pytest.mark.parametrize("body, mode, extra, rc", [
    pytest.param(_GONE, "junit", (), 1, id="retry-collects-nothing"),
    pytest.param(_SKIPS, "junit", (), 1, id="retry-skips-all"),
    pytest.param(_XFAILS, "junit", (), 1, id="retry-xfails-without-running"),
    pytest.param(_IMPORT, "junit", (), 2, id="import-error-then-nothing"),
    pytest.param(_DIES, "junit", ("-s",), 3, id="no-junit-from-the-first-run"),
    # the other -k chunk passes, which says nothing about the failed one
    pytest.param(_SKIPS + _OTHER, "split", (), 1, id="chunk-retry-skips-all"),
    # a line printed at exit is the last one with counts in it, and it is not pytest's
    pytest.param(_SKIPS + _AT_EXIT.format("1 passed"), "junit", (), 1, id="retry-skips-all-then-logs-a-pass"),
    pytest.param(_SKIPS + _AT_EXIT.format("1 passed"), "local", (), 1, id="the-same-without-junit"),
    pytest.param(_FAILS + _AT_EXIT.format("1 skipped"), "junit", (), 0, id="retry-passes-then-logs-a-skip"),
    pytest.param(_FAILS + _AT_EXIT.format("1 skipped"), "local", (), 0, id="that-without-junit"),
    pytest.param(_LEAVES, "junit", ("-s",), 1, id="retry-ends-before-pytest-reports"),
    pytest.param(_LEAVES, "local", ("-s",), 1, id="that-end-without-junit"),
    pytest.param(_FAILS, "junit", (), 0, id="retry-passes"),
    pytest.param(_FAILS + _OTHER, "split", (), 0, id="chunk-retry-passes"),
    pytest.param("@pytest.mark.integration\n" + _FAILS, "junit", ("-m", "not integration"), 0, id="filtered-from-the-start"),
])
def test_a_retry_that_passes_no_test_leaves_the_failure(tmp_path, body, mode, extra, rc):
    root, junit = _probe_root(tmp_path), tmp_path / "junit"
    probe, other, gone = (str(Path("tests", f"test_{n}.py")) for n in ("probe", "other", "gone"))
    (root / "tests").mkdir()
    (root / probe).write_text(_HEAD + body, encoding="utf-8")
    (root / other).write_text(_OTHER, encoding="utf-8")
    cache = root / "test_durations.json"
    cache.write_text(json.dumps({probe: 1.5, gone: 5.5}), encoding="utf-8")
    (root / "scripts" / "run_tests_slice_weights.json").write_text('{"tests/test_probe.py": 1000}', encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "-j", "2", "--file-timeout", "60",
         "--file-retries", "1", "--result-file", str(junit / "result.json"),
         *{"junit": ["--junit-dir", str(junit)], "split": ["--split-over", "500"], "local": []}[mode],
         "tests/test_probe.py", "tests/test_other.py", "--", *extra],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    out = proc.stdout
    assert proc.returncode == (1 if rc else 0), out
    assert ("runs as 2 parallel chunks" in out) == (mode == "split"), out
    assert ("so this failure stands" in out and "FAILED: 1 of 2 files" in out) == bool(rc), out
    assert ("first failure" in out) != bool(extra and not rc), out
    assert ("1 FLAKY file" in out) == (not rc and not extra), out
    result = json.loads((junit / "result.json").read_text(encoding="utf-8"))
    assert {f["path"]: (f["rc"], f["timed_out"]) for f in result["files"]} == {probe: (rc, False), other: (0, False)}, out

    def green(*node_ids: str) -> bool:
        entries = [{"node_id": n, "owner": "o", "card": "t_00000000", "until": "2026-12-30"} for n in node_ids]
        return slice_verdict(result, junit, {"entries": entries}, dt.date(2026, 12, 30))[0]

    assert green() is not bool(rc)
    # with --junit-dir the first run's junit still names the test that failed, so its quarantine entry applies as before
    assert green(f"{probe}::test_a") is (rc == 0 or rc == 1 and mode == "junit")
    durations = json.loads(cache.read_text(encoding="utf-8"))
    assert durations[gone] == 5.5 and other in durations
    # a failed or FLAKY file keeps its last healthy time
    assert (durations[probe] == 1.5) == (bool(rc) or not extra), durations


@pytest.mark.parametrize("junit_args", [("--junit-dir", "out"), ()], ids=["junit", "local"])
@pytest.mark.parametrize("first_run", ["fail()", "mark.touch(); time.sleep(60)"], ids=["failed", "stopped"])
def test_a_passing_retry_of_the_only_file_is_no_no_op(tmp_path, first_run, junit_args):
    """The no-op gate counts what pytest ran in the retry, not what the test printed at exit."""
    root = _probe_root(tmp_path)
    (root / "tests").mkdir()
    (root / "tests" / "test_probe.py").write_text(
        f"import time{_HEAD}{_AT_EXIT.format('1 skipped')}def test_a():\n    if not again: {first_run}\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "--file-timeout", "6", "--file-retries", "1",
         "--result-file", "out/result.json", *junit_args, "tests/test_probe.py"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == 0 and "1 tests passed, 0 failed" in proc.stdout, proc.stdout
    result = json.loads((root / "out" / "result.json").read_text(encoding="utf-8"))
    assert slice_verdict(result, root / "out", {"entries": []}, dt.date(2026, 12, 30))[0], result


_FAIL, _PASS, _EMPTY = (1, {"failed": 1}), (0, {"passed": 1}), (0, {"noop_exit5": 1})
_STOP = (124, {"timed_out": 1})


@pytest.mark.parametrize("runs, retries, final", [
    ([_FAIL, _EMPTY], 1, _FAIL),
    ([_FAIL, _EMPTY, _PASS], 2, _PASS),
    ([_FAIL, _EMPTY, _EMPTY], 2, _FAIL),
    ([_FAIL, _EMPTY, (2, {"errors": 1})], 2, (2, {"errors": 1})),
    ([_FAIL, _STOP], 2, _STOP),  # a stopped retry goes to the isolated retry
    ([_FAIL, (0, {"xpassed": 1})], 1, (0, {"xpassed": 1})),
    ([_EMPTY], 1, _EMPTY),
])
def test_every_retry_counts_against_the_budget_and_the_wall(tmp_path, monkeypatch, runs, retries, final):
    todo = iter(runs)

    def once(file, args, *_a):
        assert args[:2] == ["-k", "chunk"]
        rc, summary = next(todo)
        record_counts(args, summary)
        return file, rc, f"rc {rc}", summary, 1.0

    monkeypatch.setattr(runner, "_run_one_file_once", once)
    monkeypatch.setattr(runner, "_FLAKY_RESULTS", [])
    _file, rc, output, summary, wall = runner._run_one_file(tmp_path / "test_x.py", ["-k", "chunk"], tmp_path, 9.0, retries)
    assert (rc, summary) == final and wall == len(runs) and next(todo, None) is None
    assert f"rc {rc}" in output
    assert bool(runner._FLAKY_RESULTS) == (rc == 0 and len(runs) > 1)
