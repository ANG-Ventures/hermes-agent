"""A profile with ``compression.in_place: false`` chats on a pool computer: the setting is refused where the agent reads
it (``refuse_compaction_rotation``), so the session id the lease covers stays the chat's through a compaction."""
import asyncio
import threading
from http.server import ThreadingHTTPServer

import yaml

from fabric.session import host as session_host
from hermes_cli.kanban_loop_stub import derive_config
from tests.fabric.test_session_host import SID, grant, home_store, off_host, process
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session
from tests.gateway.test_worker_compression_admission import OverflowModel

PAIRS = 6


class PoolComputer:
    """``SessionHosts`` with the real session process and its agent behind it, in this process: no ssh."""

    def __init__(self, here, monkeypatch):
        self.here, self.monkeypatch = here, monkeypatch

    @staticmethod
    def gateway_only(_home, _session_id, has_history, _grew=None):
        return has_history

    async def run(self, config, _store, _key, *, session_id, message, context_prompt, chat, **_turn):
        import gateway.run
        derived = derive_config(config)         # what the gateway sends the pool computer
        (self.here.home / "config.yaml").write_text(yaml.safe_dump(derived), encoding="utf-8")
        self.monkeypatch.setenv("HERMES_HOME", str(self.here.home))
        self.monkeypatch.setattr(gateway.run, "_load_gateway_config", lambda: derived)
        await asyncio.to_thread(self.here.turn, {
            "session_id": session_id, "grant": grant("host-a", 1), "turn": "t1", "message": message,
            "context_prompt": context_prompt, "chat": chat})
        asked = dict(self.here.link.asked)
        return {"host": "host-a", "epoch": 1, **asked["done"]["result"],
                "final_response": asked.get("frame", {}).get("action", {}).get("content", "")}


def test_a_profile_with_in_place_false_runs_on_a_pool_computer_and_compacts_in_place(tmp_path, monkeypatch):
    here = process(tmp_path)
    here.link.request = lambda op, **fields: here.link.asked.append((op, fields)) or {"success": True, "held": {SID: ""}}
    monkeypatch.setattr(session_host, "arrive", lambda *_a, **_k: False)
    store = home_store(here)
    seed_session(store, SID, "discord")
    seed_messages(store, SID, *({"role": role, "content": f"{role} {n} " + "historical detail " * 700}
                                for n in range(PAIRS) for role in ("user", "assistant")))
    peer = ThreadingHTTPServer(("127.0.0.1", 0), OverflowModel)
    peer.requests, peer.blocked, peer.release = [], threading.Event(), threading.Event()
    peer.release.set()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{peer.server_port}/v1"
    monkeypatch.setenv("OPENAI_API_KEY", "loopback-only")
    monkeypatch.setenv("OPENAI_BASE_URL", url)
    try:
        _key, result = off_host(tmp_path, monkeypatch, PoolComputer(here, monkeypatch), config={
            "model": {"provider": "custom", "default": "original", "base_url": url, "context_length": 64000},
            "auxiliary": {"title_generation": {"enabled": False},
                          "compression": {"provider": "custom", "model": "summary", "base_url": url,
                                          "context_length": 1000000}},
            "compression": {"protect_first_n": 1, "protect_last_n": 2, "threshold_tokens": 14000, "in_place": False},
            "platform_toolsets": {"cli": []}})
        here._close_agent(SID)
    finally:
        peer.shutdown()
        peer.server_close()
    assert result["final_response"].startswith("ACK_"), result
    assert not result.get("failed") and result["session_id"] == SID
    assert any(request.get("model") == "summary" for request in peer.requests), "no compaction ran"
    with raw_holder(store)._read_ctx() as conn:
        sessions = conn.execute("SELECT id, parent_session_id FROM sessions").fetchall()
        [archived] = conn.execute("SELECT count(*) FROM messages WHERE active = 0 AND compacted = 1").fetchone()
    assert [tuple(row) for row in sessions] == [(SID, None)]
    assert archived > 0
