"""The keyed forget, restore and delete tools say what the store said and what can be done next, and no state that it did not name."""
import json
import time
import urllib.error
import uuid

import pytest

from plugins.memory.mem0 import _BREAKER_THRESHOLD, hindsight_backend
from tests.plugins.memory import test_mem0_hindsight_atomic_batch as atomic_batch_tests
from tests.plugins.memory import test_mem0_hindsight_atomic_delete as atomic_delete_tests
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_atomic_batch import LINKED, SELECT, writes
from tests.plugins.memory.test_mem0_hindsight_atomic_delete import BUSY, DELETE, FORGET, RETIRE, ROUTE
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _ledger

stores, make = backend.stores, backend.make
store, agent, clock, batch = atomic_delete_tests.store, atomic_delete_tests.agent, atomic_delete_tests.clock, atomic_batch_tests.batch
OFF = "not applied: restore is switched off at the store and nothing was restored; an operator has to switch it on"
WRITING = "not applied: this memory is still being written; ask again when the write has ended"
LOCKED = 409, {"detail": "not applied: another transaction holds this memory; ask again"}
FROZEN = 503, {"detail": "store is read-only", "code": "read_only"}


@pytest.fixture
def curated(batch):
    """The batch store, whose forgets keep their reason and whose typed restore is the route's: (provider, store, {document: fact id})."""
    p, hs, _ = batch
    for fact in hs.facts.values():
        fact.update(state="valid", invalidation_reason=None)
    handle = hs.handle

    def restore(method, path, body, params):
        if path != RETIRE:
            return handle(method, path, body, params)
        doc, named = body["document_id"], body.get("fact_ids")
        mine = {i: f for i, f in hs.facts.items() if f["document_id"] == doc}
        if set(body) - {"bank_id", "document_id", "restore", "fact_ids"} or named == []:
            return 400, {}
        if missing := [i for i in named or () if i not in mine]:
            return 404, {"detail": f"Memory unit '{missing[0]}' not found in this document", "missing": missing}
        back = [i for i, f in mine.items() if (named is None or i in named) and f["state"] == "invalidated"
                and str(f["invalidation_reason"]).startswith("[FORGOTTEN]")]
        for i in back:
            hs.facts[i].update(state="valid", invalidation_reason=None)
        return 200, {"document_id": doc, "restored": back, **({} if named is None else {"unchanged": [i for i in named if i not in back]})}

    hs.handle = restore   # the fixture's own monkeypatch puts the first one back
    return p, hs, {f["document_id"]: "fact:" + i for i, f in hs.facts.items()}


# ---- 2. restore while the store has no route for it


def test_restore_switched_off_is_said_and_costs_no_hourly_slot(make, store):
    store.replies["restore"] = 404, {"detail": "Not Found"}
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True, max_forget_per_hour=1)
    for _ in range(3):
        assert _call(p, FORGET, memory_id="turn", restore=True)["error"] == OFF
    assert p._velocity_count("forget") == 0 and not p._is_breaker_open()
    assert _call(p, FORGET, memory_id="turn")["forgotten"] == 1   # the one slot is still there
    assert "hour" in _call(p, FORGET, memory_id="turn")["error"]


@pytest.mark.parametrize("answer", [{}, {"detail": "no such site"}])
def test_a_404_that_is_not_the_apps_own_is_not_called_switched_off(agent, store, answer):
    store.replies["restore"] = 404, answer
    assert _call(agent, FORGET, memory_id="turn", restore=True)["error"] == "not applied: store refused the request (HTTP 404)"
    assert agent._velocity_count("forget") == 1


def test_a_list_is_not_stopped_by_a_restore_that_is_switched_off(curated, monkeypatch):
    p, hs, _ = curated
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, path, b, q: (404, {"detail": "Not Found"}) if path == RETIRE else handle(m, path, b, q))
    out = _call(p, FORGET, restore=True, memory_ids=["old-0", "old-1", "new"])
    assert [(r["id"], r["outcome"]) for r in out["results"]] == [(i, "restore_off") for i in ("old-0", "old-1", "new")]
    assert out["error"] == OFF and out["restored"] == 0 and p._velocity_count("forget") == 0


