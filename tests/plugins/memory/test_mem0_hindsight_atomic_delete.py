"""Keyed curation: synthetic loopback HTTP, real provider, SQLite and maintenance journal."""
import errno
import json
import sqlite3
import time

import pytest

from plugins.memory.mem0 import capture_queue, hindsight_backend, hindsight_hold, window
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import SECRET, _call, _drain, _ledger

stores, make, quick = backend.stores, backend.make, backend.quick   # its fixtures
OLD, NEW = "the NAS is at .10", "the NAS is at .20"
_DELETE_ROUTE = "/ext/fleet/memory-delete"


def _deletes(hs):
    return [b["id"] for _, path, b, *_ in hs.calls if path == _DELETE_ROUTE and b.get("action") in ("hide", "erase", "scrub")]


def _fail_at(monkeypatch, hs, step):
    real, connect, append = hs.handle, sqlite3.connect, capture_queue.append_ledger

    def handle(method, path, body, params):
        if path == _DELETE_ROUTE and body["action"] in ("hide", "erase", "scrub"):
            if step == "lost before commit":
                return None, {}
            result = real(method, path, body, params)
            return {"reset": (None, {}), "proxy 503": (503, {}), "null": (200, None), "unknown": (None, {})}.get(step, result)
        if path == _DELETE_ROUTE and body["action"] == "receipt" and step == "unknown":
            return 502, {}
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


@pytest.mark.parametrize("atomic,race", [(False, True), (True, False), (True, True)])
def test_ordinary_forget_boundary(stores, make, monkeypatch, atomic, race):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=atomic)
    pipe, client = p._get_capture_pipeline(), p._get_client()
    doc = capture_queue.conclude_idem_key(p._user_id, p._agent_id, OLD, client._target)
    assert pipe.enqueue_conclude(doc, {"text": OLD})
    read = client.inspect if atomic else client.get
    seen = []

    def read_then_drain(*args):
        m = read(*args)
        seen.append(True)
        if race:
            _drain(pipe)
        return m
    monkeypatch.setattr(client, "inspect" if atomic else "get", read_then_drain)
    result = _call(p, "mem0_forget", memory_id=doc)
    _drain(pipe)
    assert seen and not pipe._queue.counts()["pending"]
    assert result["forgotten"] == 1 and result["results"][0]["queued_save_dropped"] and not hs.live(doc)


@pytest.mark.parametrize("fault", ["stalled", "moved", "wrong owner", "incomplete"])
def test_scrub_does_not_trust_pages_or_stale_generations(stores, make, monkeypatch, fault):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": SECRET})
    hs.docs["d"]["content"] = OLD
    if fault == "moved":
        assert _call(p, "mem0_forget", memory_id="d")["forgotten"] == 1
    queue = _queued_turn(p, scrub_only=1)
    real = hs.handle

    def race(method, path, body, params):
        if fault == "stalled" and path.endswith("/list"):
            return 200, {"total": 1, "items": []}
        code, data = real(method, path, body, params)
        if path == _DELETE_ROUTE and body["action"] == "inspect":
            if fault == "moved":
                other = make("hindsight", hindsight_atomic_delete=True)
                assert _call(other, "mem0_forget", memory_id="d", restore=True)["result"] == "restored"
            if fault == "wrong owner":
                data["document_id"] = "other"
            if fault == "incomplete":
                del data["secret"]
        return code, data
    with monkeypatch.context() as m:
        m.setattr(hs, "handle", race)
        p._get_capture_pipeline()._worker.drain_once()
    if fault != "stalled":
        assert queue.counts()["pending"] == 1 and hs.live("d") == [SECRET]
        _drain(p._get_capture_pipeline())
    else:
        assert all(not path.endswith("/list") for _, path, *_ in hs.calls)
    assert queue.counts()["done"] == 1 and not hs.docs and not hs.facts


