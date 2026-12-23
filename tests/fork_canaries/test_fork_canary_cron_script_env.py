"""Fork canary: a cron script does not inherit the gateway's ``agent.process_env_files`` exports (audit S04).

Surface: ``cron/scheduler_script.py::_run_job_script`` (upstream's file) calling
``process_env_files.strip_overlay`` (fork-only). The gateway sources those files into its own environment at start
(git identity, a ``gh`` shim on PATH). Without the strip every scheduled script runs with the gateway's identity.
"""

from __future__ import annotations

import json
import os

import pytest

from tests.cron.test_cron_script import cron_env  # noqa: F401 -- fixture
from hermes_cli import process_env_files as pef


@pytest.fixture
def _overlay(monkeypatch):
    monkeypatch.setattr(pef, "_OVERLAY", {})
    before = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(before)


def test_a_script_child_gets_the_environment_from_before_the_overlay(cron_env, _overlay):  # noqa: F811
    """RED-PROVABLE: drop ``strip_overlay(env)`` from ``_run_job_script``: the script sees the gateway's shim
    directory first on PATH, and its git author. Or set ``env["PATH"] = "/usr/bin:/bin"`` after it: the script
    loses the PATH the gateway was started with."""
    from cron.scheduler_script import _run_job_script
    from hermes_cli.main import _apply_process_env_files

    shim = cron_env / "gateway-shim"
    lane = cron_env / "lane.sh"
    lane.write_text(f'export PATH="{shim}:$PATH"\nexport GIT_AUTHOR_NAME=gateway-bot\n', encoding="utf-8")
    (cron_env / "config.yaml").write_text(f"agent:\n  process_env_files:\n    - {lane}\n", encoding="utf-8")
    (cron_env / "scripts" / "probe.py").write_text(
        "import json, os\nprint(json.dumps([os.environ['PATH'], os.environ.get('GIT_AUTHOR_NAME')]))\n",
        encoding="utf-8")
    os.environ.pop("GIT_AUTHOR_NAME", None)
    # A fixed PATH: the host's own may hold managed Python directories, which script children lose on purpose.
    before = [str(cron_env / "operator-tools"), "/usr/bin", "/bin"]
    os.environ["PATH"] = os.pathsep.join(before)

    _apply_process_env_files()  # what the gateway does at start
    assert os.environ["GIT_AUTHOR_NAME"] == "gateway-bot", "the overlay never applied; the canary proves nothing"

    ok, out = _run_job_script("probe.py")
    assert ok, out
    path, author = json.loads(out)
    assert str(shim) not in path.split(os.pathsep) and author is None, (path, author)
    assert [p for p in path.split(os.pathsep) if p in before] == before, f"the script lost its own PATH: {path}"
