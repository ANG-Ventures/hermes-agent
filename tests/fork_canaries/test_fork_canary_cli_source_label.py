"""Fork canary: ``hermes chat --source <own label>`` is served, and the session row keeps the label.

Fleet jobs tag their CLI runs with a label of their own so their rows can be told apart: the Codex health
probe runs ``hermes -p <profile> chat -Q --source codex-health-probe -q ping`` and hermes-home's
``prune-ping-probes.py`` finds its sessions by that source. The 2026-12-22 parity merge brought upstream's
client check, which refuses every source outside the gateway's advertised surfaces, so the probe failed on
every run while Codex served (t_2534434b). The gateway itself took such a label again since #1336
(``gateway.session_policy.client_label``); only the CLI still refused it, in two places:
``hermes_cli/gateway_session_store.py`` (the classic CLI) and ``hermes_cli/gateway_chat.py`` (the thin
client behind ``--format stream-json`` and ``--safe-mode``). These tests run the real CLI against a
real gateway and read the stored row.

Registered in ``docs/sync/fork-features.json`` ("hermes chat --source takes a caller's own label").
"""
from contextlib import closing
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time

import pytest

from tests.fixtures.child_env import hermes_child_env
from tests.gateway.fixtures.local_recovery_probe import Model
from tests.gateway.test_normal_runtime_boot import control

pytestmark = pytest.mark.platforms("linux")
LABEL = "codex-health-probe"
# --source -> stored label. Upstream's own rule: this case is green without the fork's change too.
SURFACE_ROWS = {None: "oneshot", "tool": "tool", "oneshot": "oneshot", "cli": "local", "tui": "local", "gui": "local"}


class _Gateway:
    def __init__(self, base):
        self.root = Path(__file__).resolve().parents[2]
        self.home, self.user, self.work = base / "state", base / "user", base / "work"
        for path in (self.home, self.user, self.work):
            path.mkdir(mode=0o700)
        self.peer = ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.peer.requests, self.peer.blocked, self.peer.release = [], threading.Event(), threading.Event()
        threading.Thread(target=self.peer.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{self.peer.server_port}/v1"
        (self.home / "config.yaml").write_text(json.dumps({
            "gateway": {"multiplex_profiles": False},
            "model": {"provider": "custom", "default": "label-model", "base_url": url},
            "auxiliary": {"title_generation": {"enabled": False}}}))
        self.env = hermes_child_env(("PATH", "LANG", "TZ"))
        self.env.update(HOME=str(self.user), USERPROFILE=str(self.user), HERMES_HOME=str(self.home),
                        PYTHONPATH=str(self.root), PYTHONUNBUFFERED="1", OPENAI_API_KEY="loopback-only",
                        OPENAI_BASE_URL=url)
        with (self.home / "gw.log").open("w") as log:
            self.daemon = subprocess.Popen([sys.executable, "-m", "gateway.run"], cwd=self.root, env=self.env,
                                           stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)

    def wait_ready(self):
        deadline, desc = time.monotonic() + 50, {}
        while self.daemon.poll() is None and time.monotonic() < deadline and desc.get("state") != "ready":
            try:
                desc = control(self.home, "identify")
            except (OSError, ValueError):
                time.sleep(.1)
        assert desc.get("state") == "ready", (self.home / "gw.log").read_text()

    def chat(self, *args):
        return subprocess.run([sys.executable, "-m", "hermes_cli.main", "chat", *args], cwd=self.work, env=self.env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=50, check=False)

    def rows(self):
        with closing(sqlite3.connect(f"file:{self.home / 'state.db'}?mode=ro", uri=True)) as db:
            return dict(db.execute("select id, source from sessions"))

    def stop(self):
        if self.daemon.poll() is None:
            self.daemon.send_signal(signal.SIGINT)
            try:
                self.daemon.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.daemon.kill()
                self.daemon.wait(timeout=5)
        self.peer.shutdown()
        self.peer.server_close()


@pytest.fixture(scope="module")
def gateway(tmp_path_factory):
    served = _Gateway(tmp_path_factory.mktemp("source-label"))
    try:
        served.wait_ready()
        yield served
    finally:
        served.stop()


def _created(gateway, *args):
    before = gateway.rows()
    run = gateway.chat(*args)
    after = gateway.rows()
    return run, {sid: source for sid, source in after.items() if sid not in before}


def test_the_codex_probes_command_runs_and_its_row_keeps_the_label(gateway):
    run, new = _created(gateway, "-Q", "--source", LABEL, "-q", "ping")
    assert run.returncode == 0 and run.stdout.strip() == "RECOVERY_ACK_ping", run
    assert list(new.values()) == [LABEL], new
    # Resuming with the same command line is the same session, not a changed launch.
    sid = next(iter(new))
    run, new = _created(gateway, "-Q", "--source", LABEL, "--resume", sid, "-q", "again")
    assert run.returncode == 0 and "RECOVERY_ACK_again" in run.stdout and new == {}, (run, new)


def test_the_thin_client_takes_the_label_too(gateway):
    run, new = _created(gateway, "--format", "stream-json", "--source", LABEL, "-q", "streamed")
    assert run.returncode == 0, run
    assert json.loads(run.stdout.splitlines()[-1])["text"] == "RECOVERY_ACK_streamed", run
    assert list(new.values()) == [LABEL], new


def test_a_surface_name_keeps_upstreams_row_label(gateway):
    for source, stored in SURFACE_ROWS.items():
        run, new = _created(gateway, "-Q", *(["--source", source] if source else []), "-q", "surface")
        assert run.returncode == 0 and list(new.values()) == [stored], (source, run, new)


@pytest.mark.parametrize("extra", [("-Q",), ("--format", "stream-json")], ids=["classic", "thin"])
@pytest.mark.parametrize("bad", ["", "x" * 25, "Not A Label", "telegram"],
                         ids=["empty", "over-long", "alphabet", "platform"])
def test_a_label_the_gateway_cannot_store_is_refused_with_the_rule(gateway, bad, extra):
    run, new = _created(gateway, *extra, "--source", bad, "-q", "refused")
    said = " ".join((run.stdout + run.stderr).split())  # the CLI wraps its message
    assert run.returncode != 0 and new == {}, (run, new)
    assert repr(bad) in said and "up to 24 characters" in said, run
