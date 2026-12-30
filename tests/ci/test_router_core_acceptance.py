"""acceptance.sh's spawn-site cases on a pull request that touches none of the allowlisted files."""
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CORE = ".github/router-core"
ALLOWLIST = "fleet/spawn-allowlist.json"
EXPIRED = "every allowlist row past its expiry is red"

pytestmark = pytest.mark.platforms("linux")  # the job runs on Linux only


def _git(repo, *args):
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", "-C", str(repo), *ident, *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def run_acceptance(tmp_path):
    """Run acceptance.sh in a small repo: the real lints, an allowlist with one dated row, one script no row names,
    and a last commit that edits only CONTRIBUTING.md. Returns (result, scans that could read the unnamed script)."""
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / CORE, repo / CORE, ignore=shutil.ignore_patterns("__pycache__"))
    row = {"path": "named.sh", "scope": "<top>", "kind": "ssh", "count": 1, "reason": "test", "expires": "2027-05-31"}
    (repo / ALLOWLIST).parent.mkdir()
    (repo / ALLOWLIST).write_text(json.dumps({"schema": 1, "sites": [row]}, indent=2) + "\n", encoding="utf-8")
    (repo / "named.sh").write_text("#!/usr/bin/env bash\nssh ci-box make\n", encoding="utf-8")
    (repo / "unnamed.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "CONTRIBUTING.md").write_text("one\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A", "-f")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "CONTRIBUTING.md").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "docs")

    log = tmp_path / "scans"
    log.touch()
    launcher = tmp_path / "launcher.py"  # $PYTHON: logs each lint run whose --root holds the unnamed script
    launcher.write_text(
        "import os, sys\n"
        "a = sys.argv[1:]\n"
        "if '--root' in a and os.path.exists(os.path.join(a[a.index('--root') + 1], 'unnamed.py')):\n"
        f"    open({str(log)!r}, 'a').write(' '.join(a) + '\\n')\n"
        "os.execv(sys.executable, [sys.executable, *a])\n",
        encoding="utf-8",
    )

    def run(event):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "LINT_SCOPE", "SPAWN_SITE_"))}
        env |= {"PYTHON": shlex.join([sys.executable, str(launcher)]), "GITHUB_EVENT_NAME": event}
        if event == "pull_request":
            env["BASE_SHA"] = base
        done = subprocess.run(["bash", str(repo / CORE / "acceptance.sh")], env=env, capture_output=True, text=True)
        return done, log.read_text(encoding="utf-8").splitlines()

    run.repo = repo
    return run


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_every_case_gives_its_rc_without_a_whole_tree_scan(run_acceptance, event):
    done, whole_tree_scans = run_acceptance(event)
    assert done.returncode == 0, done.stdout + done.stderr
    assert f"ok   spawn-site: {EXPIRED} (rc 1)" in done.stdout
    # The job has 10 minutes and one whole-tree scan takes over a minute; the workflow's own step does the only one.
    assert whole_tree_scans == []


def test_expired_case_fails_when_the_lint_stops_reporting_expiry(run_acceptance):
    lint = run_acceptance.repo / CORE / "lint-spawn-site.py"
    text = lint.read_text(encoding="utf-8")
    check = 'dt.date.fromisoformat(r["expires"]) < today:\n            findings.append(f"{r[\'path\']}: {r[\'scope\']}'
    assert text.count(check) == 1
    lint.write_text(text.replace(check, check.replace("< today", "< dt.date.min")), encoding="utf-8")
    done, _ = run_acceptance("push")
    assert done.returncode == 1
    assert f"FAIL spawn-site: {EXPIRED} (rc 0, want 1)" in done.stdout
