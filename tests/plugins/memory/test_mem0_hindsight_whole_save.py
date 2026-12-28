"""Forget and delete take all of a save: every fact when the search showed its whole text, and one that is not stored yet.

revert-fails: yes -- without the plugin change every test but the one about another bank or host fails.
"""

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from plugins.memory.mem0 import capture_pipeline as cp
from plugins.memory.mem0 import hindsight_backend
from plugins.memory.mem0.capture_queue import CaptureQueue
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain, _ledger, _waiting

stores, make, quick = backend.stores, backend.make, backend.quick   # its fixtures


@pytest.mark.parametrize("curate", [True, False])
def test_the_id_of_a_saved_text_is_that_of_the_whole_save(stores, make, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=curate)
    _call(p, "memory_conclude", conclusion="one\ntwo\nthree")
    (doc,) = hs.docs
    hs.whole.add(doc)
    hs.retain({"document_id": "other", "content": "four"})

    def found():
        return {r["memory"]: r for r in _call(p, "memory_search", query="what is there")["results"]}
    row = found()["one\ntwo\nthree"]
    assert row["id"] == doc and "same_document" not in row and found()["four"]["id"].startswith("fact:") == curate
    assert _call(p, "memory_forget", memory_id=row["id"])["forgotten"] == 1 and hs.live(doc) == [] and set(found()) == {"four"}
    assert _call(p, "memory_forget", memory_id=row["id"], restore=True)["result"] == "restored"
    assert hs.live(doc) == ["one", "two", "three"] and set(found()) == {"one\ntwo\nthree", "four"}
    assert _call(p, "memory_delete", memory_id=row["id"])["deleted"] == 1
    assert set(hs.docs) == {"other"} and hs.live("other") == ["four"] and len(hs.facts) == 1


@pytest.mark.parametrize("curate", [True, False])
def test_a_delete_drops_a_queued_save_that_is_not_stored_yet_and_says_so(stores, make, curate):
    _, hs, home = stores
    p = make("hindsight", hindsight_curate=curate)
    hs.stop()
    assert _call(p, "memory_conclude", conclusion="the NAS is at .10")["queued"] is True
    hs.start()
    pipe = p._get_capture_pipeline()
    doc = pipe._queue._connect().execute("SELECT idem_key FROM capture_queue").fetchone()[0]
    out = _call(p, "memory_delete", memory_id=doc)
    row, last = out["results"][0], _ledger(home)[-1]
    assert (out["deleted"], row["outcome"], row["queued_save_dropped"]) == (1, "deleted", True) and "not stored yet" in row["note"]
    assert (last["outcome"], last["queued_save_dropped"], p._velocity_count("delete")) == ("ok", True, 1)
    _drain(pipe)
    assert hs.docs == {}
    again = _call(p, "memory_delete", memory_id=doc)   # now it is nowhere
    assert again["deleted"] == 0 and again["results"] == [{"id": doc, "outcome": "not_found"}] and p._velocity_count("delete") == 1


@pytest.mark.parametrize("curate", [True, False])
def test_a_delete_leaves_a_queued_save_for_another_bank_or_host(stores, make, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=curate)
    for other in (f"{hs.url}#someone", "http://elsewhere#ace"):
        left = _waiting(other)
        assert _call(p, "memory_delete", memory_id="turn")["results"] == [{"id": "turn", "outcome": "not_found"}] and left() == 1
        CaptureQueue(cp.default_queue_path())._connect().execute("DELETE FROM capture_queue")


def test_a_delete_takes_a_save_out_of_the_stores_own_queue(stores, make):
    _, hs, _ = stores
    hs.waiting.add("new")
    row, = _call(make("hindsight", hindsight_curate=True), "memory_delete", memory_id="new")["results"]
    assert (row["outcome"], row["queued_dropped"]) == ("deleted", 1) and "not stored yet" in row["note"] and not hs.waiting


