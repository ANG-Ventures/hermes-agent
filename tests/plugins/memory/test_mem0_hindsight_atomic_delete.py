"""Single-memory tools over HTTP. Only the two store routes below can change anything."""
import contextlib
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from plugins.memory.mem0 import capture_pipeline, config_schema, hindsight_backend, hindsight_hold, window
from plugins.memory.mem0.capture_queue import CaptureQueue
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _ledger

stores, make = backend.stores, backend.make
ROUTE = "/ext/fleet/memory-delete"
RETIRE = "/ext/fleet/retire"
BUSY = 409, {"detail": "not applied: this memory is still being written; ask again when the write has ended"}
FORGET, DELETE = "memory_forget", "memory_delete"


class Store:
    def __init__(self):
        self.snapshot = dict(document_id="turn", generation="present:v1", hard=False, queued=0, stored=True, live=1, facts=2)
        self.receipts = {}
        self.actions = []
        self.replies = {}

    def handle(self, method, path, body, params):
        self.actions.append(body)
        if method != "POST" or path not in (ROUTE, RETIRE):
            return 405, {}
        if path == RETIRE:
            return self.replies.get("restore", (200, {"document_id": "turn", "restored": ["eligible"]}))
        action = body.get("action")
        key = body.get("operation_key")
        if action == "inspect":
            return self.replies.get(action, (200, self.snapshot))
        if not key or action not in ("receipt", "hide", "erase"):
            return 400, {"detail": "key and action required"}
        if action == "receipt":
            return 200, self.receipts.get(key, {"pending": True})
        if self.replies.get(action):
            return self.replies[action]
        if body.get("generation") != self.snapshot["generation"]:
            return 409, {"reason": "changed"}
        self.receipts[key] = dict(action=action, operation_key=key, generation=body["generation"],
                                  stored=True, facts=1, erased=action == "erase", queued_dropped=0)
        return 200, self.receipts[key]

    def verbs(self):
        return [b.get("action", "restore") for b in self.actions]


@pytest.fixture
def store(stores, monkeypatch):
    server = Store()
    monkeypatch.setattr(stores[1], "handle", server.handle)
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", .01)
    return server


@pytest.fixture
def agent(store, make):
    return make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)


def test_gate_and_surface(make, store):
    def fields(p):
        return {s["name"]: set(s["parameters"]["properties"]) for s in p.get_tool_schemas()}
    assert not [i for i in config_schema.validate({"hindsight_atomic_delete": True}) if i[1] == "hindsight_atomic_delete"]
    for p in (make("hindsight"), make("mem0", hindsight_atomic_delete=True)):
        assert "filter" in fields(p)[FORGET] and "delete_linked" in fields(p)[DELETE]
    for cfg in ({"read_only": True}, {"destructive_tools_enabled": False}):
        p = make("hindsight", hindsight_atomic_delete=True, **cfg)
        assert not {FORGET, DELETE} & fields(p).keys()
        assert "error" in _call(p, DELETE, memory_id="turn")
    p = make("hindsight", hindsight_atomic_delete=True)
    assert fields(p)[FORGET] == {"memory_id", "reason", "restore"} and fields(p)[DELETE] == {"memory_id"}
    for extra in ({"memory_ids": ["two"]}, {"filter": "one"}, {"delete_linked": True}, {"force": True}):
        assert "not applied" in _call(p, DELETE, memory_id="turn", **extra)["error"]
    assert "error" in _call(p, FORGET, memory_id="turn", restore="false")
    assert "error" in _call(p, FORGET, memory_id="fact:x", restore=True)
    p._replay_at = time.time()
    assert "error" in _call(p, DELETE, memory_id="turn")
    assert not store.actions


@pytest.mark.parametrize("tool,verb,count", [("mem0_forget", "hide", "forgotten"), (DELETE, "erase", "deleted")])
def test_receipt_and_write_ahead_cap(stores, store, make, tool, verb, count):
    def new():
        return make("hindsight", hindsight_atomic_delete=True, max_forget_per_hour=1, max_delete_per_hour=1)
    p = new()
    snapshots = []
    def handle(*args):
        if (args[2] or {}).get("action") == verb:
            snapshots.append(_ledger(stores[2]))
        return store.handle(*args)
    stores[1].handle = handle
    out = _call(p, tool, memory_id="turn", **({"reason": "no longer true"} if verb == "hide" else {}))
    assert out[count] == 1 and out["results"][0]["outcome"] == count
    first, last = _ledger(stores[2])
    assert snapshots == [[first]] and (first["outcome"], last["outcome"]) == ("sent", "ok")
    key = first["operation_key"]
    assert str(uuid.UUID(key)) == key == last["operation_key"]
    assert out["receipt"] == store.receipts[key]
    assert store.verbs() == ["inspect", verb]
    assert store.actions[-1].get("reason") == ("no longer true" if verb == "hide" else None)
    assert new()._velocity_count(first["op"]) == 1
    assert "hour" in _call(new(), tool, memory_id="turn")["error"]
    assert len(store.receipts) == 1
