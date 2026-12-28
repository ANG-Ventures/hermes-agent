"""Keyed curation: synthetic loopback HTTP, real provider, SQLite and maintenance journal."""
import errno
import json
import os
import sqlite3
import time

import pytest

from plugins.memory.mem0 import capture_queue, hindsight_backend, hindsight_hold, window
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain, _ledger

stores, make, quick = backend.stores, backend.make, backend.quick   # its fixtures
OLD, NEW = "the NAS is at .10", "the NAS is at .20"
_DELETE_ROUTE = "/ext/fleet/memory-delete"


def _deletes(hs):
    return [b["id"] for _, path, b, *_ in hs.calls if path == _DELETE_ROUTE and b.get("action") in ("hide", "erase")]


def _fail_at(monkeypatch, hs, step):
    real, connect, append = hs.handle, sqlite3.connect, capture_queue.append_ledger

    def handle(method, path, body, params):
        if path == _DELETE_ROUTE and body["action"] in ("hide", "erase"):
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


def _queued_turn(p, key="d"):
    queue = p._get_capture_pipeline()._queue
    assert queue.enqueue(key, {"user": OLD, "assistant": "noted"}, target=p._get_client()._target)
    return queue


def _rows(queue):
    return [(r["status"], json.loads(r["payload"]).get("user") or json.loads(r["payload"]).get("text"))
            for r in queue._connect().execute("SELECT status, payload FROM capture_queue")]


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
    result = _call(p, "memory_forget", memory_id=doc)
    _drain(pipe)
    assert seen and not pipe._queue.counts()["pending"]
    assert result["forgotten"] == 1 and result["results"][0]["queued_save_dropped"] and not hs.live(doc)


@pytest.mark.parametrize("step", ["reset", "unknown", "null", "proxy 503", "ledger"])
def test_lost_ack_consumes_last_slot_once(stores, make, monkeypatch, step):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    p._destructive_cfg["max_delete_per_hour"] = 1
    for doc in ("d", "other"):
        hs.retain({"document_id": doc, "content": OLD})
    _fail_at(monkeypatch, hs, step)
    result = _call(p, "memory_delete", memory_id="d")
    assert result["deleted"] == int(step != "unknown")
    assert bool(result.get("delete_unknown")) == (step == "unknown")
    assert p._velocity_count("delete") == 1 and len(hs.docs) == 1
    assert "velocity" in _call(p, "memory_delete", memory_id="other")["error"]
    assert _deletes(hs) == ["d"] and _ledger(home)[0]["operation_key"] in hs.receipts


def test_server_queue_ack_survives_local_failure(stores, make, monkeypatch):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=False)
    assert p._get_capture_pipeline().enqueue_conclude("d", {"text": OLD})
    hs.waiting.add("d")
    _fail_at(monkeypatch, hs, "queue locked")
    out = _call(p, "memory_delete", memory_id="d")
    assert not hs.waiting and _deletes(hs) == ["d"]
    assert out["deleted"] == 1 and out["results"][0]["queued_dropped"] == _ledger(home)[-1]["queued_dropped"] == 1
    assert not out["results"][0].get("queued_save_dropped")


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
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



