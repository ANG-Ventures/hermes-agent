"""Cron script jobs on native Windows (``hermes cron create --script`` + ``hermes cron run``).

A no-agent script job runs its script through an interpreter picked by extension and
delivers stdout as the job result. ``hermes cron run <id>`` executes it synchronously
through ``cron.scheduler.run_job`` (the ticker's code path) when no gateway owns the store.

The ``.sh`` case launches Hermes with the PATH a NATIVE Windows process has (Start menu,
Scheduled Task, Desktop): Git's ``cmd`` dir only, no ``Git\\bin`` / ``Git\\usr\\bin``, so
the only ``bash`` a bare PATH lookup finds is the WSL stub in System32 (or none). Git for
Windows is installed at its standard location the whole time, which is exactly the host
the canonical resolver (``tools/environments/local.py::_find_bash``) handles.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path

import pytest

from cron.runtime_state import merged_jobs
from tests.e2e.core._pending_fixes import known_gate
from tests.e2e.core.windows._helpers import KnownBugSymptom, WinHome, expect, hermes, make_home, nonce

pytestmark = [pytest.mark.platforms("windows"), pytest.mark.integration]

# key -> (the bug's own failure signature, "#issue reason"); see _pending_fixes.known_failure.
KNOWN: dict[str, tuple[str, str]] = {
    "sh_script": (r"^bare PATH lookup finds (None|'[^']*(?i:system32|windowsapps)[^']*'); job status",
                  "#120504 cron .sh scripts resolve bash via bare PATH lookup (WSL stub), not Git Bash"),
}

_JOB_ID = re.compile(r"Created job: (\S+)")
# Hosted 4-vCPU Windows after t_e48a44b2, #763 probe jobs 147391744005 / 147404645579: `cron create`
# 13.6 / 9.9 s. Pre-fix it was 42.8-43.5 s (two 16.6 s Get-CimInstance scans); 25 s still trips if
# even one CIM scan comes back on top of the slower sample (13.6 + 16.6 s).
_CREATE_BUDGET_S = 25


def _native_process_path() -> str:
    """PATH minus every directory that ships a real bash.exe (Git\\bin, Git\\usr\\bin, MSYS2...);
    System32 (with its WSL stub, when the feature is present) stays, as for a native process."""
    kept = []
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        norm = os.path.normcase(os.path.normpath(entry)) if entry else ""
        if not entry:
            continue
        stub_dir = "system32" in norm or "windowsapps" in norm
        if not stub_dir and os.path.isfile(os.path.join(entry, "bash.exe")):
            continue
        kept.append(entry)
    system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    if not any(os.path.normcase(os.path.normpath(e)) == os.path.normcase(system32) for e in kept):
        kept.append(system32)
    return os.pathsep.join(kept)


def _run_script_job(home: WinHome, script: str, env_extra: dict[str, str] | None = None) -> tuple[dict, str, float, float]:
    """Create + run a script job; returns (job, delivered output, `cron create` seconds, `cron run` seconds)."""
    started = time.monotonic()
    created = hermes(home, "cron", "create", "1d", "--name", "win-script", "--script", script,
                     "--no-agent", "--deliver", "local", cwd=home.profile, env_extra=env_extra)
    create_s = time.monotonic() - started
    match = _JOB_ID.search(created.stdout)
    assert created.returncode == 0 and match, created.tail()
    job_id = match.group(1)
    started = time.monotonic()
    ran = hermes(home, "cron", "run", job_id, cwd=home.profile, env_extra=env_extra)
    run_s = time.monotonic() - started
    # A synchronous failure exits 1 by contract ("Ran now: failed."); the caller judges it.
    assert ran.returncode in (0, 1) and "Ran now:" in ran.stdout, f"job did not run synchronously:\n{ran.tail()}"
    # Runtime fields (last_status, last_error) live in cron/runtime_state.db since t_94e91559;
    # jobs.json is a coalesced mirror a short-lived `cron run` exits before flushing.
    job = next(j for j in merged_jobs(home.hermes_home / "cron" / "jobs.json") if j["id"] == job_id)
    outputs = sorted((home.hermes_home / "cron" / "output" / job_id).glob("*.md"))
    return job, outputs[-1].read_text(encoding="utf-8") if outputs else "", create_s, run_s


@pytest.mark.slow_test(
    40,
    reason="Hosted 4-vCPU Windows: measured body 20.5 / 12.9s (create 13.6 / 9.9s, run 6.9 / 3.0s; "
    "#763 jobs 147391744005, 147404645579); 40s stays below the 46.6-47.7s pre-t_e48a44b2 body",
)
def test_python_script_job_delivers_stdout(tmp_path: Path) -> None:
    started = time.monotonic()
    marker = nonce("PYJOB")
    home = make_home(tmp_path, "http://127.0.0.1:9/v1")  # no-agent: the model is never called
    scripts = home.hermes_home / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "report.py").write_text(f"import sys\nprint('{marker}', sys.platform)\n", encoding="utf-8")
    job, output, create_s, run_s = _run_script_job(home, "report.py")
    assert job["last_status"] == "ok", f"python script job failed: {job.get('last_error')}\n{output}"
    assert f"{marker} win32" in output, f"script stdout not delivered:\n{output}"
    body_s = time.monotonic() - started
    assert create_s < _CREATE_BUDGET_S, (
        f"`hermes cron create` took {create_s:.1f}s (budget {_CREATE_BUDGET_S}s; run {run_s:.1f}s, body {body_s:.1f}s): "
        "the gateway-liveness scan is slow again (t_e48a44b2: two 15s Get-CimInstance timeouts = 43s)")


def test_sh_script_job_runs_under_git_bash(tmp_path: Path) -> None:
    git_bash = Path(os.environ.get("ProgramFiles", r"C:\Program Files"), "Git", "bin", "bash.exe")
    assert git_bash.is_file(), f"precondition: Git for Windows installed at {git_bash}"
    marker = nonce("SHJOB")
    home = make_home(tmp_path, "http://127.0.0.1:9/v1")
    scripts = home.hermes_home / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "report.sh").write_bytes(f'#!/usr/bin/env bash\necho "{marker}" "$(uname -s)"\n'.encode())
    native_path = _native_process_path()
    job, output, _, _ = _run_script_job(home, "report.sh", env_extra={"PATH": native_path})
    bare = shutil.which("bash", path=native_path)
    with known_gate(KNOWN, "sh_script", raises=KnownBugSymptom):
        expect(job["last_status"] == "ok" and marker in output,
               f"bare PATH lookup finds {bare!r}; job status {job['last_status']!r}: {job.get('last_error')}\n{output}")
    assert "_NT-" in output, f".sh job ran, but not under Git Bash (MSYS/MinGW uname):\n{output}"
