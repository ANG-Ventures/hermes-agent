"""A failed file whose retry does not pass the failed tests stays failed, and counts come from pytest.

The retry's exit 0 replaced the failure: with one other passing file the run exited 0 and the slice verdict was
green (t_ffac09d0). test_run_tests_parallel_stop_cause.py has the same rule for a file the runner stopped.

The counts were read from the last output line that has any, which a test can print itself (t_598bb1d2).
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import run_tests_parallel as runner, run_tests_pooled
from scripts.ci.flake_quarantine import slice_verdict
from tests.scripts.test_run_tests_parallel import _probe_root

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
_BY_PID = "@pytest.mark.parametrize('n', [0, 1])\n@pytest.mark.parametrize('pid', [os.getpid()])\n"
_CASE_GONE = ("@pytest.mark.parametrize('n', ['good'] if again else ['good', 'bad'])\n"
              "def test_a(n): n == 'good' or fail()\n")
_CASE_BACK = "@pytest.mark.parametrize('n', ['good', 'bad'])\ndef test_a(n): n == 'good' or again or fail()\n"
_TEARDOWN = ("@pytest.fixture\ndef fix():\n    yield\n    pytest.skip('no') if again else fail()\n"
             "def test_a(fix): pass\n")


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
    pytest.param(_FAILS + _AT_EXIT.format("1 failed"), "junit", (), 0, id="retry-passes-then-logs-a-failure"),
    pytest.param(_FAILS + _AT_EXIT.format("1 failed"), "local", (), 0, id="that-failure-without-junit"),
    pytest.param(_FAILS + _AT_EXIT.format("1 error"), "junit", (), 0, id="retry-passes-then-logs-an-error"),
    pytest.param(_FAILS + _AT_EXIT.format("2 errors"), "local", (), 0, id="those-errors-without-junit"),
    # another test of the file passes, which says nothing about the failed one
    pytest.param(_SKIPS + _OTHER, "junit", (), 1, id="retry-skips-the-failed-test"),
    pytest.param(_SKIPS + _OTHER, "local", (), 1, id="that-skip-without-junit"),
    pytest.param(_GONE + _OTHER, "junit", (), 1, id="retry-lacks-the-failed-test"),
    pytest.param(_IMPORT + _OTHER, "junit", (), 0, id="import-error-then-pass"),
    # another case of the same function passes, which says nothing about the failed one
    pytest.param(_CASE_GONE, "local", (), 1, id="retry-lacks-the-failed-case"),
    pytest.param(_CASE_BACK, "junit", (), 0, id="the-failed-case-passes"),
    pytest.param(_CASE_BACK, "local", (), 0, id="that-case-without-junit"),
    # the id holds the pid, so the retry has no test of that name: not told from a case that is gone
    pytest.param(_BY_PID + "def test_a(pid, n): again or fail()\n", "local", (), 1, id="renamed-case"),
    pytest.param(_TEARDOWN, "junit", (), 1, id="retry-skips-the-failed-teardown"),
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
    summary = next(line for line in out.splitlines() if line.startswith("=== Summary"))
    assert rc or "tests passed, 0 failed (" in summary, out  # what a test prints at exit is not counted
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


@pytest.mark.parametrize("body, rc, counts", [
    ("def test_a(): pass\n" + _AT_EXIT.format("1 skipped"), 0, "1 tests passed, 0 failed ("),
    ("def test_a(): pass\n" + _AT_EXIT.format("1 failed"), 0, "1 tests passed, 0 failed ("),
    ("def test_a(): pytest.skip('no')\n" + _AT_EXIT.format("1 passed"), 1, "0 tests passed, 0 failed, 1 skipped ("),
    # hermes_cli.relaunch reads a bare -p in sys.argv as a profile, and hands it on
    ("import sys\ndef test_a(): assert '-p' not in sys.argv\n", 0, "1 tests passed, 0 failed ("),
])
def test_a_first_run_is_counted_by_pytest_too(tmp_path, body, rc, counts):
    """One file, no retry: a printed skip turned a pass into a no-op, and a printed pass hid one."""
    root = _probe_root(tmp_path)
    (root / "tests").mkdir()
    (root / "tests" / "test_probe.py").write_text(_HEAD + "again = True\n" + body, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "tests/test_probe.py"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == rc and counts in proc.stdout, proc.stdout


@pytest.mark.parametrize("body, extra, owed, named", [
    pytest.param(_SKIPS + "def test_b(): assert not again\n", (), "test_a", "test_b", id="skipped"),
    # -x ends the retry at case 1, before case 2
    pytest.param("@pytest.mark.parametrize('n', [0, 1, 2])\n"
                 "def test_a(n):\n    if n == 2: fail()\n    assert not (again and n == 1)\n",
                 ("--", "-x"), "test_a[2]", "test_a[1]", id="case-not-reached"),
])
def test_quarantining_the_retrys_failure_does_not_excuse_the_first_one(tmp_path, body, extra, owed, named):
    """The first failure does not run in the retry, whose junit names another one alone."""
    root, junit = _probe_root(tmp_path), tmp_path / "junit"
    (root / "tests").mkdir()
    (root / "tests" / "test_probe.py").write_text(_HEAD + body, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "--file-retries", "1",
         "--junit-dir", str(junit), "--result-file", str(junit / "result.json"), "tests/test_probe.py", *extra],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == 1 and f"did not pass in it: tests/test_probe.py::{owed})" in proc.stdout, proc.stdout
    result = json.loads((junit / "result.json").read_text(encoding="utf-8"))
    entry = {"node_id": f"tests/test_probe.py::{named}", "owner": "o", "card": "t_00000000", "until": "2026-12-30"}
    assert not slice_verdict(result, junit, {"entries": [entry]}, dt.date(2026, 12, 30))[0], result


def test_the_isolated_retry_keeps_the_failure_from_before_the_stop(tmp_path):
    """test_a fails, the inline retry hangs, the isolated one skips test_a and fails test_b, which is quarantined."""
    root, junit = _probe_root(tmp_path), tmp_path / "junit"
    (root / "tests").mkdir()
    (root / "tests" / "test_probe.py").write_text(
        "import pathlib, time, pytest\nruns = pathlib.Path(__file__ + '.runs')\n"
        "n = len(runs.read_text()) if runs.exists() else 0\nruns.write_text('x' * (n + 1))\n"
        "def test_a():\n    if n == 1: time.sleep(60)\n    if n == 2: pytest.skip('no')\n    assert n\n"
        "def test_b(): assert n != 2\n", encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "--file-timeout", "6", "--file-retries", "2",
         "--junit-dir", str(junit), "--result-file", str(junit / "result.json"), "tests/test_probe.py"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == 1 and "did not pass in it: tests/test_probe.py::test_a" in proc.stdout, proc.stdout
    result = json.loads((junit / "result.json").read_text(encoding="utf-8"))
    assert [(f["rc"], f["junit"]) for f in result["files"]] == [(124, None)], result
    entry = {"node_id": "tests/test_probe.py::test_b", "owner": "o", "card": "t_00000000", "until": "2026-12-30"}
    assert not slice_verdict(result, junit, {"entries": [entry]}, dt.date(2026, 12, 30))[0], result


@pytest.mark.parametrize("junit_args", [("--junit-dir", "out"), ()], ids=["junit", "local"])
@pytest.mark.parametrize("body, why, counts", [
    pytest.param("def test_a(): print('1 passed', flush=True); os._exit(0)\n", "died before it recorded",
                 "1 tests passed, 0 failed, 1 file CRASHED", id="exit-0"),
    pytest.param("def test_a(): print('1 passed', flush=True); os._exit(5)\n", "died before it recorded",
                 "1 tests passed, 0 failed, 1 file CRASHED", id="exit-5"),
    pytest.param("import atexit\natexit.register(os._exit, 0)\ndef test_a(): assert 0\n", "pytest recorded failures",
                 "1 tests passed, 1 failed", id="after-a-failure"),
])
def test_an_exit_0_that_pytest_does_not_back_is_no_pass(tmp_path, body, why, counts, junit_args):
    root = _probe_root(tmp_path)
    (root / "tests").mkdir()
    (root / "tests" / "test_probe.py").write_text(_HEAD + body, encoding="utf-8")
    (root / "tests" / "test_other.py").write_text(_OTHER, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "--file-retries", "1", *junit_args,
         "--result-file", "out/result.json", "tests/test_probe.py", "tests/test_other.py", "--", "-s"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    assert proc.returncode == 1 and why in proc.stdout and counts in proc.stdout, proc.stdout
    result = json.loads((root / "out" / "result.json").read_text(encoding="utf-8"))
    assert {f["path"]: f["rc"] for f in result["files"]} == {"tests/test_probe.py": 1, "tests/test_other.py": 0}
    assert not slice_verdict(result, root / "out", {"entries": []}, dt.date(2026, 12, 30))[0], result


_FILTERED = "import pytest\n@pytest.mark.skip\ndef test_c(): pass\n"


@pytest.mark.parametrize("body, other, rc, counts", [
    pytest.param(_GONE, _OTHER, 1, "1 tests passed, 1 failed;", id="retry-collects-nothing"),
    pytest.param(_SKIPS, _OTHER, 1, "1 tests passed, 1 failed;", id="retry-skips-all"),
    pytest.param(_SKIPS + "def test_b(): pass\n", _OTHER, 1, "2 tests passed, 1 failed;", id="retry-skips-the-failed-test"),
    pytest.param(_CASE_GONE, _OTHER, 1, "2 tests passed, 1 failed;", id="retry-lacks-the-failed-case"),
    pytest.param(_CASE_BACK, _OTHER, 0, "3 tests passed, 0 failed (", id="the-failed-case-passes"),
    pytest.param(_TEARDOWN, _OTHER, 1, "2 tests passed, 0 failed, 1 error;", id="retry-skips-the-failed-teardown"),
    pytest.param(_FAILS, _OTHER, 0, "2 tests passed, 0 failed (", id="retry-passes"),
    # a test ends the batch, and then its own solo run, with exit 0
    pytest.param("def test_a(): print('1 passed', flush=True); os._exit(0)\n", _OTHER, 1,
                 "1 tests passed, 0 failed, 1 file CRASHED", id="exit-0-without-a-record"),
    pytest.param(_FAILS + _AT_EXIT.format("1 failed"), _OTHER, 0, "2 tests passed, 0 failed (", id="then-logs-a-failure"),
    pytest.param(_IMPORT + _OTHER, _OTHER, 0, "2 tests passed, 0 failed (", id="import-error-then-pass"),
    # the batch reports nothing: one of its files broke it, and no file passes a test alone
    pytest.param(_DIES, _FILTERED, 1, "FAILED: 2 of 2 files", id="batch-dies-then-nothing-passes"),
    # a file with nothing to run is not blamed for its neighbour's failure
    pytest.param(_FAILS, _FILTERED, 0, "1 tests passed, 0 failed, 1 skipped (", id="skipped-neighbour"),
])
def test_a_pooled_failure_needs_its_tests_to_pass_alone(tmp_path, body, other, rc, counts):
    root = _probe_root(tmp_path)
    tests = root / "tests"
    (tests / "_fixtures").mkdir(parents=True)
    shutil.copy2(Path(__file__).parents[1] / "_fixtures" / "pooled_hooks.py", tests / "_fixtures")
    (tests / "conftest.py").write_text(
        "from tests._fixtures import pooled_hooks as h\n"
        "def pytest_collection_modifyitems(items): h.record_collected_items(items)\n"
        "def pytest_runtest_logreport(report): h.record_logreport(report)\n"
        "def pytest_collectreport(report): h.record_collectreport(report)\n"
        "def pytest_sessionfinish(): h.flush_pooled_report()\n", encoding="utf-8")
    (tests / "test_probe.py").write_text(_HEAD + body, encoding="utf-8")
    (tests / "test_other.py").write_text(other, encoding="utf-8")
    proc = subprocess.run(
        [sys.executable, str(root / "scripts" / "run_tests_parallel.py"), "--pooled", "--file-retries", "1",
         "tests/test_probe.py", "tests/test_other.py"],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", timeout=120, check=False)
    out = proc.stdout
    assert "Pooled mode: 1 batches (2 files" in out, out
    assert proc.returncode == rc and counts in out, out
    died = "died before it recorded" in out
    assert ("so this failure stands" in out) == bool(rc and not died), out
    assert ("FLAKY file" in out) == (not rc or died), out  # test_other passed alone after the batch died


@pytest.mark.parametrize("last_run, rc", [("pytest.skip('no')", 1), ("pass", 0)], ids=["still-owed", "cleared"])
def test_a_pass_inside_the_solo_run_is_flaky_only_if_it_clears_the_batch(tmp_path, monkeypatch, capsys, last_run, rc):
    """test_a fails in the batch; the solo run fails test_b, then passes it on its own retry."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    root = _probe_root(tmp_path)
    (root / "tests").mkdir()
    probe = root / "tests" / "test_probe.py"
    probe.write_text(
        "import pathlib, pytest\nruns = pathlib.Path(__file__ + '.runs')\n"
        "n = len(runs.read_text()) if runs.exists() else 0\nruns.write_text('x' * (n + 1))\n"
        f"def test_a(): {last_run}\ndef test_b(): assert n\n", encoding="utf-8")
    monkeypatch.setattr(runner, "_FLAKY_RESULTS", [])
    entry = {"failed": 1, "failed_nodeids": ["tests/test_probe.py::test_a"]}
    [row] = run_tests_pooled._handle_failed_batch_files(
        runner, [probe], 1, "batch output", {"tests/test_probe.py": entry}, 1.0, [], root,
        SimpleNamespace(file_retries=2, file_timeout=60.0), {}, False)
    assert (row.rc, len(runner._FLAKY_RESULTS)) == (rc, 1 - rc), row.output
    assert capsys.readouterr().out.count("title=FLAKY") == 1 - rc


