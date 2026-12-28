"""``hindsight_atomic_delete``: one inspection, one keyed request, one receipt, and nothing of it kept on this side.
A real provider, SQLite queue and ledger against a loopback store."""
import json
import os
import sqlite3
import time

import pytest

from plugins.memory.mem0 import capture_queue, hindsight_backend, hindsight_hold, window
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain, _ledger
from tools.context import set_interrupt

stores, make, quick = backend.stores, backend.make, backend.quick   # its fixtures
OLD, NEW = "the NAS is at .10", "the NAS is at .20"
ROUTE = "/ext/fleet/memory-delete"
TOOLS = pytest.mark.parametrize("tool", ["memory_forget", "memory_delete"])


def _asked(hs, *actions):
    return [b for _, path, b, *_ in hs.calls if path == ROUTE and b.get("action") in actions]


def _sent(hs):
    """The changes the store was asked for."""
    return _asked(hs, "hide", "erase")


def _on(monkeypatch, hs, answer):
    """``answer(body, real)`` for each request to the route; ``real()`` is the store's own answer."""
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda method, path, body, params: answer(
        body, lambda: handle(method, path, body, params)) if path == ROUTE else handle(method, path, body, params))


def _queued_turn(p, key="d"):
    queue = p._get_capture_pipeline()._queue
    assert queue.enqueue(key, {"user": OLD, "assistant": "noted"}, target=p._get_client()._target)
    return queue


def _rows(queue):
    return [(r["idem_key"], r["status"]) for r in queue._connect().execute(
        "SELECT idem_key, status FROM capture_queue ORDER BY idem_key")]


def _files(home):
    return {str(f.relative_to(home)) for f in home.rglob("*") if f.is_file() and "q/mem0.db" not in str(f)}


# ---- 1. one keyed request; a lost answer is looked up, and nothing is sent again
@TOOLS
@pytest.mark.parametrize("lost", [(None, {}), (502, {}), (503, {}), (504, {"detail": "check receipt"}), (200, None), (200, {})])
def test_a_lost_answer_is_read_from_the_receipt(stores, make, monkeypatch, tool, lost):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})

    def answer(body, real):
        out = real()
        return lost if body["action"] in ("hide", "erase") else out
    _on(monkeypatch, hs, answer)
    out = _call(p, tool, memory_id="d")
    change, = _sent(hs)
    look, = _asked(hs, "receipt")
    assert look["operation_key"] == change["operation_key"] == _ledger(home)[-1]["operation_key"]
    assert "error" not in out and out["results"][0]["facts"] == 1 and p._velocity_count(tool.removeprefix("memory_")) == 1


@TOOLS
def test_without_a_receipt_it_says_so_and_stops(stores, make, monkeypatch, quick, tool):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    for doc in ("d", "e"):
        hs.retain({"document_id": doc, "content": OLD})
    _on(monkeypatch, hs, lambda body, real: (None, {}) if body["action"] in ("hide", "erase") else real())   # never arrived
    began = time.monotonic()
    out = _call(p, tool, memory_ids=["d", "e"])
    assert [r["outcome"] for r in out["results"]] == ["unconfirmed", "skipped"] and time.monotonic() - began < 5
    assert "Not confirmed" in out["error"] and "Nothing more will be sent" in out["error"] and "Run it again" in out["error"]
    change, = _sent(hs)
    assert {b["operation_key"] for b in _asked(hs, "receipt")} == {change["operation_key"]} and len(_asked(hs, "receipt")) > 1
    assert p._velocity_count(tool.removeprefix("memory_")) == 0
    line, = _ledger(home)
    assert (line["outcome"], line["operation_key"]) == ("unconfirmed", change["operation_key"])


@TOOLS
def test_a_busy_store_is_asked_again_with_the_same_key(stores, make, monkeypatch, tool):
    _, hs, home = stores
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    hs.writing.add("d")

    def answer(body, real):
        out = real()
        if len(_sent(hs)) == 2:
            hs.writing.clear()
        return out
    _on(monkeypatch, hs, answer)
    assert _call(p, tool, memory_id="d")["results"][0]["facts"] == 1
    keys = [b.get("operation_key") for b in _sent(hs)]
    assert len(keys) == 3 and keys[0] and len(set(keys)) == 1 and len(_ledger(home)) == 1


