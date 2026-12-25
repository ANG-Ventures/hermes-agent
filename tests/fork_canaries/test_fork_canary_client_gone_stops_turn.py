"""Fork canary: the turn of a killed dashboard, desktop or TUI client on the GATEWAY path.

2026-07-05: a kill -9'd client left about 20 turns running with nobody listening, and they wedged the dashboard (INV-7,
docs/desktop/2026-07-04-dashboard-process-isolation-PRD.md). The 2026-12-22 parity merge moved those clients to the
gateway's session authority, whose rule was "interactive sessions keep running detached"; the only registered tests
drove the standalone TUI server and stayed green. The fork's rule since 2026-10-03: a busy turn runs on, one idle for
``dashboard.ws_orphan_activity_stale_s`` is stopped.

The gateway API, the turn, the clients and the SIGKILL are real (``_client_gone_peer.py``); only the model is a stand-in,
and it holds every turn open far longer than the canary waits. A held call keeps the turn's activity clock fresh, so
every case sets stale 0 (stop at the grace) except ``busy``, which keeps the default 600.

RED: drop the ``arm_client_gone_stop`` calls in ``gateway/session_controls.py::AuthorityConnection._teardown``.
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.fixtures.child_env import hermes_child_env

pytestmark = [pytest.mark.skipif(sys.platform == 'win32', reason='SIGKILL'), pytest.mark.spawns_gateway_lookalike]


@pytest.fixture(scope='module')
def cases(tmp_path_factory):
    home = tmp_path_factory.mktemp('client-gone')
    env = hermes_child_env(('PATH', 'LANG', 'TZ'))
    env.update(HOME=str(home), HERMES_HOME=str(home), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    run = subprocess.run([sys.executable, str(Path(__file__).with_name('_client_gone_peer.py'))], cwd=home, env=env,
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=280, check=False)
    got = json.loads((home / 'receipt.json').read_text()) if (home / 'receipt.json').exists() else {}
    assert run.returncode == 0, json.dumps(got, indent=1) + run.stderr[-4000:]
    return got


@pytest.mark.parametrize('source', ['gui', 'tui'])
def test_a_killed_client_stops_its_turn_and_a_new_client_can_go_on(cases, source):
    got = cases[source]
    assert got['turn'] == ['terminal', 'interrupted'], got
    assert got['cause'] == 'client_gone', got  # a person's Stop records none
    assert got['end_reason'] == 'ws_orphan_reap', got  # ended, resumable
    assert got['back'] == {'running': False, 'submit': None, 'answered': True}, got


def test_its_queued_message_waits_for_the_person_and_its_background_process_runs_on(cases):
    got = cases['queued']
    assert got['turn'] == ['terminal', 'interrupted'], got
    assert got['waiting'][0] == 'queued' and not got['waiting_ran'], got  # not run unread, not dropped
    assert got['background_alive'], got
    assert got['back']['answered'] and got['waiting_ran_after'], got


def test_a_busy_turn_runs_on_without_its_client(cases):
    assert cases['busy'] == {'turn': ['started', None], 'checking': True}, cases['busy']


@pytest.mark.parametrize('case', ['watched', 'returned'])
def test_a_turn_someone_still_reads_is_not_stopped(cases, case):
    """``watched``: a second client was attached all along. ``returned``: a page reload, back inside the grace."""
    assert cases[case]['turn'] == ['started', None], cases[case]
