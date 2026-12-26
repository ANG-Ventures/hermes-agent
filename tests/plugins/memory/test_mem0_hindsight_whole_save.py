"""Forget and delete take all of a save: every fact when the search showed its whole text, and one that is not stored yet.

revert-fails: yes -- without the plugin change every test but the one about another bank or host fails.
"""

import json

import pytest

from plugins.memory.mem0 import capture_pipeline as cp
from plugins.memory.mem0.capture_queue import CaptureQueue
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _drain, _ledger, _waiting

stores, make, quick = backend.stores, backend.make, backend.quick   # its fixtures


@pytest.mark.parametrize("curate", [True, False])
def test_the_id_of_a_saved_text_is_that_of_the_whole_save(stores, make, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=curate)
    _call(p, "mem0_conclude", conclusion="one\ntwo\nthree")
    (doc,) = hs.docs
    hs.whole.add(doc)
    hs.retain({"document_id": "other", "content": "four"})

    def found():
        return {r["memory"]: r for r in _call(p, "mem0_search", query="what is there")["results"]}
    row = found()["one\ntwo\nthree"]
    assert row["id"] == doc and "same_document" not in row and found()["four"]["id"].startswith("fact:") == curate
    assert _call(p, "mem0_forget", memory_id=row["id"])["forgotten"] == 1 and hs.live(doc) == [] and set(found()) == {"four"}
    assert _call(p, "mem0_forget", memory_id=row["id"], restore=True)["result"] == "restored"
    assert hs.live(doc) == ["one", "two", "three"] and set(found()) == {"one\ntwo\nthree", "four"}
    assert _call(p, "mem0_delete", memory_id=row["id"])["deleted"] == 1
    assert set(hs.docs) == {"other"} and hs.live("other") == ["four"] and len(hs.facts) == 1


@pytest.mark.parametrize("curate", [True, False])
def test_a_delete_drops_a_queued_save_that_is_not_stored_yet_and_says_so(stores, make, curate):
    _, hs, home = stores
    p = make("hindsight", hindsight_curate=curate)
    hs.stop()
    assert _call(p, "mem0_conclude", conclusion="the NAS is at .10")["queued"] is True
    hs.start()
    pipe = p._get_capture_pipeline()
    doc = pipe._queue._connect().execute("SELECT idem_key FROM capture_queue").fetchone()[0]
    out = _call(p, "mem0_delete", memory_id=doc)
    row, last = out["results"][0], _ledger(home)[-1]
    assert (out["deleted"], row["outcome"], row["queued_save_dropped"]) == (1, "deleted", True) and "not stored yet" in row["note"]
    assert (last["outcome"], last["queued_save_dropped"], p._velocity_count("delete")) == ("ok", True, 1)
    _drain(pipe)
    assert hs.docs == {}
    again = _call(p, "mem0_delete", memory_id=doc)   # now it is nowhere
    assert again["deleted"] == 0 and again["results"] == [{"id": doc, "outcome": "not_found"}] and p._velocity_count("delete") == 1


@pytest.mark.parametrize("curate", [True, False])
def test_a_delete_leaves_a_queued_save_for_another_bank_or_host(stores, make, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=curate)
    for other in (f"{hs.url}#someone", "http://elsewhere#ace"):
        left = _waiting(other)
        assert _call(p, "mem0_delete", memory_id="turn")["results"] == [{"id": "turn", "outcome": "not_found"}] and left() == 1
        CaptureQueue(cp.default_queue_path())._connect().execute("DELETE FROM capture_queue")


def test_a_delete_takes_a_save_out_of_the_stores_own_queue(stores, make):
    _, hs, _ = stores
    hs.waiting.add("new")
    row, = _call(make("hindsight", hindsight_curate=True), "mem0_delete", memory_id="new")["results"]
    assert (row["outcome"], row["queued_dropped"]) == ("deleted", 1) and "not stored yet" in row["note"] and not hs.waiting


@pytest.mark.parametrize("curate", [True, False])
def test_a_save_that_is_being_sent_is_not_said_to_be_not_found(stores, make, quick, curate):
    _, hs, _ = stores
    p = make("hindsight", hindsight_curate=curate)
    _waiting(p._get_client()._target)
    queue = p._get_capture_pipeline()._queue
    assert queue.lease_one()["idem_key"] == "turn"
    out = _call(p, "mem0_delete", memory_id="turn")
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
    out = _call(p, "mem0_delete", memory_id="turn")
    row, = out["results"]
    assert (out["deleted"], row["outcome"], row["queued_save_dropped"], left()) == (0, "fail", True, 0)
    assert row["error"].startswith("queued save dropped; a stored copy, if there is one, was NOT deleted, re-issue")
    assert [r["outcome"] for r in _ledger(home)] == ["pending", "ok", "fail"] and p._velocity_count("delete") == 1
    assert p._is_breaker_open() == (not asked)
    if not asked:   # nothing waits now
        assert "DOWN" in _call(p, "mem0_delete", memory_id="turn")["error"]
    hs.start()
    _drain(p._get_capture_pipeline())
    assert hs.docs == {}