@TOOLS
def test_busy_does_not_retarget_a_new_save(stores, make, monkeypatch, tool):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)

    def answer(body, real):
        if body["action"] in ("hide", "erase") and len(_sent(hs)) == 1:
            hs.retain({"document_id": "d", "content": NEW})
            return 409, {"detail": "not applied: busy"}
        return real()
    _on(monkeypatch, hs, answer)
    out = _call(p, tool, memory_id="d")
    first, second = _sent(hs)
    assert first == second and len(_asked(hs, "inspect")) == 1
    assert "changed" in out["error"] and hs.live("d") == [NEW]


def test_restore_is_not_a_capture_scrub(stores, make):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD, "metadata": {"capture_scrubbed": "true"}})
    next(iter(hs.facts.values())).update(state="invalidated", invalidation_reason="[FORGOTTEN] test")
    out = _call(p, "memory_forget", memory_id="d", restore=True)
    assert "cannot restore a scrubbed secret" in out["error"]
    assert "d" in hs.docs and len(hs.facts) == 1 and not hs.live("d")
    assert all(method == "GET" for method, *_ in hs.calls)


@pytest.mark.parametrize("curate", [False, True])
def test_capture_scrub_uses_the_original_document_delete(stores, make, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=curate)
    hs.retain({"document_id": "d", "content": OLD})
    p._get_client().update("d", metadata={"forgotten": True, "capture_scrubbed": True})
    assert not hs.docs and not hs.facts and not hs.receipts
    assert [method for method, *_ in hs.calls] == ["GET", "DELETE", "GET"]


@pytest.mark.parametrize("guard", ["version", "link"])
def test_guarded_save_refuses_the_batch_before_any_drop(stores, make, guard):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)
    hs.retain({"document_id": "d", "content": OLD + "\n" + NEW})
    a, b = ["fact:" + fid for fid in hs.facts]
    pipe = p._get_capture_pipeline()
    for doc in ("d", "other"):
        assert pipe.enqueue_conclude(doc, {"text": NEW})
    versions, links = ({b: "v"}, {}) if guard == "version" else ({}, {b: a})
    out = json.loads(p._get_client().change_all(p, "delete", ["other", a, b], versions, links, {}))
    assert "NOT applied" in out["error"] and not _sent(hs)
    assert _rows(pipe._queue) == [("d", "pending"), ("other", "pending")]


def test_partial_failure_names_the_refused_change(stores, make):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)
    for doc in ("first", "second"):
        hs.retain({"document_id": doc, "content": OLD})
    out = json.loads(p._get_client().change_all(p, "delete", ["first", "second"], {"second": "old"}, {}, {}))
    assert out["deleted"] == 1 and "first" not in hs.docs and hs.live("second") == [OLD]
    assert "second" in out["error"] and "earlier changes still took effect" in out["error"]


def test_the_wait_ends_before_another_attempt(stores, make, monkeypatch):
    """Each refusal takes 0.2 s of a 0.3 s wait: the second one is the last."""
    _, hs, _ = stores
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    monkeypatch.setattr(hindsight_backend, "_DELETE_WAIT_S", 0.3)
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    now = [1000.0]
    monkeypatch.setattr(hindsight_backend.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(hindsight_backend.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))

    def slow(body, real):
        if body["action"] == "inspect":
            return real()
        now[0] += 0.2
        return 409, {"detail": "not applied: busy"}
    _on(monkeypatch, hs, slow)
    assert "NOT applied" in _call(p, "memory_delete", memory_id="d")["error"] and len(_sent(hs)) == 2


def test_a_fact_that_goes_while_the_store_is_busy_is_not_found(stores, make, monkeypatch):
    _, hs, _ = stores
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)
    hs.retain({"document_id": "d", "content": OLD})
    fact, = hs.facts

    def answer(body, real):
        if body["action"] == "inspect":
            return real()
        if not hs.facts:
            return real()   # a retry of the mutation now gets the store's 404
        hs.facts.clear()
        return 409, {"detail": "not applied: busy"}
    _on(monkeypatch, hs, answer)
    out = _call(p, "memory_delete", memory_id=f"fact:{fact}")
    assert out["results"][0]["outcome"] == "not_found" and "error" not in out and p._velocity_count("delete") == 0


