"""The Chrome launched on the real-profile copy dies with the Hermes that launched it, SIGKILL included."""

import os
import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from tests.browser.browser_launcher_fakes import kill_fake, pids, write_fake_chromium
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms("linux")

_OWNER = """
import sys, time
from tools import browser_tool
from tools.browser_tool_real_profile import _launch_real_profile_chrome, _terminate_real_profile_chrome
port, err = _launch_real_profile_chrome(sys.argv[1], sys.argv[2])
assert port, err
if sys.argv[3] == "stop":
    _terminate_real_profile_chrome()
    from hermes_cli import process_identity
    assert not process_identity._supervised_pgids
else:
    time.sleep(120)
"""


def _alive(pid):
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


# The fake Chrome is orphaned on purpose, so cleaning it up leaves this test's subtree.
@pytest.mark.live_system_guard_bypass
@pytest.mark.parametrize("end", ["sigkill", "stop"])
def test_chrome_dies_with_its_owner_and_a_normal_stop_releases_the_group(tmp_path, end):
    chrome = write_fake_chromium(tmp_path / "chrome")
    udd = tmp_path / "copy"
    udd.mkdir()
    env = dict(os.environ, HOME=str(tmp_path), HERMES_HOME=str(tmp_path / "home"),
               PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    owner = subprocess.Popen([sys.executable, "-c", _OWNER, str(chrome), str(udd), end], env=env,
                             stdin=subprocess.DEVNULL)
    launched = []
    try:
        wait_until(lambda: (udd / "DevToolsActivePort").exists(), timeout=60, what="the fake Chrome to be ready")
        launched = pids(udd, "launches")
        assert len(launched) == 1
        if end == "sigkill":
            assert _alive(launched[0])
            owner.kill()  # no atexit, no finally
            owner.wait(timeout=10)
        else:
            assert owner.wait(timeout=60) == 0
        wait_until(lambda: not _alive(launched[0]), timeout=15, what="the Chrome of the dead owner to exit")
    finally:
        if owner.poll() is None:
            owner.kill()
        for pid in launched:
            if _alive(pid):
                kill_fake(pid, chrome)