_FAIL, _EMPTY = (1, {"failed": 1}), (0, {"noop_exit5": 1})
_PASS = (0, {"passed": 1, "passed_ids": ["a"]})


def _ran(rc: int, failed: str, passed: str) -> tuple[int, dict]:
    return rc, {"failed_ids": [*failed], "passed_ids": [*passed]}


_STOP = (124, {"timed_out": 1})


@pytest.mark.parametrize("runs, retries, final", [
    ([_FAIL, _EMPTY], 1, _FAIL),
    ([_FAIL, _EMPTY, _PASS], 2, _PASS),
    ([_FAIL, _EMPTY, _EMPTY], 2, _FAIL),
    ([_FAIL, _EMPTY, (2, {"errors": 1})], 2, (2, {"errors": 1})),
    ([_FAIL, _STOP], 2, _STOP),  # a stopped retry goes to the isolated retry
    # every test that failed has to pass in some later run
    ([_ran(1, "a", "b"), _ran(0, "", "b")], 1, _ran(1, "a", "b")),
    ([_ran(1, "a", "b"), _ran(0, "", "b"), _ran(0, "", "ab")], 2, _ran(0, "", "ab")),
    ([_ran(1, "ab", ""), _ran(0, "", "a"), _ran(0, "", "b")], 2, _ran(0, "", "b")),
    ([_ran(1, "a", "b"), _ran(1, "b", ""), _ran(0, "", "b")], 2, _ran(1, "a", "")),
    ([_ran(1, "a", ""), _STOP], 2, (124, {"timed_out": 1, "failed_ids": ["a"]})),
    ([_EMPTY], 1, _EMPTY),
])
def test_every_retry_counts_against_the_budget_and_the_wall(tmp_path, monkeypatch, runs, retries, final):
    todo = iter(runs)

    def once(file, args, *_a):
        assert args[:2] == ["-k", "chunk"]
        rc, summary = next(todo)
        return file, rc, f"rc {rc}", summary, 1.0

    monkeypatch.setattr(runner, "_run_one_file_once", once)
    monkeypatch.setattr(runner, "_FLAKY_RESULTS", [])
    _file, rc, output, summary, wall = runner._run_one_file(tmp_path / "test_x.py", ["-k", "chunk"], tmp_path, 9.0, retries)
    assert (rc, summary) == final and wall == len(runs) and next(todo, None) is None
    assert f"rc {rc}" in output
    assert bool(runner._FLAKY_RESULTS) == (rc == 0 and len(runs) > 1)