@pytest.mark.parametrize("curate", [False, True])
@pytest.mark.parametrize("step", ["lost before commit", "unknown", "queue locked", "ledger", "reset"])
def test_no_failure_after_a_delete_was_sent_sends_the_held_turn(stores, make, monkeypatch, curate, step):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=curate)
    hs.retain({"document_id": "d", "content": OLD})
    queue = _queued_turn(p)
    with monkeypatch.context() as m:
        _fail_at(m, hs, step)
        out = _call(p, "memory_delete", memory_id="d")
    assert _deletes(hs) == ["d"]
    if step in ("queue locked", "ledger", "reset"):   # the store's answer is known, and that is what the reply says
        assert out["deleted"] == 1 and "error" not in out
        assert bool(out["results"][0].get("queued_save_unresolved")) == (step == "queue locked")
    else:
        assert out["delete_unknown"] and out["results"][0]["delete_unknown"] and "Check what is stored" in out["error"]
        assert "Re-issue" not in out["error"]
    queue.reap(now=time.time() + 600)
    assert _rows(queue) == ([] if step in ("ledger", "reset") else [("dead", OLD)])   # an only copy is set aside, not destroyed
    _drain(p._get_capture_pipeline())
    assert not any(method == "POST" and path.endswith("/memories") for method, path, *_ in hs.calls)


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_failed_release_after_refusal_returns_only_copy_on_reap(stores, make, monkeypatch, tool):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    pipe = p._get_capture_pipeline()
    assert pipe.enqueue_conclude("d", {"text": OLD})
    if tool == "memory_forget":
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
    assert p._velocity_count(tool.removeprefix("memory_")) == 0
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


def test_a_hold_that_ran_out_does_not_claim_a_drop(stores, make, monkeypatch):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    queue = _queued_turn(p)
    hs.retain({"document_id": "d", "content": OLD})
    real = hs.handle

    def expire(method, path, *a):
        if path == _DELETE_ROUTE:
            queue.reap(now=time.time() + 600)
        return real(method, path, *a)

    monkeypatch.setattr(hs, "handle", expire)
    out = _call(p, "memory_delete", memory_id="d")
    assert out["deleted"] == 1 and out["results"][0]["queued_save_unresolved"] and _rows(queue) == [("dead", OLD)]
    assert not any(r.get("queued_save_dropped") for r in [*out["results"], *_ledger(home)])


# ---- the outside read of fab2e081, one test per finding
@pytest.mark.parametrize("tool,fact", [("memory_forget", True), ("memory_delete", True), ("memory_forget", False)])
def test_only_a_document_delete_cancels_a_captured_turn(stores, make, quick, tool, fact):
    """8523cfb2a3bf. The turn is the whole document: it is sent, and the change is asked for again."""
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)
    hs.retain({"document_id": "d", "content": "one\ntwo", "metadata": {} if fact else {"capture_scrubbed": "true"}})
    queue = _queued_turn(p)
    out = _call(p, tool, memory_id="fact:" + next(iter(hs.facts)) if fact else "d")
    assert "still being written" in out["results"][0]["error"] and "NOT applied" in out["error"]
    assert _rows(queue) == [("pending", OLD)] and not _deletes(hs)
    assert p._velocity_count(tool.removeprefix("memory_")) == 0
    assert _call(p, "memory_delete", memory_id="d")["results"][0]["queued_save_dropped"] and not _rows(queue)