@pytest.mark.parametrize("step", ["reset", "unknown", "null", "proxy 503", "ledger"])
def test_lost_ack_consumes_last_slot_once(stores, make, monkeypatch, step):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    p._destructive_cfg["max_delete_per_hour"] = 1
    for doc in ("d", "other"):
        hs.retain({"document_id": doc, "content": OLD})
    _fail_at(monkeypatch, hs, step)
    result = _call(p, "mem0_delete", memory_id="d")
    assert result["deleted"] == int(step != "unknown")
    assert bool(result.get("delete_unknown")) == (step == "unknown")
    assert p._velocity_count("delete") == 1 and len(hs.docs) == 1
    assert "velocity" in _call(p, "mem0_delete", memory_id="other")["error"]
    assert _deletes(hs) == ["d"] and _ledger(home)[0]["operation_key"] in hs.receipts


def test_server_queue_ack_survives_local_failure(stores, make, monkeypatch):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=False)
    assert p._get_capture_pipeline().enqueue_conclude("d", {"text": OLD})
    hs.waiting.add("d")
    _fail_at(monkeypatch, hs, "queue locked")
    out = _call(p, "mem0_delete", memory_id="d")
    assert not hs.waiting and _deletes(hs) == ["d"]
    assert out["deleted"] == 1 and out["results"][0]["queued_dropped"] == _ledger(home)[-1]["queued_dropped"] == 1
    assert not out["results"][0].get("queued_save_dropped")


@pytest.mark.parametrize("tool", ["mem0_forget", "mem0_delete"])
@pytest.mark.parametrize("when", ["before", "after", "unknown", "refuse"])
def test_held_crash_or_loss_recovers_by_key_only(stores, make, monkeypatch, tool, when):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    for doc in ("a", "b", "c"):
        hs.retain({"document_id": doc, "content": OLD, "metadata": {"capture_scrubbed": "true"}})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(p, tool, memory_ids=["a", "b", "c"])["held"]
    cls = hindsight_backend.HindsightClient
    real = cls._curation

    def fault(self, mid, action, **fields):
        if mid == "b" and action != "inspect":
            if when == "refuse":
                raise hindsight_backend.NotApplied("not applied: retry later")
            if when != "before":
                real(self, mid, action, **fields)
            if when == "unknown":
                raise TimeoutError
            raise SystemExit
        return real(self, mid, action, **fields)
    with monkeypatch.context() as m:
        m.setattr(cls, "_curation", fault)
        if when in ("before", "after"):
            with pytest.raises(SystemExit):
                _close()
        else:
            assert _close() == 1
    assert json.loads(hindsight_hold.held()[0])["args"]["memory_ids"] == ["b", "c"]
    for doc in ("a", "b"):
        if doc == "a" or when != "refuse":
            hs.retain({"document_id": doc, "content": NEW})
    assert _close() == int(when == "before")
    assert hs.live("a") == [NEW]
    if when != "refuse":
        assert hs.live("b") == [NEW]
    assert _deletes(hs) == (["a"] if when == "before" else ["a", "b", "c"])


def _close():
    return window.main(["close", "--store", "hindsight"])



@pytest.mark.parametrize("payload", [{"scrub_only": 1}, {}], ids=["scrub-only", "turn"])
@pytest.mark.parametrize("curate, step", [(on, s) for on in (False, True) for s in ("lost before commit", "unknown", "queue locked", "ledger", "reset")])
def test_no_failure_after_a_delete_was_sent_advises_a_retry_or_drops_the_scrub(stores, make, monkeypatch, curate, step, payload):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=curate)
    hs.retain({"document_id": "d", "content": f"the token is {SECRET}"})
    queue = _queued_turn(p, **payload)
    with monkeypatch.context() as m:
        _fail_at(m, hs, step)
        out = _call(p, "mem0_delete", memory_id="d")
    assert _deletes(hs) == ["d"]
    if step in ("queue locked", "ledger", "reset"):   # the store's answer is known, and that is what the reply says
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


