"""A voice session created just after a gateway restart has the MCP tools (t_e6258634).

Topology of the live case: a named profile with its own gateway (``gateway.standalone: true``), a
``hermes serve`` beside it that relays ``/api/ws``, and one HTTP MCP server. After the gateway registered the
tools, its boot listing of Cloud machines entered the default profile's scope, which turned on profile-scoped
lookups process-wide while the connection stayed under its unscoped key. Every session had no MCP tools until
the periodic reconcile connected the server a second time (60-120 s). Real processes; ``tools[]`` is read from
the request the model received.
"""

from __future__ import annotations

import re
import secrets
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest
import yaml
from websockets.sync.client import connect

from tests.e2e.core.chaos._helpers import hermetic_env, kill_tagged, new_tag, python_exe, write_chaos_home
from tests.e2e.core.mcp_plugins._helpers import HttpMcpServer, http_server_cfg, tool_name, tool_names
from tests.e2e.core.serve_ownership.test_serve_session_ownership import BOOT_S, _identify, _poll, _rpc, _until
from tests.fakes.fake_llm_provider import FakeLLMServer, Text

pytestmark = [pytest.mark.platforms("linux"), pytest.mark.spawns_gateway_lookalike]

HOUSE_TOOL = tool_name("scheduler", "ro_probe")
WAIT_BOUND_S = 5


class Rig:
    """One standalone profile gateway plus the ``serve`` that relays to it."""

    def __init__(self, root: Path) -> None:
        self.root, self.tag = root, new_tag()
        self.model = FakeLLMServer(lambda _record: Text("4"))
        self.model.start()
        self.home, default_home = write_chaos_home(
            root, self.model.base_url, extra="auxiliary:\n  title_generation:\n    enabled: false\n")
        self.profile = default_home / "profiles" / "clanker"
        self.profile.mkdir(parents=True)
        (self.profile / ".env").write_text((default_home / ".env").read_text(encoding="utf-8"), encoding="utf-8")
        self.config = yaml.safe_load((default_home / "config.yaml").read_text(encoding="utf-8"))
        self.log, self.token, self.port = root / "procs.log", secrets.token_urlsafe(24), 0
        self.out = open(self.log, "wb")
        self.procs: list[subprocess.Popen] = []

    def spawn(self, *argv: str) -> subprocess.Popen:
        env = hermetic_env(self.home, self.profile, self.tag)
        for key in ("NOTIFY_SOCKET", "INVOCATION_ID", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                    "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS"):
            env.pop(key, None)
        # Fake HOME, private lock dir: the developer's live gateway is never seen, so the shadow-cwd guard is moot.
        env.update(HERMES_GATEWAY_LOCK_DIR=str(self.root / "locks"), HERMES_GATEWAY_MAX_STARTS="0",
                   HERMES_ALLOW_SHADOW_CWD="1", HERMES_DASHBOARD_SESSION_TOKEN=self.token)
        proc = subprocess.Popen([python_exe(), "-m", "hermes_cli.main", *argv], cwd=str(self.home), env=env,
                                stdin=subprocess.DEVNULL, stdout=self.out, stderr=subprocess.STDOUT)
        self.procs.append(proc)
        return proc

    def boot(self, mcp_url: str) -> None:
        self.config.update(
            mcp_servers={"scheduler": http_server_cfg(mcp_url)}, gateway={"standalone": True},
            platform_toolsets={"cli": ["web", "skills", "todo", "scheduler"]},
            tools={"tool_search": {"enabled": "off"}}, mcp_discovery_timeout=WAIT_BOUND_S)
        (self.profile / "config.yaml").write_text(yaml.safe_dump(self.config, sort_keys=False), encoding="utf-8")
        self.gateway = self.spawn("gateway", "run", "--quiet")
        _poll(lambda: _identify(self.profile), BOOT_S, "gateway ready", self.log)
        self.spawn("serve", "--isolated", "--host", "127.0.0.1", "--port", "0")
        self.port = int(_poll(lambda: (m := re.search(rb"backend listening on [\d.]+:(\d+)", self.log.read_bytes()))
                              and m.group(1), BOOT_S, "serve port", self.log))

    def agent_log(self) -> str:
        path = self.profile / "logs" / "agent.log"
        return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""

    def restart_gateway(self) -> None:
        self.gateway.send_signal(signal.SIGTERM)
        self.gateway.wait(timeout=60)
        self.gateway = self.spawn("gateway", "run", "--quiet")

    def first_turn_tools(self) -> set[str]:
        """Tools the model is offered on the first turn of a new session created through serve."""
        seen = len(self.model.main_requests())
        with connect(f"ws://127.0.0.1:{self.port}/api/ws?token={self.token}", open_timeout=90, max_size=None) as ws:
            sid = _rpc(ws, 1, "session.create", {"source": "clanker-warm-client", "title": "t"})["session_id"]
            _rpc(ws, 2, "prompt.submit", {"session_id": sid, "text": "two plus two"})
            _until(ws, lambda m: (m.get("params") or {}).get("type") in {"message.complete", "error"})
        requests = self.model.main_requests()[seen:]
        assert requests, "the turn never reached the model"
        return tool_names(requests[0])

    def stop(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.send_signal(signal.SIGTERM)
        for proc in self.procs:
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)
        kill_tagged(self.tag)
        self.out.close()
        self.model.stop()


@pytest.fixture
def rig(tmp_path: Path):
    r = Rig(tmp_path)
    try:
        yield r
    finally:
        r.stop()


@pytest.mark.slow_test(180, reason="the live fault lasted 60-120 s after registration; samples at 1, 20 and 60 s")
def test_sessions_after_a_gateway_restart_have_the_mcp_tools(rig: Rig) -> None:
    server = HttpMcpServer(rig.root, rig.tag).start()
    try:
        rig.boot(server.url)
        booted = rig.agent_log().count("MCP: registered")
        rig.restart_gateway()
        _poll(lambda: rig.agent_log().count("MCP: registered") > booted, BOOT_S, "tools registered again", rig.log)
        registered = time.monotonic()
        missing = []
        for offset in (1, 20, 60):
            # health: allow HX013 -- the age of the gateway is the property under test
            time.sleep(max(0.0, registered + offset - time.monotonic()))
            at = time.monotonic() - registered
            tools = rig.first_turn_tools()
            if HOUSE_TOOL not in tools:
                missing.append(f"+{at:.0f}s: {sorted(tools)}")
        assert not missing, "sessions without the MCP tools: " + "; ".join(missing)
    finally:
        server.stop()


def test_an_unreachable_mcp_server_delays_the_first_turn_by_a_bound_and_is_named(rig: Rig) -> None:
    with socket.create_server(("127.0.0.1", 0)) as silent:  # accepts the connection, never answers
        rig.boot(f"http://127.0.0.1:{silent.getsockname()[1]}/mcp")
        started = time.monotonic()
        tools = rig.first_turn_tools()
        took = time.monotonic() - started
    assert "web_search" in tools and HOUSE_TOOL not in tools
    assert took < WAIT_BOUND_S + 15, f"the first turn took {took:.1f}s"
    named = [line for line in rig.agent_log().splitlines() if "starts without the tools of MCP server(s)" in line]
    assert len(named) == 1 and "scheduler" in named[0], named
