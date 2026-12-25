"""``scripts/certify/dashboard_loop_certify.py`` against the gateway's own dispatcher (t_e031cabe).

The 2026-12-22 parity merge refused every request it sends: seed ``messages`` on ``session.create``, a submit
without a submission id, an interrupt without a generation, a second connection that never resumed, and an
unfenced DELETE. Its default mode ended at ``SEED FAILED`` and ``--client-gone`` failed before the kill.
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.fixtures.child_env import hermes_child_env

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='the harness selects on a pipe and sends SIGKILL')


def _certify(tmp_path, *argv):
    env = hermes_child_env(('PATH', 'LANG', 'TZ'))
    env.update(HOME=str(tmp_path), HERMES_HOME=str(tmp_path), PYTHONPATH=str(Path(__file__).resolve().parents[2]))
    run = subprocess.run([sys.executable, str(Path(__file__).parent / 'fixtures' / 'dashboard_certify_peer.py'), *argv],
                         cwd=tmp_path, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=200, check=False)
    receipt = tmp_path / 'receipt.json'
    got = json.loads(receipt.read_text()) if receipt.exists() else {}
    log = json.dumps(got, indent=1) + run.stderr[-3000:]
    assert run.returncode == 0 and got.get('report'), log
    return got, log


def test_the_load_run_drives_real_turns_and_leaves_no_session(tmp_path):
    got, log = _certify(tmp_path, '--sessions', '2', '--duration', '8', '--reads', '1')
    assert got['code'] == 0 and got['report']['tripped'] is False, log
    assert got['report']['turns_completed'] > 0 and got['report']['disposables_left'] == 0, log
    assert got['largest_prompt'] > 80_000, log  # the bulk context reached the model


def test_the_client_gone_run_passes_and_cleans_up(tmp_path):
    """With ``ws_orphan_activity_stale_s: 0`` the gateway stops the killed client's turn at the grace; the stand-in
    model holds it far longer than the timeout."""
    got, log = _certify(tmp_path, '--client-gone', '--client-gone-timeout', '15')
    assert got['code'] == 0 and got['report']['gate'] == 'PASS' and got['report']['kill_confirmed'], log
    assert got['report']['disposables_left'] == 0, log
