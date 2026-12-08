"""capture_provenance: source_session_id / source_message_id / source_turn_at on auto-captured facts.

Switch OFF (the default) must leave every write byte-identical to before: the drain path stamps
only ``capture_idem`` and a mem0_conclude write gains nothing. Switch ON stamps, on the drain path,
the session-store address of the user message that opened the turn (session + durable
``message_uid``) and that message's own time (``source_turn_at``, with ``source_turn_at_defaulted``
when it had none), and only ``source_session_id`` on mem0_conclude writes.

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


UID = "a" * 32


def _turn_user(ts=ARRIVED, uid=UID):
    """The persisted user message that opened the turn, as the agent hands it over after the flush."""
    msg = {"role": "user", "content": "I moved the NAS to 192.168.1.50."}
    if ts is not None:
        msg["timestamp"] = ts
    if uid is not None:
        msg["message_uid"] = uid
    return msg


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


def test_drain_write_carries_the_turn_reference_when_on(on):
    provider, store = on
    _sync_and_drain(provider, session_id="sess-42", turn_user_message=_turn_user())
    posts = _auto_posts(store)
    assert len(posts) == 1
    md = posts[0]["metadata"]
    assert md["source_session_id"] == "sess-42"
    assert md["source_message_id"] == UID
    assert md["source_turn_at"] == ARRIVED_ISO          # the message's own time, not drain time
    assert "source_turn_at_defaulted" not in md
    assert "source_turn_index" not in md                # dropped: not stable across compaction/resume
    assert md["capture_idem"]                           # existing link unchanged


def test_drain_write_is_unchanged_when_off(off):
    provider, store = off
    _sync_and_drain(provider, session_id="sess-42", turn_user_message=_turn_user())
    posts = _auto_posts(store)
    assert len(posts) == 1
    assert set(posts[0]["metadata"]) == {"write_kind", "capture_idem"}


def test_turn_at_falls_back_to_sync_time_and_says_so(on):
    provider, store = on
    before = time.time()
    _sync_and_drain(provider, session_id="sess-42", turn_user_message=_turn_user(ts=None))
    md = _auto_posts(store)[0]["metadata"]
    got = datetime.fromisoformat(md["source_turn_at"]).timestamp()
    assert before - 1 <= got <= time.time() + 1
    assert md["source_turn_at_defaulted"] is True
    assert md["source_message_id"] == UID


def test_no_turn_message_omits_the_id_and_defaults_the_time(on):
    provider, store = on
    _sync_and_drain(provider, session_id="sess-42")
    md = _auto_posts(store)[0]["metadata"]
    assert "source_message_id" not in md
    assert md["source_turn_at_defaulted"] is True
    assert md["source_session_id"] == "sess-42"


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
                    "source_session_id": "s", "source_message_id": UID, "source_turn_at": ARRIVED_ISO,
                    "source_turn_at_defaulted": True, "write_kind": "deliberate", "source_bogus": 1}}}

        def __getattr__(self, name):
            return MagicMock()

    worker = CaptureDrainWorker(Q(), add_fn=lambda m, kw: added.append(kw) or 0,
                                recall_idem_fn=lambda k: 0, scrub_fn=lambda f: (f, []),
                                write_filters={"metadata": {"write_kind": "auto"}})
    assert worker.drain_once() is True
    md = added[0]["metadata"]
    assert md == {"write_kind": "auto", "capture_idem": "k1", "source_session_id": "s",
                  "source_message_id": UID, "source_turn_at": ARRIVED_ISO, "source_turn_at_defaulted": True}
    assert set(PROVENANCE_KEYS) <= set(md)


# --- The stamped reference resolves to the turn's user message across compaction and resume ---------
#
# A real AIAgent + SessionDB: compaction (in place, and rotation to a child session) and a cold resume
# from the store run between turns. The (source_session_id, source_message_id) pair a fact carries must
# select exactly the user message that opened its turn, and source_turn_at must be that row's time.
# A turn counter cannot do this: rotation does not reset it and a resume re-counts the compacted history.

def _resolve(db, md):
    rows = db._conn.execute(
        "SELECT content, timestamp FROM messages WHERE session_id = ? AND message_uid = ? AND active = 1",
        (md["source_session_id"], md["source_message_id"])).fetchall()
    assert len(rows) == 1, rows
    content, ts = rows[0]
    assert md["source_turn_at"] == datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    return content


def _run_turn(agent, provider, store, messages, text, arrived):
    """One turn the way finalize_turn ends it: persist, then the external-memory sync, then the drain."""
    agent._memory_manager = MagicMock()
    messages.append({"role": "user", "content": text, "timestamp": arrived})
    agent._persist_user_message_idx = len(messages) - 1
    # A mid-turn steer after the opener: the last user message is NOT this turn's.
    messages.append({"role": "assistant", "content": "working"})
    messages.append({"role": "user", "content": f"steer during {text}", "timestamp": arrived + 5})
    messages.append({"role": "assistant", "content": "done"})
    agent._persist_session(messages, conversation_history=None)
    agent._sync_external_memory_for_turn(original_user_message=text, final_response="done",
                                         interrupted=False, messages=messages)
    kw = agent._memory_manager.sync_all.call_args.kwargs
    provider.sync_turn(text, "done", session_id=kw["session_id"], turn_user_message=kw["turn_user_message"])
    worker = provider._capture_pipeline._worker
    while worker.drain_once():
        pass
    return _auto_posts(store)[-1]["metadata"]


@pytest.mark.parametrize("in_place", [True, False], ids=["in_place", "rotation"])
def test_reference_resolves_across_compaction_and_resume(on, tmp_path, in_place):
    from contextlib import closing

    from agent.conversation_compression import compress_context
    from hermes_state import SessionDB

    from tests.agent.test_context_engine_message_uid import _make_agent, _seed

    provider, store = on
    db_path = tmp_path / "sessions" / "state.db"
    db_path.parent.mkdir()
    sid = f"20261207_170000_{'inplace' if in_place else 'rotate'}"
    with closing(SessionDB(db_path=db_path)) as db:
        _seed(db, sid)                                   # three earlier user turns
        restored = db.get_messages_as_conversation(sid)
        agent = _make_agent(db, sid)
        agent.compression_in_place = in_place
        agent._session_db_created = True
        agent._last_flushed_db_idx = len(restored)
        messages, _ = compress_context(agent, restored, approx_tokens=100_000, system_message="sys")
        if not in_place:
            assert agent.session_id != sid               # rotated to a child session

        md1 = _run_turn(agent, provider, store, messages, "turn after compaction", ARRIVED)
        assert md1["source_session_id"] == agent.session_id
        assert _resolve(db, md1) == "turn after compaction"
        live_sid = agent.session_id

    # Cold resume: a fresh store handle and a fresh agent restored from it.
    with closing(SessionDB(db_path=db_path)) as db2:
        history = db2.get_messages_as_conversation(live_sid)
        agent2 = _make_agent(db2, live_sid)
        agent2._session_db_created = True
        agent2._last_flushed_db_idx = len(history)
        md2 = _run_turn(agent2, provider, store, list(history), "turn after resume", ARRIVED + 60)
        assert _resolve(db2, md2) == "turn after resume"
        # The fact written before the restart still addresses its own turn.
        assert _resolve(db2, md1) == "turn after compaction"
        assert md1["source_message_id"] != md2["source_message_id"]