def test_a_restore_switched_off_halfway_keeps_the_earlier_success(curated, monkeypatch):
    p, hs, _ = curated
    assert _call(p, FORGET, memory_ids=["old-0", "old-1"])["forgotten"] == 2
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, path, b, q: (404, {"detail": "Not Found"})
                        if path == RETIRE and b["document_id"] != "old-0" else handle(m, path, b, q))
    out = _call(p, FORGET, restore=True, memory_ids=["old-0", "old-1", "new"])
    assert out["restored"] == 1 and hs.live("old-0") and not hs.live("old-1")
    assert [(r["outcome"], r.get("error")) for r in out["results"]] == [("restored", None), ("restore_off", OFF), ("restore_off", OFF)]
    assert "nothing was restored" not in out["error"] and "2 of 3" in out["error"] and "switched off" in out["error"]


@pytest.mark.parametrize("hidden,restored", [(["old-0", "old-1"], 1), (["old-0"], 0)])
def test_a_restore_switched_on_halfway_is_not_said_to_be_off_now(curated, monkeypatch, hidden, restored):
    p, hs, _ = curated
    assert _call(p, FORGET, memory_ids=hidden)["forgotten"] == len(hidden)
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, path, b, q: (404, {"detail": "Not Found"})
                        if path == RETIRE and b["document_id"] == "old-0" else handle(m, path, b, q))
    out = _call(p, FORGET, restore=True, memory_ids=["old-0", "old-1"])
    assert out["restored"] == restored and out["results"][0]["outcome"] == "restore_off" and "error" not in out["results"][1]
    assert "1 of 2" in out["error"] and "was switched off" in out["error"] and "is switched off" not in out["error"]


# ---- 3. what a forget gives, a restore takes


@pytest.mark.parametrize("how", ["id", "ids", "filter"])
def test_a_forget_names_the_document_and_a_restore_takes_what_it_named(curated, how):
    p, hs, _ = curated
    hs.retain({"document_id": "new", "content": "the kettle is copper\nthe lamp is green"})
    kettle, lamp = ("fact:" + next(i for i, f in hs.facts.items() if word in f["text"]) for word in ("kettle", "lamp"))
    assert _call(p, FORGET, memory_id=lamp)["results"][0]["document_id"] == "new"
    if how == "filter":
        dry = _call(p, FORGET, filter="kettle")
        assert dry["preview"] == [{"id": kettle, "document_id": "new"}]
        out = _call(p, FORGET, filter="kettle", confirm_token=dry["confirm_token"])
    else:
        out = _call(p, FORGET, **({"memory_id": kettle} if how == "id" else {"memory_ids": [kettle]}))
    row = out["results"][0]
    assert (row["id"], row["document_id"], row["outcome"]) == (kettle, "new", "forgotten") and not hs.live("new")
    back = _call(p, FORGET, memory_id=row["id"], restore=True)
    assert (back["id"], back["facts"], back["result"]) == (kettle, 1, "restored") and hs.live("new") == ["the kettle is copper"]
    assert [b for _, path, b, *_ in hs.calls if path == RETIRE] == [
        {"bank_id": "ace", "document_id": "new", "restore": True, "fact_ids": [kettle[5:]]}]
    assert _call(p, FORGET, memory_id=row["document_id"], restore=True)["facts"] == 1 and len(hs.live("new")) == 2
    assert _call(p, FORGET, memory_id=kettle, restore=True)["result"] == "nothing eligible to restore"


def test_restore_of_a_list_takes_facts_and_documents(curated):
    p, hs, facts = curated
    ids = [facts["old-0"], "old-1"]
    assert _call(p, FORGET, memory_ids=ids)["forgotten"] == 2
    out = _call(p, FORGET, memory_ids=ids, restore=True)
    assert out["restored"] == 2 and [r["id"] for r in out["results"]] == ids and hs.live("old-0") and hs.live("old-1")


def test_a_restore_that_names_another_fact_is_not_believed(agent, store, stores):
    store.mid = "fact:" + str(uuid.uuid4())
    answer = 200, {"document_id": "turn", "restored": [str(uuid.uuid4())]}
    stores[1].handle = lambda m, path, b, q: answer if path == RETIRE else store.handle(m, path, b, q)
    assert "unconfirmed" in _call(agent, FORGET, memory_id=store.mid, restore=True)["error"]


def test_a_preview_goes_without_the_document_the_store_did_not_name(curated, monkeypatch):
    p, hs, facts = curated
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, path, b, q: (503, {}) if b.get("id") == facts["old-0"] else handle(m, path, b, q))
    dry = _call(p, FORGET, filter="of old")
    assert {r["id"]: r.get("document_id") for r in dry["preview"]} == {facts["old-0"]: None, facts["old-1"]: "old-1"}
    assert dry["confirm_token"] and p._consecutive_failures == 0