def test_a_torn_ledger_line_does_not_hide_the_next_reservation(stores, make, monkeypatch):
    """929d08dae0e0. A disk that was full cut a line off; the delete after it is still counted."""
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    for doc in ("a", "b"):
        hs.retain({"document_id": doc, "content": OLD})
    write = os.write
    with monkeypatch.context() as m:
        m.setattr(os, "write", lambda fd, data: write(fd, data[:len(data) // 2]) if b"operation_key" in data else write(fd, data))
        assert "NOT applied" in _call(p, "memory_delete", memory_id="a")["error"] and not _deletes(hs)
    assert not p._ledger_path().read_bytes().endswith(b"\n")
    assert _call(p, "memory_delete", memory_id="b")["deleted"] == 1 and p._velocity_count("delete") == 1


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_window_filled_to_the_cap_drains(stores, make, tool):
    """0d863ff899b0, which did not occur: a replay counts no held ids (_window_open is False in one). It stays so."""
    _, hs, _ = stores
    op = tool.removeprefix("memory_")
    p = make("hindsight", hindsight_atomic_delete=True, **{f"max_{op}_per_hour": 2})
    p._destructive_cfg[f"max_{op}_per_hour"] = 2
    for doc in ("a", "b", "c"):
        hs.retain({"document_id": doc, "content": OLD})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    for doc in ("a", "b"):
        assert _call(p, tool, memory_id=doc)["held"]
    assert "velocity" in _call(p, tool, memory_id="c")["error"]
    assert p._velocity_count(op) == 2
    assert _close() == 0 and _deletes(hs) == ["a", "b"] and p._velocity_count(op) == 2
    assert "velocity" in _call(p, tool, memory_id="c")["error"] and hs.live("c")


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_busy_store_is_asked_again_with_the_same_key(stores, make, monkeypatch, tool):
    """345e548a299b, by the tool: one reservation, however often it is asked."""
    _, hs, home = stores
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    p = make("hindsight", hindsight_atomic_delete=True)
    p._destructive_cfg[f"max_{tool.removeprefix('memory_')}_per_hour"] = 1
    hs.retain({"document_id": "d", "content": OLD})
    hs.writing.add("d")
    real = hs.handle

    def ends(method, path, *a):
        out = real(method, path, *a)
        if len(_deletes(hs)) == 2:
            hs.writing.clear()
        return out
    monkeypatch.setattr(hs, "handle", ends)
    assert _call(p, tool, memory_id="d")["results"][0]["facts"] == 1 and len(_deletes(hs)) == 3
    assert len({b["operation_key"] for _, _, b, *_ in hs.calls if b and "operation_key" in b}) == 1
    assert p._velocity_count(tool.removeprefix("memory_")) == 1


@pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])
def test_a_held_delete_outlives_a_busy_store(stores, make, tool):
    """345e548a299b, by the replay: it stays held, in its place, and the next close applies it."""
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    for doc in ("a", "b"):
        hs.retain({"document_id": doc, "content": OLD})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(p, tool, memory_ids=["a", "b"])["held"]
    hs.writing.add("b")
    assert _close() == 1 and not hindsight_hold._lines(hindsight_hold._rejected())
    row, = map(json.loads, hindsight_hold.held())
    assert row["args"]["memory_ids"] == ["b"] and not row.get("delete_unknown") and hs.live("b")
    hs.writing.clear()
    assert _close() == 0 and not hs.live("b") and _deletes(hs) == ["a", "b", "b"]


def test_a_connection_that_was_never_made_is_not_unknown(stores, make, monkeypatch):
    """The store went away between the inspection and the change: nothing was sent, so the only copy goes back."""
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    pipe = p._get_capture_pipeline()
    assert pipe.enqueue_conclude("d", {"text": OLD})
    inspect = hindsight_backend.HindsightClient.inspect

    def then_down(self, mid):
        snap = inspect(self, mid)
        hs.stop()
        return snap
    monkeypatch.setattr(hindsight_backend.HindsightClient, "inspect", then_down)
    out = _call(p, "memory_delete", memory_id="d")
    assert "was NOT applied" in out["error"] and not out.get("delete_unknown")
    assert _rows(pipe._queue) == [("pending", OLD)] and p._velocity_count("delete") == 0


def test_a_save_that_could_not_be_cancelled_is_not_called_not_found(stores, make, monkeypatch):
    """348138b6bf11, 187c81e3247a. The store has nothing, and this machine's queue is locked."""
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    queue = p._get_capture_pipeline()
    assert queue.enqueue_conclude("d", {"text": OLD})
    with monkeypatch.context() as m:
        _fail_at(m, hs, "queue locked")
        out = _call(p, "memory_delete", memory_id="d")
    row = out["results"][0]
    assert (row["outcome"], row["stored"], row["queued_save_unresolved"]) == ("fail", False, True)
    assert "could not be cancelled" in out["error"] and _ledger(home)[-1]["outcome"] == "fail"
    assert "refused" not in row and _rows(queue._queue) == [("inflight", OLD)]
    queue._queue.reap(now=time.time() + 600)
    assert _rows(queue._queue) == [("dead", OLD)]
    assert _call(p, "memory_delete", memory_id="d")["results"][0]["outcome"] == "not_found"


@pytest.mark.parametrize("tool", ["memory_delete", "memory_forget"])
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
