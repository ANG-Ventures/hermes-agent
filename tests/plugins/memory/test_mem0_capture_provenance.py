"""capture_provenance: source_session_id / source_turn_index / source_turn_at on auto-captured facts.

Switch OFF (the default) must leave every write byte-identical to before: the drain path stamps
only ``capture_idem`` and a mem0_conclude write gains nothing. Switch ON stamps the three fields
on the drain path (``source_turn_at`` = when the user's message arrived, not drain time) and only
``source_session_id`` on mem0_conclude writes.

The provider runs the REAL ``_DirectRestMem0Client`` against a local HTTP stub of the mem0 REST
API, so what is asserted is the JSON body that would reach the server. No production store.
"""

import json
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider
from plugins.memory.mem0 import capture_pipeline as cp
from plugins.memory.mem0.capture_drain import PROVENANCE_KEYS, CaptureDrainWorker

from tests.plugins.memory.test_mem0_conclude_queue import _Server, _Store, _free_port

# 2026-12-07T10:00:00Z: an arrival time well before "now", so drain time can never pass for it.
ARRIVED = 1796637600.0
ARRIVED_ISO = datetime.fromtimestamp(ARRIVED, tz=timezone.utc).isoformat()


def _provider(monkeypatch, tmp_path, **cfg):
    port = _free_port()
    store = _Store()
    server = _Server(store, port)
    monkeypatch.setattr(cp, "_DEFAULT_QUEUE_PATH", str(tmp_path / "state" / "capture_queue.db"))
    monkeypatch.setattr(CaptureDrainWorker, "start", lambda self: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("MEM0_HOST", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "admin-key")
    monkeypatch.setenv("MEM0_USER_ID", "ace")
    monkeypatch.setenv("MEM0_AGENT_ID", "daedalus")
    monkeypatch.setenv("MEM0_CAPTURE", "auto")
    monkeypatch.delenv("MEM0_API_KEY", raising=False)
    base = {"rerank": "false"}
    base.update(cfg)
    (tmp_path / "mem0.json").write_text(json.dumps(base))
    provider = Mem0MemoryProvider()
    provider.initialize("sess-init")
    server.start()
    return provider, store, server


@pytest.fixture
def on(monkeypatch, tmp_path):
    provider, store, server = _provider(monkeypatch, tmp_path, capture_provenance=True)
    yield provider, store
    server.stop()


@pytest.fixture
def off(monkeypatch, tmp_path):
    provider, store, server = _provider(monkeypatch, tmp_path)
    yield provider, store
    server.stop()


def _messages(ts=ARRIVED):
    user = {"role": "user", "content": "I moved the NAS to 192.168.1.50."}
    if ts is not None:
        user["timestamp"] = ts
    return [{"role": "user", "content": "earlier turn", "timestamp": ts - 600 if ts else None},
            {"role": "assistant", "content": "ok"},
            user,
            {"role": "assistant", "content": "Noted."}]


def _sync_and_drain(provider, **kw):
    provider.sync_turn("I moved the NAS to 192.168.1.50.", "Noted.", **kw)
    worker = provider._capture_pipeline._worker
    while worker.drain_once():
        pass


def _auto_posts(store):
    return [p for p in store.posts if (p.get("metadata") or {}).get("write_kind") == "auto"]


def test_switch_defaults_off(off):
    provider, _ = off
    assert provider._capture_provenance is False


def test_drain_write_carries_the_three_fields_when_on(on):
    provider, store = on
    _sync_and_drain(provider, session_id="sess-42", messages=_messages(), turn_index=7)
    posts = _auto_posts(store)
    assert len(posts) == 1
    md = posts[0]["metadata"]
    assert md["source_session_id"] == "sess-42"
    assert md["source_turn_index"] == 7
    assert md["source_turn_at"] == ARRIVED_ISO          # arrival time, not drain time
    assert md["capture_idem"]                           # existing link unchanged


def test_drain_write_is_unchanged_when_off(off):
    provider, store = off
    _sync_and_drain(provider, session_id="sess-42", messages=_messages(), turn_index=7)
    posts = _auto_posts(store)
    assert len(posts) == 1
    assert set(posts[0]["metadata"]) == {"write_kind", "capture_idem"}


def test_turn_at_falls_back_to_sync_time_without_a_stamped_user_message(on):
    provider, store = on
    before = time.time()
    _sync_and_drain(provider, session_id="sess-42", messages=_messages(ts=None), turn_index=3)
    md = _auto_posts(store)[0]["metadata"]
    got = datetime.fromisoformat(md["source_turn_at"]).timestamp()
    assert before - 1 <= got <= time.time() + 1
    assert md["source_turn_index"] == 3


def test_missing_turn_index_is_omitted_not_invented(on):
    provider, store = on
    _sync_and_drain(provider, session_id="sess-42", messages=_messages())
    md = _auto_posts(store)[0]["metadata"]
    assert "source_turn_index" not in md
    assert md["source_session_id"] == "sess-42"


def test_conclude_gains_only_session_id_when_on(on):
    provider, store = on
    out = json.loads(provider.handle_tool_call("mem0_conclude", {"conclusion": "Ace's NAS is a TrueNAS box."}))
    assert out == {"result": "Fact stored."}
    md = store.posts[-1]["metadata"]
    assert md["source_session_id"] == "sess-init"
    assert "source_turn_index" not in md and "source_turn_at" not in md


def test_conclude_session_follows_session_switch(on):
    provider, store = on
    provider.on_session_switch("sess-new")
    provider.handle_tool_call("mem0_conclude", {"conclusion": "Ace's router is a UDM-SE."})
    assert store.posts[-1]["metadata"]["source_session_id"] == "sess-new"


def test_conclude_is_unchanged_when_off(off):
    provider, store = off
    provider.handle_tool_call("mem0_conclude", {"conclusion": "Ace's NAS is a TrueNAS box."})
    assert set(store.posts[-1]["metadata"]) == {"write_kind", "dedup_hash"}


def test_drain_passes_only_known_provenance_keys():
    """A queued row's provenance dict cannot smuggle other metadata (e.g. write_kind) onto a fact."""
    added = []

    class Q:
        db_path = "/nonexistent/cq.db"

        def lease_one(self, **kw):
            return {"idem_key": "k1", "attempts": 0, "kind": "turn", "payload": {
                "user": "u", "assistant": "a", "provenance": {
                    "source_session_id": "s", "source_turn_index": 2, "source_turn_at": ARRIVED_ISO,
                    "write_kind": "deliberate", "source_bogus": 1}}}

        def __getattr__(self, name):
            return MagicMock()

    worker = CaptureDrainWorker(Q(), add_fn=lambda m, kw: added.append(kw) or 0,
                                recall_idem_fn=lambda k: 0, scrub_fn=lambda f: (f, []),
                                write_filters={"metadata": {"write_kind": "auto"}})
    assert worker.drain_once() is True
    md = added[0]["metadata"]
    assert md == {"write_kind": "auto", "capture_idem": "k1", "source_session_id": "s",
                  "source_turn_index": 2, "source_turn_at": ARRIVED_ISO}
    assert set(PROVENANCE_KEYS) <= set(md)