def test_a_restore_that_broke_off_names_the_facts_the_store_named(agent, store):
    store.replies["restore"] = 503, {"detail": "not answered: X", "changed": ["a", "b"], "unknown": ["c"]}
    out = _call(agent, FORGET, memory_id="turn", restore=True)
    assert "unconfirmed" in out["error"]
    assert (out["restored_facts"], out["unknown_facts"]) == (["fact:a", "fact:b"], ["fact:c"])


# ---- 4. a save that the store is still writing


@pytest.mark.parametrize("tool,options,verb", [(DELETE, {}, "erase"), (FORGET, {}, "hide"), (FORGET, {"restore": True}, "restore")])
def test_a_save_that_is_being_written_is_waited_for(agent, store, stores, clock, tool, options, verb):
    store.snapshot["queued"] = 1

    def ends(*args):
        answer = store.handle(*args)
        if store.verbs() == ["inspect"] * 3:
            store.snapshot = {**store.snapshot, "queued": 0, "generation": "present:written"}
        return answer

    stores[1].handle = ends
    out = _call(agent, tool, memory_id="turn", **options)
    assert "error" not in out and store.verbs() == ["inspect"] * 4 + [verb]
    assert store.actions[-1].get("generation") == (None if options else "present:written")


def test_a_save_that_does_not_end_is_reported_in_the_routes_words(agent, store, clock):
    store.snapshot["queued"] = 1
    start = atomic_delete_tests.atomic_delete.time.monotonic()
    assert _call(agent, DELETE, memory_id="turn")["error"] == WRITING
    assert set(store.verbs()) == {"inspect"} and len(store.actions) == 4
    assert atomic_delete_tests.atomic_delete.time.monotonic() - start <= hindsight_backend._DELETE_WAIT_S
    assert agent._consecutive_failures == 0 and not agent._ledger_path().exists()


def test_a_stop_ends_the_wait_for_a_save(agent, store, clock, monkeypatch):
    store.snapshot["queued"] = 1
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: len(store.actions) > 1)
    assert "stopped" in _call(agent, DELETE, memory_id="turn")["error"]
    assert store.verbs() == ["inspect"] * 2


def test_a_fact_that_got_a_new_id_during_the_wait_is_searched_again(agent, store, stores, clock):
    store.mid, store.snapshot["queued"] = "fact:" + str(uuid.uuid4()), 1

    def rewritten(*args):
        answer = store.handle(*args)
        store.replies["inspect"] = 404, {"detail": "Memory unit not found"}
        return answer

    stores[1].handle = rewritten
    assert _call(agent, DELETE, memory_id=store.mid)["error"] == "not applied: memory not found; search again for its id now"


@pytest.mark.parametrize("answers", ["cleared", "hangs"])
def test_a_recheck_leaves_the_time_that_the_change_needs(agent, clock, monkeypatch, answers):
    """It starts just before the last moment for one and is slow: it is hung up on, and that is no outage."""
    now, limits = atomic_delete_tests.atomic_delete.time.monotonic, []
    start = now()

    def send(method, path, *, body, deadline, **kw):
        assert body["action"] == "inspect"
        limits.append(deadline - start)
        if len(limits) == 4:   # asked at 15 s
            took = 7 if answers == "cleared" else 60
            if now() + took > deadline:
                clock(deadline - now())
                raise TimeoutError
            clock(took)
            return {**atomic_delete_tests.Store().snapshot, "queued": 0}
        return {**atomic_delete_tests.Store().snapshot, "queued": 1}

    monkeypatch.setattr(agent._get_client(), "_request", send)
    assert _call(agent, DELETE, memory_id="turn") == {"error": WRITING}
    assert limits == pytest.approx([30, 18, 18, 18]) and agent._consecutive_failures == 0


def _socket_timeout():
    error = RuntimeError("Hindsight POST failed: timed out")   # as _request_once words a URLError
    error.__cause__ = urllib.error.URLError(TimeoutError("timed out"))
    return error


@pytest.mark.parametrize("answer,outage", [({"queued": "0"}, True), (RuntimeError("returned invalid JSON"), True),
                                           (ConnectionResetError(), True), (TimeoutError(), False), (_socket_timeout(), False)])