# ---- 2. nothing is held, and nothing is replayed
@pytest.mark.parametrize("call", [("memory_forget", {"memory_id": "d"}), ("memory_delete", {"memory_ids": ["d"]}),
                                  ("memory_forget", {"memory_id": "d", "restore": True}), ("memory_delete", {"filter": "NAS"})])
def test_a_maintenance_window_refuses_it_and_holds_nothing(stores, make, call):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)
    hs.retain({"document_id": "d", "content": OLD})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    tool, args = call
    assert "NOT applied and is not held" in _call(p, tool, **args)["error"]
    assert not hindsight_hold.held() and not hs.calls
    assert _call(p, "memory_conclude", conclusion=NEW)["held"]   # a save still is
    assert window.main(["close", "--store", "hindsight"]) == 0 and hs.live("d") == [OLD]
    assert not _sent(hs)


def test_a_window_that_opens_during_the_call_holds_nothing(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    count = p._velocity_count

    def opens(op):
        assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
        return count(op)
    monkeypatch.setattr(p, "_velocity_count", opens)
    assert "is not held" in _call(p, "memory_forget", memory_id="d")["error"] and not hindsight_hold.held() and not hs.calls


def test_window_closing_during_hold_cannot_journal_a_delete(stores, make, monkeypatch):
    p = make("hindsight", hindsight_atomic_delete=True)
    checks = iter([True, False])
    monkeypatch.setattr(p, "_window_open", lambda: next(checks))
    assert "is not held" in p._hold("memory_delete", {"memory_id": "d"})["error"]
    assert not hindsight_hold.held()


@pytest.mark.parametrize("during", ["inspect", "erase"])
def test_maintenance_stops_the_next_send(stores, make, monkeypatch, during):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 0.02)

    def answer(body, real):
        if body["action"] == during and len(_asked(hs, during)) == 1:
            monkeypatch.setattr(p, "_window_open", lambda: True)
            if during == "erase":
                return 409, {"detail": "not applied: busy"}
        return real()
    _on(monkeypatch, hs, answer)
    out = _call(p, "memory_delete", memory_id="d")
    assert "is not held" in out["error"] and len(_sent(hs)) == int(during == "erase")
    assert hs.live("d") == [OLD] and not hindsight_hold.held()


def test_one_held_before_the_switch_is_set_aside_not_replayed(stores, make):
    _, hs, _ = stores
    hs.retain({"document_id": "d", "content": OLD})
    assert window.main(["open", "--store", "hindsight", "--minutes", "5"]) == 0
    assert _call(make("hindsight"), "memory_delete", memory_id="d")["held"]
    make("hindsight", hindsight_atomic_delete=True)
    assert window.main(["close", "--store", "hindsight"]) == 1
    assert hs.live("d") == [OLD] and not _sent(hs) and not hindsight_hold.held()
    assert len(hindsight_hold._lines(hindsight_hold._rejected())) == 1


@TOOLS
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_caller_that_dies_leaves_nothing_behind(stores, make, monkeypatch, tool, when):
    """No hold, no journal, no ledger line, no file: the store's receipt is the only record."""
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    pipe = p._get_capture_pipeline()
    assert pipe.enqueue_conclude("d", {"text": OLD})
    p._ledger_append({"op": "delete", "outcome": "ok", "rows": 1})
    before, ledger = _files(home), p._ledger_path().read_bytes()
    real = hindsight_backend.HindsightClient._curation

    def no_record():
        assert _files(home) == before and not _rows(pipe._queue)
        assert p._ledger_path().read_bytes() == ledger

    def dies(self, mid, action, **fields):
        if action != "inspect":
            if when == "after":
                real(self, mid, action, **fields)
            no_record()   # before SystemExit unwinds any finally blocks
            raise SystemExit
        return real(self, mid, action, **fields)
    with monkeypatch.context() as m:
        m.setattr(hindsight_backend.HindsightClient, "_curation", dies)
        with pytest.raises(SystemExit):
            _call(p, tool, memory_id="d")
    no_record()
    assert len(hs.receipts) == int(when == "after")
    hs.calls.clear()
    pipe._queue.reap(now=time.time() + 600)
    _drain(pipe)
    assert not hs.calls


