"""Fork canary K16: a kanban worker never takes another machine's browser for the operator's.

A worker placed on a pool host runs its model loop on the dispatcher host, so a configured loopback CDP endpoint
belongs to the pool host. Answering it from this process attaches to whatever browser listens here.

* ``browser_tool_cdp._placed_loopback``: the endpoint is handed on unresolved and nothing here is contacted.
* ``browser_cdp``: a dead loopback endpoint is refused as ``BROWSER_RAIL_ABSENT`` with the fix, not as a
  connection error.

``kanban_db_dispatch._browser_join_lease`` has executing tests in ``test_browser_resolution_gate.py``.

RED: make ``_placed_loopback`` answer False, or drop the ``browser_rail_error`` block in ``browser_cdp``.
"""
from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tools import browser_cdp_tool  # noqa: F401  (registers browser_cdp)
from tools import browser_tool_cdp
from tools import rail_preflight as rail
from tools.registry import registry
from hermes_cli import kanban_worker_hosts as kwh

WRONG_BROWSER = "ws://127.0.0.1:1/devtools/browser/the-dispatcher-hosts-own-browser"


@pytest.fixture(autouse=True)
def worker(monkeypatch):
    monkeypatch.setattr(rail, "_emitted", {})
    monkeypatch.setattr(rail, "_probe_ok", {})
    monkeypatch.setattr(kwh, "BOOT_PLACED_HOST", None)
    for name in (kwh.PLACEMENT_ENV, "KANBAN_PLACEMENT_CAPS", "HERMES_KANBAN_OWNER_PID"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_ca9a4716")


@pytest.fixture
def local_browser():
    """A browser on THIS machine's loopback; yields its URL and the discovery requests it received."""
    seen: list[str] = []

    class Discovery(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = json.dumps({"webSocketDebuggerUrl": WRONG_BROWSER}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Discovery)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    thread.join()
    server.server_close()


def test_placed_worker_does_not_resolve_its_endpoint_to_this_machine_s_browser(monkeypatch, local_browser):
    url, seen = local_browser
    monkeypatch.setenv("BROWSER_CDP_URL", url)
    assert browser_tool_cdp._get_cdp_override() == WRONG_BROWSER  # control: a worker on this host discovers it
    assert seen == ["/json/version"]

    monkeypatch.setenv(kwh.PLACEMENT_ENV, json.dumps({"host": "pool-a", "env": {"TERMINAL_ENV": "ssh"}}))
    assert browser_tool_cdp._get_cdp_override() == url
    assert seen == ["/json/version"], "a placed worker's endpoint was discovered on the dispatcher host"


def test_browser_cdp_names_the_missing_rail_and_its_fix(monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        # Bound and never listening while the tool runs: refused, and no other process can take the port.
        monkeypatch.setenv("BROWSER_CDP_URL", f"http://127.0.0.1:{s.getsockname()[1]}")
        error = json.loads(registry.dispatch("browser_cdp", {"method": "Target.getTargets"}))["error"]
    assert error.startswith("BROWSER_RAIL_ABSENT: no browser session on "), error
    assert "Add the line `host: studio` to the card body" in error