@pytest.mark.parametrize("curate", [True, False])
def test_a_save_that_is_being_sent_is_not_said_to_be_not_found(stores, make, quick, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=curate)
    _waiting(p._get_client()._target)
    queue = p._get_capture_pipeline()._queue
    assert queue.lease_one()["idem_key"] == "turn"
    out = _call(p, "memory_delete", memory_id="turn")
    assert out["results"][0]["outcome"] == "fail" and "still being written" in out["results"][0]["error"]
    assert queue.counts()["inflight"] == 1


@pytest.mark.parametrize("curate", [True, False])
@pytest.mark.parametrize("asked", [True, False])
def test_a_delete_in_an_outage_drops_the_waiting_save_and_says_what_is_left(stores, make, curate, asked):
    _, hs, home = stores
    p = make("hindsight", hindsight_curate=curate)
    left = _waiting(p._get_client()._target)
    hs.stop()
    for _ in range(0 if asked else 9):
        p._record_failure()
    assert p._is_breaker_open() == (not asked)
    # one that delete_linked had found, not the caller: the save that waits may say that it still holds
    row, = json.loads(p._delete_ids(p._get_client(), ["turn"], False, held={"linked_to": {"turn": "x"}}))["results"]
    assert row["outcome"] == "fail" and "queued_save_dropped" not in row and left() == 1
    (home / "mem0-destructive-ledger.jsonl").unlink()
    out = _call(p, "memory_delete", memory_id="turn")
    row, = out["results"]
    assert (out["deleted"], row["outcome"], row["queued_save_dropped"], left()) == (0, "fail", True, 0)
    assert row["error"].startswith("queued save dropped; a stored copy, if there is one, was NOT deleted, re-issue")
    assert [r["outcome"] for r in _ledger(home)] == ["pending", "ok", "fail"] and p._velocity_count("delete") == 1
    assert p._is_breaker_open() == (not asked)
    if not asked:   # nothing waits now
        assert "DOWN" in _call(p, "memory_delete", memory_id="turn")["error"]
    hs.start()
    _drain(p._get_capture_pipeline())
    assert hs.docs == {}


def test_a_delete_confirmed_in_one_version_leaves_a_save_that_waits_for_the_deleted_memory(stores, make):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    p._replay_at, hs.version["turn"] = 1.0, "v1"   # a held delete, replayed: its document has gone since, and was saved again
    left = _waiting(p._get_client()._target)
    hs.waiting.add("turn")
    out = json.loads(p._delete_ids(p._get_client(), ["turn"], False, held={"versions": {"turn": "v1"}}))
    assert out["results"] == [{"id": "turn", "outcome": "not_found"}] and left() == 1 and hs.waiting == {"turn"}


WAY_OUT = ("memory_delete by id {} alone (no delete_linked, no confirm_token) drops it and deletes the WHOLE saved turn, every fact in it, "
           "not only the one asked for; use it only if all of it should go, otherwise leave it")


@pytest.mark.parametrize("state, way_out", [
    *((s, "ends by itself: ask again later") for s in ("pending", "processing")),
    ("queued on this machine", WAY_OUT.format("turn") + " and ask again later"),
    *((s, "that save does not end by itself: " + WAY_OUT.format("turn"))
      for s in ("failed", "cancelled", "cancelled, failed, pending, processing"))])
@pytest.mark.parametrize("how", ["linked", "confirmed", "filter"])
def test_a_delete_under_terms_leaves_an_open_save_and_says_its_state_and_the_way_out(stores, make, state, way_out, how):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    hs.retain({"document_id": "turn", "content": "one"})
    if here := state.endswith("machine"):
        left = _waiting(p._get_client()._target)
    else:
        hs.open_saves["turn"] = state
    linked, client = how == "linked", p._get_client()
    held = {"linked_to": {"turn": "x"}} if linked else {"versions": {"turn": "v"}}
    row, = json.loads(p._delete_ids_bulk(client, ["turn"], {"turn": "v"}, {}) if how == "filter" else
                      p._delete_ids(client, ["turn"], False, held=held))["results"]
    assert row["outcome"] == ("kept_live" if linked else "fail") and f"a save of {'it' if linked else 'this memory'} is {state}" in str(row)
    assert (row["note"] if linked else row["error"]).endswith(way_out)
    assert "queued_save_dropped" not in row and hs.live("turn") == ["one"] and (not here or left() == 1)


