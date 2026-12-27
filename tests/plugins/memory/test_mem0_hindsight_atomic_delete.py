"""hindsight_atomic_delete: a delete whose outcome is not known is never sent again, and the secret scrub of a turn is never dropped.

Each test fails one step on the way of a delete, against a real local HTTP store and the real queue.

revert-fails: yes -- without the plugin change every test but the ones about a delete that was refused fails.
"""

import errno
import json
import sqlite3
import time
import uuid

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, capture_queue, hindsight_backend, hindsight_hold, window
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import SECRET, _call, _drain, _ledger

stores, make, quick = backend.stores, backend.make, backend.quick   # its fixtures
OLD, NEW = "the NAS is at .10", "the NAS is at .20"
_DELETE_ROUTE = "/ext/fleet/memory-delete"
_AFTER_SENDING = ["lost before commit", "reset", "proxy 503", "null", "archive 403", "archive 502", "archive reset", "archive kept",
                  "queue locked", "ledger"]


def _deletes(hs):
    return [body["id"] for _, path, body, *_ in hs.calls if path == _DELETE_ROUTE]


def _fail_at(monkeypatch, hs, step):
    """One fault at one step after a document delete was sent."""
    real, connect, append = hs.handle, sqlite3.connect, capture_queue.append_ledger
    kept = {"items": [{"id": str(uuid.uuid4()), "text": "kept", "document_id": "d"}], "total": 1}

    def handle(method, path, body, params):
        if path == _DELETE_ROUTE:
            result = (None, {}) if step == "lost before commit" else real(method, path, body, params)
            return {"reset": (None, {}), "proxy 503": (503, {}), "null": (200, None)}.get(step, result)
        if _deletes(hs) and params.get("state") == "invalidated":
            answers = {"archive 403": (403, {}), "archive 502": (502, {}), "archive reset": (None, {}), "archive kept": (200, kept)}
            if step in answers:
                return answers[step]
        return real(method, path, body, params)

    def locked(*a, **kw):
        if step == "queue locked" and _deletes(hs):
            raise sqlite3.OperationalError("database is locked")
        return connect(*a, **kw)

    def full(path, record):
        if step == "ledger" and _deletes(hs) and record["outcome"] != "pending":
            raise OSError(errno.ENOSPC, "No space left on device")
        return append(path, record)
    monkeypatch.setattr(hs, "handle", handle)
    monkeypatch.setattr(sqlite3, "connect", locked)
    monkeypatch.setattr(capture_queue, "append_ledger", full)


def _queued_turn(p, **payload):
    """A captured turn of document d whose secret scrub is unfinished."""
    queue = p._get_capture_pipeline()._queue
    assert queue.enqueue("d", {"user": f"the token is {SECRET}", "assistant": "noted", **payload}, target=p._get_client()._target)
    return queue


@pytest.mark.parametrize("payload", [{"scrub_only": 1}, {}], ids=["scrub-only", "turn"])
@pytest.mark.parametrize("curate, step", [(on, s) for on in (False, True) for s in _AFTER_SENDING if not (on and "archive" in s)])
def test_no_failure_after_a_delete_was_sent_advises_a_retry_or_drops_the_scrub(stores, make, monkeypatch, curate, step, payload):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=curate)
    hs.retain({"document_id": "d", "content": f"the token is {SECRET}"})
    queue = _queued_turn(p, **payload)
    with monkeypatch.context() as m:
        _fail_at(m, hs, step)
        out = _call(p, "mem0_delete", memory_id="d")
    assert _deletes(hs) == ["d"]
    if step in ("queue locked", "ledger"):   # the store's answer is known, and that is what the reply says
        assert out["deleted"] == 1 and "error" not in out
    else:
        assert out["delete_unknown"] and out["results"][0]["delete_unknown"] and "Check what is stored" in out["error"]
        assert "Re-issue" not in out["error"]
    queue.reap(now=time.time() + 600)
    row = queue._connect().execute("SELECT status, payload FROM capture_queue WHERE idem_key='d'").fetchone()
    assert row["status"] == "pending" and json.loads(row["payload"])["scrub_only"]
    _drain(p._get_capture_pipeline())
    assert queue.counts()["done"] == 1 and not hs.docs and not hs.facts
    assert not any(method == "POST" and path.endswith("/memories") for method, path, *_ in hs.calls)


@pytest.mark.parametrize("answer", [(409, {"detail": "busy"}), (503, {"detail": "not applied: DeadlockDetectedError"}), (404, {}), "down"])
def test_a_delete_that_was_refused_gives_the_scrub_back_and_may_be_sent_again(stores, make, monkeypatch, quick, answer):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": "one"})
    queue, real, request = _queued_turn(p), hs.handle, hindsight_backend.HindsightClient._request

    def down(self, method, path, **kw):
        if path == _DELETE_ROUTE and answer == "down":
            hs.stop()
        return request(self, method, path, **kw)
    with monkeypatch.context() as m:
        m.setattr(hindsight_backend.HindsightClient, "_request", down)
        m.setattr(hs, "handle", lambda method, path, *a: answer if path == _DELETE_ROUTE else real(method, path, *a))
        out = _call(p, "mem0_delete", memory_id="d")
    assert out["deleted"] == 0 and "delete_unknown" not in out and hs.live("d") == ["one"]
    row = queue._connect().execute("SELECT status, payload FROM capture_queue WHERE idem_key='d'").fetchone()
    assert row["status"] == "pending" and "scrub_only" not in json.loads(row["payload"])