# ---- 3. a save that waits here goes first, in one transaction, or the whole call is refused
@TOOLS
def test_the_queued_save_is_gone_before_anything_is_sent(stores, make, monkeypatch, tool):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    pipe, seen = p._get_capture_pipeline(), []
    for doc in ("a", "b", "other"):
        assert pipe.enqueue_conclude(doc, {"text": OLD})

    def answer(body, real):
        seen.append(_rows(pipe._queue))
        return real()
    _on(monkeypatch, hs, answer)
    out = _call(p, tool, memory_ids=["a", "b"])
    assert seen and all(rows == [("other", "pending")] for rows in seen)
    assert _rows(pipe._queue) == [("other", "pending")] and not hs.docs
    assert all(r["queued_save_dropped"] and r["outcome"] in ("deleted", "forgotten") for r in out["results"])
    assert [(r["outcome"], r["rows"]) for r in _ledger(home)] == [("ok", 1)] * 2


@TOOLS
@pytest.mark.parametrize("why", ["locked", "sending"])
def test_when_the_queue_cannot_be_cleared_nothing_is_sent(stores, make, monkeypatch, quick, tool, why):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    for doc in ("a", "b"):
        hs.retain({"document_id": doc, "content": OLD})
    queue = p._get_capture_pipeline()
    assert queue.enqueue_conclude("a", {"text": OLD}) and queue.enqueue_conclude("b", {"text": OLD})
    connect = sqlite3.connect

    def locked(*a, **kw):
        raise sqlite3.OperationalError("database is locked")
    if why == "locked":
        monkeypatch.setattr(sqlite3, "connect", locked)
    else:
        connect(queue._queue.db_path).executescript("UPDATE capture_queue SET status='inflight', leased_until=9e9 WHERE idem_key='b'")
    out = _call(p, tool, memory_ids=["a", "b"])
    monkeypatch.setattr(sqlite3, "connect", connect)
    assert [r["outcome"] for r in out["results"]] == ["fail", "skipped"] and "NOT applied" in out["error"]
    assert not hs.calls and _rows(queue._queue) == [("a", "pending"), ("b", "inflight" if why == "sending" else "pending")]
    assert not any("queued_save_dropped" in r for r in out["results"])


@pytest.mark.parametrize("tool,fact", [("memory_forget", True), ("memory_delete", True), ("memory_forget", False)])
def test_only_a_document_delete_cancels_a_captured_turn(stores, make, quick, tool, fact):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)
    hs.retain({"document_id": "d", "content": "one\ntwo"})
    queue = _queued_turn(p)
    out = _call(p, tool, memory_id="fact:" + next(iter(hs.facts)) if fact else "d")
    assert "still being written" in out["error"] and _rows(queue) == [("d", "pending")] and not _sent(hs)
    assert _call(p, "memory_delete", memory_id="d")["results"][0]["queued_save_dropped"] and not _rows(queue)


@TOOLS
def test_a_store_that_is_down_is_said_with_what_became_of_the_save(stores, make, tool):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    pipe = p._get_capture_pipeline()
    assert pipe.enqueue_conclude("d", {"text": OLD})
    hs.stop()
    out = _call(p, tool, memory_ids=["d", "e"])
    assert "waited on this machine is dropped" in out["error"] and "NOT applied" in out["error"]
    assert out["results"][0]["queued_save_dropped"] and not _rows(pipe._queue) and not hindsight_hold.held()
    line, = _ledger(home)
    assert (line["outcome"], line["queued_save_dropped"]) == ("partial", True)


