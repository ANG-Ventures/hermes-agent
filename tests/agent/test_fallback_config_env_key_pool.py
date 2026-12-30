"""A healthy fallback whose only credential is its ``providers:`` entry's env key is used when the primary refuses
connections, although auth.json holds a keyless ``env:VAR`` row for it (t_57968be4). Real HTTP, real pool."""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from agent.credential_persistence import fingerprint_secret_value
from agent.credential_pool import load_pool
from agent.fallback_cooldown import _candidate_pool_exhausted
from run_agent import AIAgent

KEY = "made-up-credit-lane-key-0001"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        status, kind, payload = 404, "application/json", "{}"
        if self.path == "/face/lane/anthropic/v1/messages":
            self.server.keys.append(self.headers.get("x-api-key") or self.headers["Authorization"].removeprefix("Bearer "))
            message = {"id": "m", "type": "message", "role": "assistant", "model": body["model"], "content": [],
                       "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}
            events = [{"type": "message_start", "message": message},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "from the lane"}},
                      {"type": "content_block_stop", "index": 0},
                      {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                       "usage": {"output_tokens": 1}},
                      {"type": "message_stop"}]
            status, kind = 200, "text/event-stream"
            payload = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload.encode())


@pytest.fixture
def lane(tmp_path, monkeypatch):
    """``lane(entry, **row)`` writes a home whose fallback has ``entry`` in its config and ``row`` in its stored pool row."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.keys = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with socket.socket() as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        server.dead = f"http://127.0.0.1:{probe.getsockname()[1]}"
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("LANE_KEY", KEY)
    monkeypatch.delenv("OLD_LANE_KEY", raising=False)

    def configure(entry=None, **row):
        (home / "config.yaml").write_text(yaml.safe_dump({
            "model": {"provider": "main-lane", "default": "m"}, "agent": {"api_max_retries": 1},
            "fallback": {"local_relay_restart_wait_s": 0},  # the dead primary stays dead
            "providers": {
                "main-lane": {"base_url": server.dead, "api_key": "test-key", "api_mode": "anthropic"},
                "credit-lane": {"base_url": f"http://127.0.0.1:{server.server_address[1]}/face/lane/anthropic",
                                "key_env": "LANE_KEY", "api_mode": "anthropic", **(entry or {})}}}))
        (home / "auth.json").write_text(json.dumps({"version": 1, "credential_pool": {"credit-lane": [
            {"id": "row1", "label": "LANE_KEY", "auth_type": "api_key", "priority": 0, "source": "env:LANE_KEY",
             "secret_fingerprint": fingerprint_secret_value(KEY), **row}]}}))
        return server

    yield configure
    server.shutdown()
    server.server_close()


BENCHED = {"last_status": "exhausted", "last_error_code": 402, "last_error_reset_at": time.time() + 10 * 86400}
DEAD = {"last_status": "dead", "last_error_code": 401}
RETIRED = {"source": "env:OLD_LANE_KEY"}  # stored for a variable the entry no longer names: nothing can fill it


@pytest.mark.parametrize("row", [{}, RETIRED, {**RETIRED, **BENCHED}, {**RETIRED, **DEAD}])
def test_a_refusing_primary_falls_back_to_the_env_key_lane(lane, row):
    server = lane(last_status_at=time.time(), **row)
    agent = AIAgent(api_key="test-key", base_url=server.dead, provider="main-lane", model="m",
                    api_mode="anthropic_messages", quiet_mode=True, skip_context_files=True, skip_memory=True,
                    enabled_toolsets=[], fallback_model=[{"provider": "credit-lane", "model": "m"}])
    assert agent.run_conversation("hello")["final_response"] == "from the lane"
    assert set(server.keys) == {KEY}


def test_the_stored_row_gets_the_entrys_key_in_memory_only(lane, tmp_path):
    lane()
    assert load_pool("credit-lane").select().runtime_api_key == KEY
    assert KEY not in (tmp_path / "home" / "auth.json").read_text()


@pytest.mark.parametrize("entry", [{"key_cmd": "echo minted"}, {"api_key": "made-up-inline-key-0002"}])
def test_the_stored_row_does_not_hide_a_credential_the_entry_prefers(lane, entry):
    lane(entry)
    assert load_pool("credit-lane").select() is None


@pytest.mark.parametrize("status", [BENCHED, DEAD])
def test_a_benched_env_key_lane_is_still_skipped(lane, status):
    lane(last_status_at=time.time(), **status)
    assert _candidate_pool_exhausted(None, "credit-lane", "m") is True