@pytest.mark.parametrize("payload, atomic", [({"scrub_only": 1}, True), ({"scrub_only": 1}, False), ({}, True)])
def test_the_hold_of_a_delete_that_died_ends_without_dropping_the_scrub(stores, make, monkeypatch, payload, atomic):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=atomic)
    hs.retain({"document_id": "d", "content": f"the token is {SECRET}"})
    queue = _queued_turn(p, **payload)
    assert p._get_client()._hold_queued("d", erase=True)   # and then the process dies
    assert queue.lease_one() is None
    queue.reap(now=time.time() + hindsight_backend._HOLD_S + 1)
    assert queue.counts()["pending"] == 1 and _ledger(home)[-1]["outcome"] == "unknown"
    assert _ledger(home)[-1].get("queued_save_dropped") == (None if payload else True)
    _drain(make("hindsight", hindsight_atomic_delete=True)._get_capture_pipeline())
    assert queue.counts()["done"] == 1 and not hs.docs
    assert not any(method == "POST" and path.endswith("/memories") for method, path, *_ in hs.calls)


@pytest.mark.parametrize("ids", [["d", "turn"], ["turn", "d"], ["d", "refused"]])
def test_a_forget_of_many_keeps_the_unknown_delete_whatever_the_other_ids_did(stores, make, monkeypatch, ids):
    """Forgetting a scrubbed document deletes it."""
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": "one", "metadata": {"capture_scrubbed": "true"}})
    for doc in ("turn", "refused"):
        hs.retain({"document_id": doc, "content": "one\ntwo"})
    p, real = make("hindsight", hindsight_atomic_delete=True), hs.handle
    second = [k for k, f in hs.facts.items() if f["document_id"] == "turn"][1]
    refused = [k for k, f in hs.facts.items() if f["document_id"] == "refused"]

    def handle(method, path, *a):
        if method == "PATCH" and path.rsplit("/", 1)[1] in (second, *refused):
            return 422, {}
        result = real(method, path, *a)
        return (None, {}) if path == _DELETE_ROUTE else result
    monkeypatch.setattr(hs, "handle", handle)
    out = _call(p, "mem0_forget", memory_ids=ids)
    assert out["delete_unknown"] and "Check what is stored" in out["error"]
    assert [r["id"] for r in out["results"] if r.get("delete_unknown")] == ["d"]
    assert ("in part" in out["error"]) == ("turn" in ids)


def _close():
    return window.main(["close", "--store", "hindsight"])


@pytest.mark.parametrize("step", [*_AFTER_SENDING, "died", "died after the answer"])
def test_a_held_delete_is_sent_once_whatever_fails_after_it(stores, make, monkeypatch, step):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(p, "mem0_delete", memory_id="d")["held"]
    queue = _queued_turn(p, scrub_only=1)
    with monkeypatch.context() as m:
        _fail_at(m, hs, step)
        if step.startswith("died"):
            cls, name = ((hindsight_backend.HindsightClient, "_store_delete") if step == "died" else (Mem0MemoryProvider, "_also_done"))
            real = getattr(cls, name)

            def died(self, *a):
                real(self, *a)
                raise SystemExit
            m.setattr(cls, name, died)
            with pytest.raises(SystemExit):
                _close()
        else:
            _close()
    assert _deletes(hs) == ["d"]
    hs.retain({"document_id": "d", "content": NEW})   # a later save under the same id
    _close()
    _close()
    assert _deletes(hs) == ["d"] and hs.live("d") == [NEW]
    queue.reap(now=time.time() + 600)
    assert queue.counts()["pending"] == 1


def test_a_held_delete_that_is_refused_is_sent_again_for_what_is_left_only(stores, make, monkeypatch):
    _, hs, _ = stores
    p, real = make("hindsight", hindsight_atomic_delete=True), hs.handle
    for doc in ("a", "b", "c"):
        hs.retain({"document_id": doc, "content": OLD})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(p, "mem0_delete", memory_ids=["a", "b", "c"])["held"]
    with monkeypatch.context() as m:
        m.setattr(hs, "handle", lambda method, path, body, params: (503, {"detail": "not applied: DeadlockDetectedError"})
                  if path == _DELETE_ROUTE and body["id"] == "b" else real(method, path, body, params))
        assert _close() == 1
    assert _deletes(hs) == ["a", "b"] and hindsight_hold.active()
    hs.retain({"document_id": "a", "content": NEW})
    assert _close() == 0
    assert _deletes(hs) == ["a", "b", "b", "c"] and list(hs.docs) == ["a"]


@pytest.mark.parametrize("ids", [["d", "turn"], ["turn", "d"]])
def test_a_held_forget_with_an_unknown_delete_among_others_waits_for_reconciliation(stores, make, monkeypatch, capsys, ids):
    _, hs, _ = stores
    p, real = make("hindsight", hindsight_atomic_delete=True), hs.handle
    hs.retain({"document_id": "d", "content": OLD, "metadata": {"capture_scrubbed": "true"}})
    hs.retain({"document_id": "turn", "content": "one\ntwo"})
    last = list(hs.facts)[-1]
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(p, "mem0_forget", memory_ids=ids)["held"]

    def handle(method, path, *a):
        result = (502, {}) if path.endswith(last) else real(method, path, *a)
        return (None, {}) if path == _DELETE_ROUTE else result
    with monkeypatch.context() as m:
        m.setattr(hs, "handle", handle)
        assert _close() == 1
    hs.calls.clear()
    assert _close() == 1 and not hs.calls and len(hindsight_hold.held()) == 1
    assert capsys.readouterr().out.count(hindsight_hold.DELETE_UNKNOWN) == 2