def test_only_a_timeout_of_a_recheck_is_no_outage(agent, clock, monkeypatch, answer, outage):
    """All of them are seen after the last moment for a recheck."""
    asked = []

    def send(method, path, *, body, deadline, **kw):
        asked.append(body["action"])
        if len(asked) == 1:
            return {**atomic_delete_tests.Store().snapshot, "queued": 1}
        clock(deadline - atomic_delete_tests.atomic_delete.time.monotonic() + .01)
        if isinstance(answer, Exception):
            raise answer
        return {**atomic_delete_tests.Store().snapshot, **answer}

    monkeypatch.setattr(agent._get_client(), "_request", send)
    assert _call(agent, DELETE, memory_id="turn")["error"] == ("not applied: store inspection failed" if outage else WRITING)
    assert asked == ["inspect"] * 2 and agent._consecutive_failures == int(outage)


@pytest.mark.parametrize("state", ["failed", "cancelled"])
@pytest.mark.parametrize("tool,options,verb", [(DELETE, {}, "erase"), (FORGET, {}, "hide"), (FORGET, {"restore": True}, "")])
def test_a_save_that_failed_is_said_at_once(agent, store, clock, tool, options, verb, state):
    """Seen by the inspection, or by the change itself. With another save still being written too: that one's end changes nothing."""
    store.snapshot.update(queued=2, open_saves={"processing": 1, state: 1})
    error = _call(agent, tool, memory_id="turn", **options)["error"]
    assert error.startswith("not applied: ") and state in error and "operator" in error and "being written" not in error
    assert store.verbs() == ["inspect"]
    if verb:
        store.snapshot.update(queued=0, open_saves={})
        store.replies[verb] = 409, {**BUSY[1], "open_saves": {state: 1}}
        assert _call(agent, tool, memory_id="turn")["error"] == error and store.verbs() == ["inspect"] * 2 + [verb]
    assert agent._consecutive_failures == 0


@pytest.mark.parametrize("saves", [{"pending": 1}, {"processing": 1, "failed": 0}, None, "failed", ["failed"]])
def test_a_save_not_said_to_have_failed_is_waited_for(agent, store, clock, saves):
    store.snapshot.update(queued=1, open_saves=saves)
    assert _call(agent, DELETE, memory_id="turn")["error"] == WRITING and len(store.actions) == 4


# ---- 5. a memory that another transaction holds


@pytest.mark.parametrize("tool,verb", [(DELETE, "erase"), (FORGET, "hide")])
def test_a_long_lock_is_not_applied_and_no_outage(agent, store, clock, monkeypatch, tool, verb):
    """The store answers after 10 s. A try that is hung up on before that would be an unknown result."""
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", .5)
    client = agent._get_client()
    request, now, tries = client._request, atomic_delete_tests.atomic_delete.time.monotonic, []

    def held(*args, body, deadline, **kw):
        if body["action"] == verb:
            tries.append(deadline - now())
            if tries[-1] < 10:
                clock(tries[-1])
                raise TimeoutError
            clock(10)
        return request(*args, body=body, deadline=deadline, **kw)

    monkeypatch.setattr(client, "_request", held)
    store.replies[verb] = LOCKED
    start = now()
    for _ in range(_BREAKER_THRESHOLD + 1):
        out = _call(agent, tool, memory_id="turn")
        assert out["error"] == "not applied: another transaction holds this memory; ask again later"
    assert len(tries) == 2 * (_BREAKER_THRESHOLD + 1) and "receipt" not in store.verbs()
    assert not agent._is_breaker_open() and now() - start <= hindsight_backend._DELETE_WAIT_S * (_BREAKER_THRESHOLD + 1)


def test_an_unanswered_change_still_leaves_time_to_read_its_receipt(agent, monkeypatch, clock):
    """A slow document: the save ends when little more than one try is left."""
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", .5)
    now, sent = atomic_delete_tests.atomic_delete.time.monotonic, {}
    end = now() + 17.5

    def send(method, path, *, body, deadline, **kw):
        if body["action"] == "inspect":
            return {**atomic_delete_tests.Store().snapshot, "queued": int(now() < end)}
        if body["action"] == "erase":
            sent.update(body, waited=deadline - now())
            clock(deadline - now())
            raise TimeoutError
        return {**{k: sent[k] for k in ("operation_key", "generation", "action")}, "stored": True, "erased": True, "facts": 1,
                "queued_dropped": 0}

    monkeypatch.setattr(agent._get_client(), "_request", send)
    assert _call(agent, DELETE, memory_id="turn")["deleted"] == 1 and sent["waited"] >= 10


# ---- a document that lost a fact