def test_a_store_that_goes_after_the_inspection_was_sent_nothing(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    real = hindsight_backend.HindsightClient._curation

    def then_down(self, mid, action, **fields):
        out = real(self, mid, action, **fields)
        hs.stop()
        return out
    monkeypatch.setattr(hindsight_backend.HindsightClient, "_curation", then_down)
    out = _call(p, "memory_delete", memory_id="d")
    assert "NOT applied" in out["error"] and out["results"][0]["outcome"] == "fail" and hs.live("d") == [OLD]


# ---- 4. the hourly cap counts what a receipt says was changed
@TOOLS
def test_only_a_change_counts_against_the_cap(stores, make, monkeypatch, quick, tool):
    _, hs, _ = stores
    op = tool.removeprefix("memory_")
    p = make("hindsight", hindsight_atomic_delete=True)
    p._destructive_cfg[f"max_{op}_per_hour"] = 1
    for doc in ("a", "b"):
        hs.retain({"document_id": doc, "content": OLD})
    with monkeypatch.context() as m:
        for refusal in ((422, {}), (409, {"reason": "changed"}), (409, {"detail": "not applied: busy"}), (None, {})):
            _on(m, hs, lambda body, real, refusal=refusal: refusal if body["action"] in ("hide", "erase") else real())
            assert "error" in _call(p, tool, memory_id="a")
    assert _call(p, tool, memory_id="nobody")["results"][0]["outcome"] == "not_found" and p._velocity_count(op) == 0
    assert _call(p, tool, memory_id="a")["results"][0]["facts"] == 1 and p._velocity_count(op) == 1
    assert "velocity" in _call(p, tool, memory_id="b")["error"] and hs.live("b") == [OLD]


def test_a_damaged_ledger_line_hides_only_itself(stores, make, monkeypatch):
    """The disk was full inside a character of an id; the lines before and after it still count."""
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    for doc in ("a", "\u00e9", "b"):
        hs.retain({"document_id": doc, "content": OLD})
    assert _call(p, "memory_delete", memory_id="a")["deleted"] == 1
    write = os.write
    with monkeypatch.context() as m:
        m.setattr(os, "write", lambda fd, data: write(fd, data[:data.index("\u00e9".encode()) + 1]) if "\u00e9".encode() in data
                  else write(fd, data))
        assert _call(p, "memory_delete", memory_id="\u00e9")["deleted"] == 1
    assert p._ledger_path().read_bytes().endswith(b"\xc3")
    assert _call(p, "memory_delete", memory_id="b")["deleted"] == 1 and p._velocity_count("delete") == 2


def test_a_ledger_that_cannot_be_written_does_not_change_the_answer(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})

    def full(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(capture_queue, "append_ledger", full)
    out = _call(p, "memory_delete", memory_id="d")
    assert out["deleted"] == 1 and "error" not in out and len(_sent(hs)) == 1 and not hs.docs


# ---- 5. a cancelled call: looked at once, right before the request
@pytest.mark.parametrize("during", ["inspect", "erase"])
def test_a_cancel_counts_until_the_request_is_sent(stores, make, monkeypatch, during):
    import threading
    _, hs, _ = stores
    p, me = make("hindsight", hindsight_atomic_delete=True), threading.get_ident()
    hs.retain({"document_id": "d", "content": OLD})

    def answer(body, real):
        out = real()
        if body["action"] == during:
            set_interrupt(True, me)
            return (None, {}) if during == "erase" else out   # the answer is lost too: the receipt is still read
        return out
    _on(monkeypatch, hs, answer)
    try:
        out = _call(p, "memory_delete", memory_id="d")
    finally:
        set_interrupt(False)
    assert len(_sent(hs)) == out["deleted"] == int(during == "erase") and bool(hs.docs) == (during == "inspect")
    assert ("stopped" in str(out)) == (during == "inspect")


def test_nothing_comes_between_the_look_and_the_request(stores, make, monkeypatch):
    """A cancel during a wait there (a ledger's lock, a full disk) would be missed."""
    _, hs, _ = stores
    p, events = make("hindsight", hindsight_atomic_delete=True), []
    hs.retain({"document_id": "d", "content": OLD})
    append = capture_queue.append_ledger
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: events.append("look"))
    monkeypatch.setattr(capture_queue, "append_ledger", lambda *a: (events.append("ledger"), append(*a)))
    _on(monkeypatch, hs, lambda body, real: (events.append(body["action"]), real())[1])
    assert _call(p, "memory_delete", memory_id="d")["deleted"] == 1
    assert events == ["inspect", "look", "erase", "ledger"]


def test_an_unconfirmed_change_stays_unconfirmed_in_the_ledger_when_a_save_was_dropped(stores, make, monkeypatch, quick):
    _, hs, home = stores
    p = make("hindsight", hindsight_atomic_delete=True)
    hs.retain({"document_id": "d", "content": OLD})
    assert p._get_capture_pipeline().enqueue_conclude("d", {"text": NEW})
    _on(monkeypatch, hs, lambda body, real: (None, {}) if body["action"] in ("hide", "erase") else real())
    out = _call(p, "memory_delete", memory_id="d")
    assert "waited on this machine is dropped" in out["error"] and "Not confirmed" in out["error"]
    line, = _ledger(home)
    assert (line["outcome"], line["queued_save_dropped"], line["rows"]) == ("unconfirmed", True, 0)
    assert p._velocity_count("delete") == 0
