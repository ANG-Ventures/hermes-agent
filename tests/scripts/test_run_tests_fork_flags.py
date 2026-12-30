"""Fork behaviour of the test runner that upstream's runner lacks (parity slice 3, NO-GUARD lines of lane 24)."""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from scripts.run_tests_parallel import _load_durations
from tests.scripts.test_run_tests_parallel import _probe_root

ROOT = Path(__file__).resolve().parents[2]


def _run(tmp_path, *args, **env):
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_TEST_", "CI_TEST_"))}
    # A nested runner must not wait for a machine-wide slot: this file already holds one.
    clean["HERMES_TEST_WORKER_SLOT"] = os.environ.get("HERMES_TEST_WORKER_SLOT", "nested")
    # A copy of the runner: it keeps its duration cache in its own checkout, which must not be this one.
    runner = _probe_root(tmp_path) / "scripts" / "run_tests_parallel.py"
    # An older run may have left entries for these very paths (pytest reuses its temp names): compare, not absence.
    cached = _load_durations(ROOT)
    ran = subprocess.run([sys.executable, str(runner), *args], cwd=tmp_path, env={**clean, **env},
                         capture_output=True, text=True, timeout=120)
    after = _load_durations(ROOT)
    assert [after.get(a) for a in args] == [cached.get(a) for a in args]
    return ran


def _file(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def test_junit_dir_runs_each_file_whole(tmp_path):
    files = [_file(tmp_path, f"test_{n}.py", "def test_ok():\n    pass\n") for n in ("one", "two")]
    ran = _run(tmp_path, "--junit-dir", str(tmp_path / "junit"), "--pooled", "-j", "2", *files)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "--pooled and --split-over ignored" in ran.stderr
    assert len(list((tmp_path / "junit").glob("*.xml"))) == 2


def test_a_silent_file_is_killed_at_the_idle_timeout(tmp_path):
    slow = _file(tmp_path, "test_silent.py", "import time\n\ndef test_silent():\n    time.sleep(60)\n")
    started = time.monotonic()
    ran = _run(tmp_path, "-j", "1", slow, CI_TEST_IDLE_TIMEOUT="3")
    assert ran.returncode != 0 and "test_silent.py" in ran.stdout
    assert time.monotonic() - started < 55  # the test alone sleeps 60 s


@pytest.mark.parametrize("name", ["HERMES_TEST_WORKERS_FORCE", "CI_TEST_IDLE_TIMEOUT"])
def test_the_clean_environment_forwards_the_runner_knob(name):
    script = (ROOT / "scripts" / "run_tests.sh").read_text(encoding="utf-8")
    loop = script[script.index("for _test_var in"):script.index("; do", script.index("for _test_var in"))]
    assert name in loop.split()
