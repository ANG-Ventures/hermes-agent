"""The drain probe's admin call to its scratch relay (t_ae096cd0).

The relay requires X-Pool-Admin-Token to equal its token file. The probe sent none, so every weekly
run from 2026-12-09 died on a 403 before the turn started, and the page showed a traceback.
"""

import http.server
import importlib.util
import json
import stat
import threading
from pathlib import Path

import pytest

PROBE = Path(__file__).resolve().parents[2] / "scripts" / "relay_drain_e2e_probe.py"


class _Running:
    @staticmethod
    def poll():
        return None


@pytest.fixture
def relay(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("relay_drain_e2e_probe", PROBE)
    rig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rig)
    monkeypatch.setattr(rig, "USER_HOME", tmp_path / "user")
    real = tmp_path / "user/.hermes/var/claude-pool/admin-token"
    real.parent.mkdir(parents=True)
    real.write_text("the-pools-real-token", encoding="utf-8")
    monkeypatch.setenv("POOL_ADMIN_TOKEN_FILE", str(real))
    work = tmp_path / "work"
    work.mkdir()
    relay = rig.ScratchRelay(0, work, work / "registry.json")
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        """The relay's check: one token header, equal to the file its env names."""

        def do_POST(self):
            want = Path(relay.env["POOL_ADMIN_TOKEN_FILE"]).read_text(encoding="utf-8").strip()
            got = self.headers.get("X-Pool-Admin-Token")
            seen.append(got)
            ok = got == want
            body = {"draining_for_deploy": True} if ok else {"error": "invalid pool admin token"}
            raw = json.dumps(body).encode()
            self.send_response(200 if ok else 403)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    relay.port, relay.proc, relay.seen = server.server_address[1], _Running(), seen
    yield relay
    server.shutdown()
    server.server_close()


def test_admin_sends_the_scratch_relays_own_token(relay):
    assert relay.admin("deploy-drain", ttl_s=60) == {"draining_for_deploy": True}
    token_file = Path(relay.env["POOL_ADMIN_TOKEN_FILE"])
    assert token_file.parent == relay.workdir
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert relay.seen == [relay.admin_token] and relay.admin_token != "the-pools-real-token"


def test_a_refusal_carries_the_relays_reason(relay):
    relay.admin_token = "wrong"
    with pytest.raises(SystemExit, match="deploy-drain.*403.*invalid pool admin token"):
        relay.admin("deploy-drain", ttl_s=60)