@pytest.mark.parametrize("how", ["id", "ids", "filter"])
def test_a_deleted_fact_says_that_its_document_takes_no_more_text(curated, monkeypatch, how):
    p, hs, facts = curated
    handle, closes = hs.handle, True

    def closed(method, path, body, params):
        code, answer = handle(method, path, body, params)
        if closes and body.get("action") == "erase" and body["id"].startswith("fact:") and code == 200:
            answer["document_closed"] = True
        return code, answer

    monkeypatch.setattr(hs, "handle", closed)
    args = {"id": {"memory_id": facts["old-0"]}, "ids": {"memory_ids": [facts["old-0"]]}, "filter": {"filter": "of old-0"}}[how]
    if how == "filter":
        args["confirm_token"] = _call(p, DELETE, **args)["confirm_token"]
    out = _call(p, DELETE, **args)
    row = out["results"][0]
    assert out["deleted"] == 1 and "old-0" in row["note"] and "takes no new text" in row["note"] and "memory_delete" in row["note"]
    assert (row if how != "id" else out)["receipt"] == list(hs.receipts.values())[-1]
    assert "note" not in _call(p, DELETE, memory_id="new")["results"][0]   # a whole document: its id is free
    closes = False   # a store that does not say it
    assert "note" not in _call(p, DELETE, memory_id=facts["old-1"])["results"][0]


# ---- refusals that said too little


def test_an_unconfirmed_key_says_who_can_look_it_up(agent, store, clock):
    store.replies["erase"] = 504, {}
    out = _call(agent, DELETE, memory_id="turn")
    assert "unconfirmed" in out["error"] and "operator" in out["error"] and "receipt --key" in out["error"] and out["operation_key"]


@pytest.mark.parametrize("how", ["ids", "filter"])
def test_a_replaced_memory_is_not_called_forgotten(batch, how):
    p, hs, home = batch
    fact = next(f for f in hs.facts.values() if f["document_id"] == "old-0")
    fact.update(state="invalidated", invalidation_reason="superseded_by:new")
    args = {"memory_ids": ["old-0"]} if how == "ids" else {"filter": "of old-0"}
    if how == "filter":
        args["confirm_token"] = _call(p, FORGET, **args)["confirm_token"]
    out = _call(p, FORGET, **args)
    assert out["results"][0]["outcome"] == "not_live" and (out["forgotten"], out["not_live"]) == (0, 1)
    assert "does not say which" in out["note"] and "already" not in str(out)
    assert _ledger(home)[-1]["outcome"] == "not_live"


@pytest.mark.parametrize("seen", ["inspect", "hide"])
@pytest.mark.parametrize("mid", ["turn", "fact:" + str(uuid.UUID(int=7))])
def test_a_scrubbed_memory_names_the_ways_out(agent, store, seen, mid):
    store.mid = mid
    if seen == "inspect":
        store.snapshot["hard"] = True
    else:
        store.replies["hide"] = 409, {"reason": "hard"}
    error = _call(agent, FORGET, memory_id=mid)["error"]
    assert "scrubbed" in error and "memory_delete removes" in error
    assert ("other facts by their own fact: ids" in error) is (mid == "turn")


def test_a_refused_reason_names_the_words(agent, store):
    store.replies["hide"] = 400, {"detail": "invalid reason"}
    error = _call(agent, FORGET, memory_id="turn", reason="superseded_by: the new one")["error"]
    assert all(word in error for word in ("superseded_by:", "[SCRUBBED]", "[secret-scrubbed]")) and "the new one" not in error


@pytest.mark.parametrize("mid", ["nowhere", "fact:" + str(uuid.UUID(int=7))])
def test_a_linked_delete_of_an_unknown_id_is_not_found(batch, monkeypatch, mid):
    p, hs, _ = batch
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, path, b, q: (
        404, {"detail": "Memory unit 'x' not found" if mid.startswith("fact:") else "Document not found"})
        if path == LINKED and b["id"] == mid else handle(m, path, b, q))
    out = _call(p, DELETE, memory_ids=["new", mid], delete_linked=True)
    assert out == {"error": f"not applied: {mid}: memory not found"} and not writes(hs) and p._consecutive_failures == 0


@pytest.mark.parametrize("tool,options,verb", [(DELETE, {}, "erase"), (FORGET, {}, "hide"), (FORGET, {"restore": True}, "restore")])
@pytest.mark.parametrize("since", ["inspect", "change"])
def test_a_read_only_store_is_said_and_no_outage(agent, store, tool, options, verb, since):
    store.replies["inspect" if since == "inspect" else verb] = FROZEN
    for _ in range(_BREAKER_THRESHOLD + 1):
        assert "the store is read-only now" in _call(agent, tool, memory_id="turn", **options)["error"]
    assert not agent._is_breaker_open() and "receipt" not in store.verbs()