@pytest.mark.parametrize("tool", ["mem0_forget", "mem0_delete"])
def test_failed_release_after_refusal_returns_only_copy_on_reap(stores, make, monkeypatch, tool):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    pipe = p._get_capture_pipeline()
    assert pipe.enqueue_conclude("d", {"text": OLD})
    if tool == "mem0_forget":
        hs.retain({"document_id": "d", "content": NEW, "metadata": {"capture_scrubbed": "true"}})
    real, connect = hs.handle, sqlite3.connect

    def locked(*a, **kw):
        if _deletes(hs):
            raise sqlite3.OperationalError("locked")
        return connect(*a, **kw)

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", locked)
        m.setattr(hs, "handle", lambda method, path, *a: (422, {}) if path == _DELETE_ROUTE and a[0]["action"] == "erase" else real(method, path, *a))
        out = _call(p, tool, memory_id="d")
    assert p._velocity_count(tool.removeprefix("mem0_")) == 0
    assert _deletes(hs) == ["d"] and "422" in out["error"]
    assert not out["results"][0].get("queued_save_dropped")
    queue = capture_queue.CaptureQueue(pipe._queue.db_path)
    queue.reap(now=time.time() + 600)
    assert queue.counts()["pending"] == 1 and queue.lease_one()["payload"]["text"] == OLD
    assert not any(r.get("queued_save_dropped") for r in _ledger(home))


def test_expiry_without_a_receipt_preserves_but_never_resends_a_save(stores, make):
    p = make("hindsight", hindsight_atomic_delete=True)
    pipe = p._get_capture_pipeline()
    assert pipe.enqueue_conclude("d", {"text": OLD})
    assert p._get_client()._hold_queued("d", erase=True)
    pipe._queue.reap(now=time.time() + 600)
    assert pipe._queue.lease_one() is None
    row = pipe._queue._connect().execute("SELECT payload FROM capture_queue").fetchone()
    assert row and json.loads(row[0])["text"] == OLD


def test_expired_scrub_hold_does_not_claim_a_drop(stores, make, monkeypatch):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    queue = _queued_turn(p, scrub_only=1)
    hs.retain({"document_id": "d", "content": OLD})
    real = hs.handle

    def expire(method, path, *a):
        if path == _DELETE_ROUTE:
            queue.reap(now=time.time() + 600)
        return real(method, path, *a)

    monkeypatch.setattr(hs, "handle", expire)
    out = _call(p, "mem0_delete", memory_id="d")
    assert out["deleted"] == 1 and queue.counts()["pending"] == 1
    assert not any(r.get("queued_save_dropped") for r in [*out["results"], *_ledger(home)])


@pytest.mark.parametrize("curate", [False, True])
def test_hard_forget_fences_a_queued_turn(stores, make, curate):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=curate)
    hs.retain({"document_id": "d", "content": OLD, "metadata": {"capture_scrubbed": "true"}})
    queue = _queued_turn(p, user=OLD)
    out = _call(p, "mem0_forget", memory_id="d")
    _drain(p._get_capture_pipeline())
    assert queue.counts()["done"] == 1 and not hs.docs and _deletes(hs) == ["d"]
    assert out["results"][0]["queued_save_dropped"] and _ledger(home)[-1]["queued_save_dropped"]


@pytest.mark.parametrize("tool", ["mem0_delete", "mem0_forget"])
def test_rejected_batch_keeps_only_refused_ids(stores, make, monkeypatch, tool):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    for doc in ("a", "b"):
        hs.retain({"document_id": doc, "content": OLD, "metadata": {"capture_scrubbed": "true"}})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(p, tool, memory_ids=["a", "b"])["held"]
    real = hs.handle
    monkeypatch.setattr(hs, "handle", lambda method, path, body, params: (422, {})
                        if path == _DELETE_ROUTE and body["action"] == "erase" and body["id"] == "b" else real(method, path, body, params))
    assert _close() == 1 and _deletes(hs) == ["a", "b"]
    rejected, = hindsight_hold._lines(hindsight_hold._rejected())
    assert json.loads(rejected)["args"]["memory_ids"] == ["b"]