def test_the_way_out_of_one_refused_fact_names_its_document(stores, make):
    _, hs, _ = stores
    p, doc = make("hindsight", hindsight_curate=True), "d" * 64
    hs.retain({"document_id": doc, "content": "the door code is 1\nanother fact"})
    hs.open_saves[doc] = "cancelled, failed, pending, processing"   # the longest: the reply cuts an error
    asked = {"filter": "door code"}
    row, = _call(p, "memory_delete", **asked, confirm_token=_call(p, "memory_delete", **asked)["confirm_token"])["results"]
    assert row["id"].startswith("fact:") and row["error"].endswith(WAY_OUT.format(doc)) and len(hs.live(doc)) == 2


def test_the_way_out_works_for_a_turn_that_waits_here_while_capture_is_off(stores, make):
    _, hs, _ = stores
    p, doc = make("hindsight", hindsight_curate=True, capture="off"), "d" * 64   # as long as a real one: the reply cuts an error
    hs.retain({"document_id": doc, "content": "the door code is 1\nanother fact"})
    queue = CaptureQueue(cp.default_queue_path())
    assert queue.enqueue(doc, {"text": "text"}, kind="turn", target=p._get_client()._target)
    asked = {"filter": "door code"}
    token = _call(p, "memory_delete", **asked)["confirm_token"]
    row, = _call(p, "memory_delete", **asked, confirm_token=token)["results"]
    assert row["id"].startswith("fact:") and row["outcome"] == "fail" and "ends by itself" not in row["error"]
    assert row["error"].endswith(WAY_OUT.format(doc) + " and ask again later")
    _drain(p._get_capture_pipeline())
    assert queue.counts()["pending"] == 1 and len(hs.live(doc)) == 2   # waiting did not end it
    out = _call(p, "memory_delete", memory_id=doc)
    assert out["deleted"] == 1 and out["results"][0]["queued_save_dropped"] is True
    assert queue.counts().get("pending", 0) == 0 and doc not in hs.docs


@pytest.mark.parametrize("step", ["GET", "PATCH"])
def test_a_delete_that_fails_before_the_store_was_asked_to_delete_keeps_the_waiting_save(stores, make, monkeypatch, step):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=False)
    hs.retain({"document_id": "turn", "content": "one\ntwo"})
    next(iter(hs.facts.values())).update(state="invalidated", invalidation_reason="[FORGOTTEN]")
    left, real = _waiting(p._get_client()._target), hs.handle

    def no_answer(method, path, body, params):
        return (502, {}) if method == step and (method == "PATCH" or params.get("state") == "invalidated") else real(method, path, body, params)
    monkeypatch.setattr(hs, "handle", no_answer)
    row, = _call(p, "memory_delete", memory_id="turn")["results"]
    assert row["outcome"] == "fail" and "queued_save_dropped" not in row and left() == 1 and "turn" in hs.docs


def test_a_stopped_delete_drops_no_waiting_save(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    left = _waiting(p._get_client()._target)
    hs.fail_status = 503
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: True)
    row, = _call(p, "memory_delete", memory_id="turn")["results"]
    assert row["outcome"] == "fail" and "queued_save_dropped" not in row and left() == 1


_DELETES = """
import sys
from plugins.memory.mem0 import Mem0MemoryProvider, capture_pipeline
from plugins.memory.mem0.capture_drain import CaptureDrainWorker
capture_pipeline._DEFAULT_QUEUE_PATH = sys.argv[1]
CaptureDrainWorker.start = lambda self: None
p = Mem0MemoryProvider()
p.initialize("session")
p.handle_tool_call("memory_delete", {"memory_id": "turn"})
"""