@pytest.mark.parametrize("refusal,said", [((401, {}), "refused this profile's access"), ((403, {}), "refused this profile's access"),
                                          ((409, {"reason": "isolation"}), "wrong isolation level")])
def test_a_refusal_that_an_operator_has_to_end_says_so(agent, store, refusal, said):
    store.replies["hide"] = refusal
    error = _call(agent, FORGET, memory_id="turn")["error"]
    assert error.startswith("not applied: ") and said in error and "operator" in error


@pytest.mark.parametrize("given,stored", [("no longer true", None), (None, "superseded"), ("a\nb", "a b"), ("x" * 130, "x" * 120)])
@pytest.mark.parametrize("how", ["id", "ids"])
def test_a_reason_that_was_changed_is_in_the_reply(batch, given, stored, how):
    p, hs, _ = batch
    out = _call(p, FORGET, **({"memory_id": "new"} if how == "id" else {"memory_ids": ["new"]}), **({"reason": given} if given else {}))
    assert out["forgotten"] == 1 and out.get("reason") == stored and writes(hs)[-1]["reason"] == (stored or given)


@pytest.mark.parametrize("answer", [[], {}, ["hard"], 7, None])
def test_a_409_whose_reason_is_no_text_is_a_plain_refusal(agent, store, answer):
    store.replies["erase"] = 409, {"reason": answer}
    assert _call(agent, DELETE, memory_id="turn")["error"] == "not applied: store refused the request (HTTP 409)"


@pytest.mark.parametrize("answer", [[], {}, ["changed"], 7, None])
def test_the_legacy_delete_takes_a_409_whose_reason_is_no_text_as_not_applied(make, stores, monkeypatch, answer):
    _, hs, _ = stores
    hs.retain({"document_id": "turn", "content": "keep me"})
    p = make("hindsight", hindsight_curate=True)
    monkeypatch.setattr(hindsight_backend, "_DELETE_WAIT_S", 0)
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, path, b, q: (409, {"detail": "not applied", "reason": answer})
                        if path == "/ext/fleet/memory-delete" else handle(m, path, b, q))
    out = _call(p, DELETE, memory_id="turn")
    assert "not applied, retry: this memory is still being written" in str(out) and hs.live("turn") == ["keep me"]


@pytest.mark.parametrize("tool,args,path", [(DELETE, {"filter": "of old"}, SELECT), (FORGET, {"filter": "of old"}, SELECT),
                                            (DELETE, {"memory_id": "new", "delete_linked": True}, LINKED)])
@pytest.mark.parametrize("refusal,said", [(FROZEN, "the store is read-only now"), ((401, {}), "refused this profile's access (HTTP 401)"),
                                          ((403, {}), "refused this profile's access (HTTP 403)")])
def test_a_refused_lookup_says_what_a_refused_change_says(batch, monkeypatch, tool, args, path, refusal, said):
    p, hs, _ = batch
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, at, b, q: refusal if at == path else handle(m, at, b, q))
    for _ in range(_BREAKER_THRESHOLD + 1):
        error = _call(p, tool, **args)["error"]
        assert error.startswith("not applied: ") and said in error and "operator" in error
    assert not writes(hs) and p._consecutive_failures == 0


@pytest.mark.parametrize("said", ["not answered: X", "not applied: database unavailable"])
@pytest.mark.parametrize("path,args", [(SELECT, {"filter": "of old"}), (LINKED, {"memory_id": "new", "delete_linked": True})])
def test_a_lookup_that_failed_for_another_reason_still_counts_as_an_outage(batch, monkeypatch, path, args, said):
    p, hs, _ = batch
    handle = hs.handle
    monkeypatch.setattr(hs, "handle", lambda m, at, b, q: (503, {"detail": said}) if at == path else handle(m, at, b, q))
    assert _call(p, DELETE, **args)["error"] == "not applied: cannot read or confirm the target set" and p._consecutive_failures == 1


@pytest.mark.parametrize("ts", ["NaN", float("nan")])
def test_a_ledger_row_without_a_time_takes_no_hourly_slot(agent, ts):
    row = {"op": "forget", "agent_id": agent._agent_id, "outcome": "sent", "rows": 1}
    agent._ledger_path().write_text("".join(json.dumps({**row, "ts": at}) + "\n" for at in (ts, time.time())))
    assert agent._velocity_count("forget") == 1
