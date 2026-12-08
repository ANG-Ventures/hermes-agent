"""capture_provenance: source_session_id / source_turn_at on auto-captured facts.

Switch OFF (the default) must leave every write byte-identical to before: the drain path stamps
only ``capture_idem`` and a mem0_conclude write gains nothing. Switch ON stamps, on the drain path,
the turn's session and the arrival time of the turn's own user message (``source_turn_at``, with
``source_turn_at_defaulted`` when it was unknown or unconvertible and sync time was used), and only
``source_session_id`` on mem0_conclude writes. Provenance never drops, delays or fails a capture.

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


def _sync_and_drain(provider, **kw):
    provider.sync_turn("I moved the NAS to 192.168.1.50.", "Noted.", **kw)
    worker = provider._capture_pipeline._worker
    while worker.drain_once():
        pass


def _auto_posts(store):
    return [p for p in store.posts if (p.get("metadata") or {}).get("write_kind") == "auto"]


def _queued_payloads(provider):
    """The raw payloads of the durable queue rows (what the drain read)."""
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(provider._capture_pipeline._queue.db_path)) as c:
        return [json.loads(r[0]) for r in c.execute("SELECT payload FROM capture_queue ORDER BY rowid")]


def test_switch_defaults_off(off):
    provider, _ = off
    assert provider._capture_provenance is False


def test_drain_write_carries_session_and_arrival_time_when_on(on):
    provider, store = on
    _sync_and_drain(provider, session_id="sess-42", turn_user_at=ARRIVED)
    posts = _auto_posts(store)
    assert len(posts) == 1
    md = posts[0]["metadata"]
    assert md["source_session_id"] == "sess-42"
    assert md["source_turn_at"] == ARRIVED_ISO          # the message's own time, not drain time
    assert "source_turn_at_defaulted" not in md
    assert "source_message_id" not in md and "source_turn_index" not in md   # no session-store address
    assert md["capture_idem"]                           # existing link unchanged


def test_drain_write_is_unchanged_when_off(off):
    provider, store = off
    _sync_and_drain(provider, session_id="sess-42", turn_user_at=ARRIVED)
    posts = _auto_posts(store)
    assert len(posts) == 1
    assert set(posts[0]["metadata"]) == {"write_kind", "capture_idem"}
    assert "provenance" not in _queued_payloads(provider)[0]


def _assert_defaulted_now(md, before):
    got = datetime.fromisoformat(md["source_turn_at"]).timestamp()
    assert before - 1 <= got <= time.time() + 1
    assert md["source_turn_at_defaulted"] is True


def test_turn_at_falls_back_to_sync_time_and_says_so(on):
    provider, store = on
    before = time.time()
    _sync_and_drain(provider, session_id="sess-42")
    md = _auto_posts(store)[0]["metadata"]
    _assert_defaulted_now(md, before)
    assert md["source_session_id"] == "sess-42"


# Prism ada7290a7981: a millisecond epoch is finite and positive but past datetime's range.
@pytest.mark.parametrize("bad", [ARRIVED * 1000, 1e20, float("inf"), float("nan"), -5.0, 0, True, "1796637600"],
                         ids=["ms_epoch", "huge", "inf", "nan", "negative", "zero", "bool", "str"])
def test_unconvertible_time_still_captures_with_defaulted_time(on, bad):
    provider, store = on
    before = time.time()
    _sync_and_drain(provider, session_id="sess-42", turn_user_at=bad)
    posts = _auto_posts(store)
    assert len(posts) == 1                              # the turn was NOT dropped
    _assert_defaulted_now(posts[0]["metadata"], before)


def test_raising_provenance_helper_enqueues_exactly_as_with_the_switch_off(on, monkeypatch):
    provider, store = on

    def boom(*a, **k):
        raise RuntimeError("provenance helper failed")

    monkeypatch.setattr(provider, "_turn_provenance", boom)
    _sync_and_drain(provider, session_id="sess-42", turn_user_at=ARRIVED)
    posts = _auto_posts(store)
    assert len(posts) == 1                              # captured anyway
    assert set(posts[0]["metadata"]) == {"write_kind", "capture_idem"}
    assert "provenance" not in _queued_payloads(provider)[0]


def test_conclude_gains_only_session_id_when_on(on):
    provider, store = on
    out = json.loads(provider.handle_tool_call("mem0_conclude", {"conclusion": "Ace's NAS is a TrueNAS box."}))
    assert out == {"result": "Fact stored."}
    md = store.posts[-1]["metadata"]
    assert md["source_session_id"] == "sess-init"
    assert set(md) == {"write_kind", "dedup_hash", "source_session_id"}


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
                    "source_session_id": "s", "source_turn_at": ARRIVED_ISO, "source_turn_at_defaulted": True,
                    "source_message_id": "x", "write_kind": "deliberate", "source_bogus": 1}}}

        def __getattr__(self, name):
            return MagicMock()

    worker = CaptureDrainWorker(Q(), add_fn=lambda m, kw: added.append(kw) or 0,
                                recall_idem_fn=lambda k: 0, scrub_fn=lambda f: (f, []),
                                write_filters={"metadata": {"write_kind": "auto"}})
    assert worker.drain_once() is True
    md = added[0]["metadata"]
    assert md == {"write_kind": "auto", "capture_idem": "k1", "source_session_id": "s",
                  "source_turn_at": ARRIVED_ISO, "source_turn_at_defaulted": True}
    assert set(PROVENANCE_KEYS) <= set(md)


# --- End to end through a real AIAgent turn: the provider gets the turn's own arrival time -----------

@pytest.mark.parametrize("platform_time", [True, False], ids=["gateway_event_time", "cli_wall_clock"])
def test_real_turn_hands_its_user_message_time_to_sync_turn(tmp_path, monkeypatch, platform_time):
    from openai.types.responses import Response

    from agent.memory_manager import MemoryManager
    from run_agent import AIAgent
    from tests.agent.test_memory_provider import FakeMemoryProvider
    from hermes_state import SessionDB

    got = []

    class ArrivalAware(FakeMemoryProvider):
        def sync_turn(self, user_content, assistant_content, *, session_id="", turn_user_at=None):
            got.append(turn_user_at)

    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *a, **k: None)

    def respond(kwargs, **unused):
        return Response.model_validate({
            "id": "resp_test", "object": "response", "created_at": ARRIVED, "model": "test-model",
            "status": "completed", "usage": None, "error": None, "incomplete_details": None,
            "instructions": None, "metadata": {}, "parallel_tool_calls": True, "temperature": None,
            "tool_choice": "auto", "tools": [], "top_p": None,
            "output": [{"type": "message", "id": "msg_done", "role": "assistant", "status": "completed",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": "Noted.", "annotations": []}]}],
        })

    db = SessionDB(db_path=tmp_path / "state.db")
    try:
        agent = AIAgent(
            api_key="test-key", base_url="http://127.0.0.1:1/v1", provider="openai-compat",
            model="test-model", api_mode="codex_responses", max_iterations=2, enabled_toolsets=[],
            quiet_mode=True, skip_context_files=True, skip_memory=True, save_trajectories=False,
            session_db=db, session_id="sess-e2e",
        )
        agent._cached_system_prompt = "Stable synthetic system prompt."
        monkeypatch.setattr(agent, "_interruptible_streaming_api_call", respond)
        monkeypatch.setattr(agent, "_interruptible_api_call", respond)
        mgr = MemoryManager()
        mgr.add_provider(ArrivalAware("arrival"))
        agent._memory_manager = mgr
        before = time.time()
        kw = {"persist_user_timestamp": ARRIVED} if platform_time else {}
        result = agent.run_conversation("I moved the NAS to 192.168.1.50.", conversation_history=[],
                                        task_id="t1", **kw)
        assert result["completed"]
        mgr.flush_pending(timeout=10)
        rows = db._conn.execute(
            "SELECT timestamp FROM messages WHERE session_id = ? AND role = 'user'", ("sess-e2e",)).fetchall()
        assert len(rows) == 1
        row_ts = rows[0][0]
    finally:
        db.close()
    assert len(got) == 1
    assert got[0] == row_ts                     # the same time the turn's stored user row carries
    if platform_time:
        assert got[0] == ARRIVED                # the platform event time, not the sync time
    else:
        assert before <= got[0] <= time.time()  # stamped when the CLI message was staged


def test_late_sync_after_a_session_switch_keeps_the_conclude_session(on):
    """Prism 999e5b8bce9a (PR 736): a turn that syncs after a session switch must not move the
    session mem0_conclude writes are tagged with back to the old session."""
    provider, store = on
    provider.on_session_switch("sess-new")
    provider.sync_turn("I moved the NAS to 192.168.1.50.", "Noted.", session_id="sess-old")
    assert provider._session_id == "sess-new"
    assert provider._conclude_metadata({})["source_session_id"] == "sess-new"