@pytest.mark.parametrize("applied", [True, False])
@pytest.mark.parametrize("curate", [True, False])
def test_a_process_that_dies_during_a_delete_never_brings_the_memory_back(stores, make, monkeypatch, tmp_path, curate, applied):
    _, hs, home = stores
    p = make("hindsight", hindsight_curate=curate)
    hs.retain({"document_id": "turn", "content": "one"})
    pipe = p._get_capture_pipeline()
    pipe.enqueue_conclude("turn", {**p._conclude_payload("two"), "text": "two"})
    asked, end, real = threading.Event(), threading.Event(), hs.handle

    def never_answered(method, path, *a):
        if path == "/ext/fleet/memory-delete" or method == "DELETE":
            if applied:
                real(method, path, *a)
            asked.set()
            end.wait(30)
            return 503, {}
        return real(method, path, *a)
    monkeypatch.setattr(hs, "handle", never_answered)
    child = subprocess.Popen([sys.executable, "-c", _DELETES, cp.default_queue_path()], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    try:
        assert asked.wait(60)
        assert pipe._queue.lease_one() is None   # no worker sends it while the store is asked
    finally:
        child.kill()
        child.wait()
        end.set()
    monkeypatch.setattr(hs, "handle", real)
    assert sum(pipe._queue.reap().values()) == 0   # the lease has not ended
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))   # another profile's worker may be the one that reaps
    late = time.time() + hindsight_backend._HOLD_S + 1
    assert pipe._queue.reap(now=late)["dropped"] == 1 and sum(pipe._queue.reap(now=late).values()) == 0
    _drain(pipe)
    assert hs.live("turn") == ([] if applied else ["one"]) and ("turn" in hs.docs) != applied
    last = _ledger(home)[-1]
    assert (last["op"], last["id"], last["queued_save_dropped"], last["outcome"]) == ("delete", "turn", True, "unknown")
    assert last["agent_id"] == p._agent_id and [r["outcome"] for r in _ledger(home)] == ["pending", "unknown"]


def test_a_refused_delete_gives_the_queued_save_back_unmarked(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=False)
    hs.retain({"document_id": "turn", "content": "one"})
    _waiting(p._get_client()._target)
    real = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, *a: (403, {}) if m == "DELETE" else real(m, *a))
    assert _call(p, "memory_delete", memory_id="turn")["results"][0]["outcome"] == "fail"
    queue = p._get_capture_pipeline()._queue
    assert queue.counts()["pending"] == 1
    assert queue.lease_one(lease_s=1)["idem_key"] == "turn"   # the worker that has it now dies: that is no delete's hold
    assert queue.reap(now=time.time() + 2)["requeued_env"] == 1


def test_a_failed_look_at_the_archive_after_a_delete_does_not_bring_the_memory_back(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=False)
    hs.retain({"document_id": "turn", "content": "one"})
    left, real = _waiting(p._get_client()._target), hs.handle

    def refused_once_deleted(method, path, *a):
        return (403, {}) if method == "GET" and "turn" not in hs.docs else real(method, path, *a)
    monkeypatch.setattr(hs, "handle", refused_once_deleted)
    row, = _call(p, "memory_delete", memory_id="turn")["results"]
    assert row["outcome"] == "fail" and row["queued_save_dropped"] is True and left() == 0
    monkeypatch.setattr(hs, "handle", real)
    _drain(p._get_capture_pipeline())
    assert hs.docs == {}


@pytest.mark.parametrize("curate", [True, False])
def test_a_delete_stopped_during_the_look_up_leaves_the_waiting_save(stores, make, monkeypatch, curate):
    p = make("hindsight", hindsight_curate=curate)
    left = _waiting(p._get_client()._target)
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: True)
    row, = _call(p, "memory_delete", memory_id="turn")["results"]
    assert row["outcome"] == "fail" and "stopped" in row["error"] and left() == 1


def test_a_save_dropped_by_a_delete_without_a_clear_answer_uses_the_hourly_cap(stores, make, monkeypatch):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=True)
    left, real = _waiting(p._get_client()._target), hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, path, *a: (503, {}) if path == "/ext/fleet/memory-delete" else real(m, path, *a))
    row, = _call(p, "memory_delete", memory_id="turn")["results"]
    assert (row["outcome"], row["queued_save_dropped"], left(), p._velocity_count("delete")) == ("fail", True, 0, 1)
