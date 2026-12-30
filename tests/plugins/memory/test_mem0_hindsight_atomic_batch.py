"""Wider agent calls use only the single-target protocol, including on partial failure."""
import json
import uuid

import pytest

from plugins.memory.mem0 import _BREAKER_THRESHOLD, atomic_batch, atomic_delete, capture_pipeline, hindsight_backend, hindsight_hold, window
from plugins.memory.mem0.capture_queue import CaptureQueue
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_atomic_delete import DELETE, FORGET, RETIRE, ROUTE
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _ledger

stores, make = backend.stores, backend.make
LINKED, SELECT = "/ext/fleet/linked", "/ext/fleet/select"


@pytest.fixture
def batch(stores, make, monkeypatch):
    mem0, hs, home = stores
    backend._chain(hs)
    mem0.seed("new", "keep")
    hs.receipts = {}
    hs.refuse = {}
    handle = hs.handle

    def live(mid):
        return [f for f in hs.facts.values() if f["state"] == "valid" and
                mid == ("fact:" + f["id"] if mid.startswith("fact:") else f["document_id"])]

    def request(method, path, body, params):
        if method != "POST" or body.get("bank_id") != "ace":
            return 400, {}
        if path in (LINKED, SELECT):
            return handle(method, path, body, params)
        if path == RETIRE and body.get("restore") is True:
            return 200, {"document_id": body["document_id"], "restored": ["eligible"]}
        if path != ROUTE:
            return 405, {}
        mid, action, key = body["id"], body["action"], body.get("operation_key")
        if action != "inspect" and not key:
            return 400, {}
        if action == "receipt":
            return 200, hs.receipts.get(key, {"pending": True})
        doc = hs.facts[mid[5:]]["document_id"] if mid.startswith("fact:") else mid
        generation = "present:" + mid
        if action == "inspect":
            return 200, dict(document_id=doc, generation=generation, stored=doc in hs.docs,
                             queued=0, hard=False, live=len(live(mid)), facts=1)
        if mid in hs.refuse:
            return hs.refuse[mid]
        if body.get("generation") != generation or body.get("version", "v") != hs.version.get(mid, "v"):
            return 409, {"reason": "changed"}
        if action == "erase":
            code, result = hs.memory_delete(mid, body.get("version"), body.get("linked"))
            if code != 200:
                return code, result
        elif action == "hide":
            if not (hiding := live(mid)):
                return 409, {"reason": "nothing"}
            for fact in hiding:
                fact.update(state="invalidated", invalidation_reason="[FORGOTTEN]")
        else:
            return 400, {}
        hs.receipts[key] = dict(action=action, generation=generation, operation_key=key,
                                stored=True, erased=action == "erase", facts=1, queued_dropped=0)
        return 200, hs.receipts[key]

    monkeypatch.setattr(hs, "handle", request)
    p = make("hindsight", hindsight_atomic_delete=True)
    yield p, hs, home
    assert not mem0.calls and mem0.rows["new"]["memory"] == "keep"
    assert not hindsight_hold.held()
    for method, path, body, *_ in hs.calls:
        assert method == "POST" and path in (ROUTE, RETIRE, LINKED, SELECT)
        assert body["bank_id"] == "ace"
        if path == ROUTE and body["action"] != "inspect":
            assert uuid.UUID(body["operation_key"])


def writes(hs):
    return [b for _, path, b, *_ in hs.calls if path == ROUTE and b["action"] in ("hide", "erase")]


@pytest.mark.parametrize("tool,count", [(FORGET, "forgotten"), (DELETE, "deleted")])
def test_each_id_owns_its_attempt_and_stops_at_the_first_failure(batch, tool, count):
    p, hs, home = batch
    hs.retain({"document_id": "old-0", "content": "live again"})
    hs.refuse["old-1"] = 409, {"reason": "changed"}
    out = _call(p, tool, memory_ids=["old-0", "old-0", "old-1", "new"])
    assert out[count] == 1 and "old-1" in out["error"]
    assert [(r["id"], r["outcome"]) for r in out["results"]] == [("old-0", count), ("old-1", "fail"), ("new", "skipped")]
    assert len({b["operation_key"] for b in writes(hs)}) == 2
    assert out["results"][0]["receipt"] == next(iter(hs.receipts.values()))
    assert [r["outcome"] for r in _ledger(home)] == ["sent", "ok", "sent", "fail"]
    assert all(b["id"] != "new" for _, _, b, *_ in hs.calls)


def test_lost_answer_stops_batch_and_names_key(batch, monkeypatch):
    p, hs, _ = batch
    hs.refuse["old-1"] = 504, {}
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: any(b.get("action") == "receipt" for _, _, b, *_ in hs.calls))
    out = _call(p, DELETE, memory_ids=["old-0", "old-1", "new"])
    assert out["deleted"] == 1 and "unconfirmed" in out["error"]
    assert out["results"][1]["operation_key"] == writes(hs)[1]["operation_key"] == hs.calls[-1][2]["operation_key"]
    assert [b["action"] for _, _, b, *_ in hs.calls] == ["inspect", "erase", "inspect", "erase", "receipt"]


def test_later_queued_id_stays_intact(batch):
    p, hs, _ = batch
    q = CaptureQueue(capture_pipeline.default_queue_path())
    assert q.enqueue("old-1", {"text": "queued"}, kind="conclude", target=p._get_client()._target)
    out = _call(p, DELETE, memory_ids=["old-0", "old-1", "new"])
    assert out["deleted"] == 1 and "queued" in out["results"][1]["error"] and q.counts()["pending"] == 1
    assert set(hs.docs) == {"old-1", "new"}


def test_linked_preview_is_bound_to_roots_versions_and_roles(batch):
    p, hs, home = batch
    args = dict(memory_id="new", delete_linked=True)
    dry = _call(p, DELETE, **args)
    assert [r["id"] for r in dry["preview"]] == ["old-0", "old-1", "new"] and dry["linked"] == 2
    assert dry["preview"][0]["linked_to"] == "new" and not writes(hs)
    assert hs.calls[0][2]["agent_id"] == "apollo"
    token = dry["confirm_token"]
    assert "error" in _call(p, DELETE, memory_ids=["old-0", "new"], delete_linked=True, confirm_token=token)
    hs.version["old-1"] = "replacement"
    assert "changed" in _call(p, DELETE, confirm_token=token, **args)["error"] and not writes(hs)
    hs.version.clear()
    out = _call(p, DELETE, confirm_token=token, **args)
    assert (out["deleted"], out["linked_deleted"]) == (3, 2) and not hs.docs
    assert [(b["id"], b.get("linked", False), b["version"]) for b in writes(hs)] == [
        ("old-0", True, "v"), ("old-1", True, "v"), ("new", False, "v")]
    assert [r.get("linked_to") for r in _ledger(home) if r["outcome"] == "sent"] == ["new", "new", None]


def test_a_live_link_is_never_erased(batch):
    p, hs, _ = batch
    hs.retain({"document_id": "old-0", "content": "live again"})
    _, out = backend._linked(p)
    assert out["linked_kept"] == 1 and out["deleted"] == 0 and len(hs.docs) == 3
    assert [r["outcome"] for r in out["results"]] == ["kept_live", "skipped", "skipped"]
    assert "error" not in out and len(writes(hs)) == 1

@pytest.mark.parametrize("blocked", ["old-0", "new"])
def test_finish_first_chain_before_next_root(batch, blocked):
    p, hs, _ = batch
    hs.links["new"] = {"ids": ["old-0"]}
    hs.refuse[blocked] = 409, {"reason": "changed"}
    args = dict(memory_ids=["new", "old-1"], delete_linked=True)
    dry = _call(p, DELETE, **args)
    out = _call(p, DELETE, **args, confirm_token=dry["confirm_token"])
    assert out["deleted"] == int(blocked == "new") and "old-1" in hs.docs
    assert [r["id"] for r in dry["preview"]] == ["old-0", "new", "old-1"]
    assert out["results"][-1] == {"id": "old-1", "outcome": "skipped"}
    assert [b["id"] for b in writes(hs)] == (["old-0"] if blocked == "old-0" else ["old-0", "new"])


def test_reversed_roots_cannot_move_a_delete_before_a_live_link(batch):
    p, hs, home = batch
    hs.retain({"document_id": "old-0", "content": "live again"})
    hs.links["new"] = {"ids": ["old-0"]}
    dry = _call(p, DELETE, memory_ids=["new", "old-1"], delete_linked=True)
    out = _call(p, DELETE, memory_ids=["old-1", "new"], delete_linked=True, confirm_token=dry["confirm_token"])
    assert out["deleted"] == 0 and len(hs.docs) == 3
    assert [r["id"] for r in out["results"]] == [r["id"] for r in dry["preview"]] == ["old-0", "new", "old-1"]
    assert [r["outcome"] for r in out["results"]] == ["kept_live", "skipped", "skipped"]
    assert [r["outcome"] for r in _ledger(home)] == ["sent", "kept_live"]
    assert "error" not in out and [b["id"] for b in writes(hs)] == ["old-0"]


def test_linked_store_order_drift_refuses_before_mutation(batch):
    p, hs, _ = batch
    dry = _call(p, DELETE, memory_id="new", delete_linked=True)
    hs.links["new"]["ids"].reverse()
    out = _call(p, DELETE, memory_id="new", delete_linked=True, confirm_token=dry["confirm_token"])
    assert "changed" in out["error"] and not writes(hs) and len(hs.docs) == 3


def test_shared_predecessor_runs_once_for_its_preview_parent(batch):
    p, hs, _ = batch
    hs.links["new"] = hs.links["old-1"] = {"ids": ["old-0"]}
    dry = _call(p, DELETE, memory_ids=["new", "old-1"], delete_linked=True)
    out = _call(p, DELETE, memory_ids=["old-1", "new"], delete_linked=True, confirm_token=dry["confirm_token"])
    assert [b["id"] for b in writes(hs)] == ["old-0", "new", "old-1"]
    assert out["results"][0]["linked_to"] == dry["preview"][0]["linked_to"] == "new"


@pytest.mark.parametrize("drift", ["order", "cycle", "version"])
def test_explicit_linked_walks_must_still_agree_before_first_write(batch, drift, monkeypatch):
    p, hs, _ = batch
    args = dict(memory_ids=["new", "old-0", "old-1"], delete_linked=True)
    dry = _call(p, DELETE, **args)
    if drift == "order":
        hs.links["new"]["ids"].reverse()
    elif drift == "cycle":
        hs.links["old-0"] = {"ids": ["new"]}
    else:
        handle = hs.handle

        def inconsistent(method, path, body, params):
            code, answer = handle(method, path, body, params)
            if path == LINKED and body["id"] == "new":
                answer["about"]["old-0"]["version"] = "changed"
            return code, answer

        monkeypatch.setattr(hs, "handle", inconsistent)
    out = _call(p, DELETE, **args, confirm_token=dry["confirm_token"])
    assert "error" in out and not writes(hs) and len(hs.docs) == 3


@pytest.mark.parametrize("linked", [True, False])
def test_store_fact_aliases_are_one_target(batch, monkeypatch, linked):
    p, hs, _ = batch
    fid = next(f for f in hs.facts if hs.facts[f]["document_id"] == "old-0")
    mid, alias = "fact:" + fid, "fact:" + fid.upper()
    hs.links["new"] = {"ids": [alias, mid]}
    handle = hs.handle

    def aliases(method, path, body, params):
        if path == SELECT:
            return 200, {"ids": [alias, mid], "versions": {alias: "v", mid: "v"}, "count": 2, "total": 3}
        return handle(method, path, body, params)

    monkeypatch.setattr(hs, "handle", aliases)
    args = dict(memory_id="new", delete_linked=True) if linked else dict(filter="of old-0")
    expected = [mid, "new"] if linked else [mid]
    p._destructive_cfg["max_delete_per_hour"] = len(expected)
    dry = _call(p, DELETE, **args)
    assert [row["id"] for row in dry["preview"]] == expected
    out = _call(p, DELETE, **args, confirm_token=dry["confirm_token"])
    assert out["deleted"] == len(expected) and [b["id"] for b in writes(hs)] == expected


def test_direct_delete_review_cannot_be_forced(batch, make):
    _, hs, _ = batch
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_direct_delete_cap=True)
    backend._chain(hs, n=25)
    ids = [f"old-{i}" for i in range(25)]
    out = _call(p, DELETE, memory_id="new", memory_ids=ids, force=True)
    assert "force does not lift" in out.get("error", "") and not hs.calls and not p._ledger_path().exists()
    schema = next(s for s in p.get_tool_schemas() if s["name"] == DELETE)
    assert "not direct" in schema["parameters"]["properties"]["force"]["description"]
    assert _call(p, DELETE, memory_ids=ids + ids[:1], force=True)["deleted"] == 25
    assert len(writes(hs)) == 25 and "new" in hs.docs


def test_direct_cap_does_not_block_confirmed_linked_force(batch, make):
    _, hs, _ = batch
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_direct_delete_cap=True, max_bulk=1)
    dry, out = backend._linked(p, force=True)
    assert dry["dry_run"] and out["deleted"] == 3 and len(writes(hs)) == 3


def test_default_flags_keep_single_replies(batch):
    p, hs, _ = batch
    out = _call(p, FORGET, memory_id="old-0", force=False, restore=False)
    assert out == _call(p, FORGET, memory_id="old-0") and "no live fact" in out["error"]
    assert _call(p, FORGET, memory_id="old-0", restore=True, force=False)["result"] == "restored"
    out = _call(p, DELETE, memory_id="new", delete_linked=False, force=False)
    assert out["receipt"] == hs.receipts[writes(hs)[-1]["operation_key"]]


@pytest.mark.parametrize("tool,cap", [(FORGET, "max_bulk_forget"), (DELETE, "max_bulk")])
def test_force_on_one_id_lifts_the_review_cap(batch, tool, cap):
    p, hs, home = batch
    p._destructive_cfg[cap] = 0
    out = _call(p, tool, memory_id="new", force=True)
    assert "error" not in out and [b["id"] for b in writes(hs)] == ["new"]
    assert all(r["force"] for r in _ledger(home))
    p._destructive_cfg[cap + "_force" if tool == FORGET else "max_bulk_hard_force"] = 0
    assert "ceiling" in _call(p, tool, memory_id="new", force=True)["error"] and len(writes(hs)) == 1


@pytest.mark.parametrize("tool", [FORGET, DELETE])
def test_explicit_fact_aliases_count_once_before_caps(batch, tool):
    p, hs, _ = batch
    fid = next(f for f in hs.facts if hs.facts[f]["document_id"] == "new")
    p._destructive_cfg.update(max_bulk_hard_force=2, max_delete_per_hour=2, max_forget_per_hour=2)
    out = _call(p, tool, memory_id="fact:" + fid.upper(), memory_ids=["old-0", "fact:" + fid])
    assert [b["id"] for b in writes(hs)] == ["fact:" + fid, "old-0"]
    assert "error" not in out and len(out["results"]) == 2


def test_lost_fact_erase_reads_receipt_after_target_is_gone(batch, monkeypatch):
    p, hs, _ = batch
    handle = hs.handle
    mid = "fact:" + next(iter(hs.facts))

    def lost(method, path, body, params):
        answer = handle(method, path, body, params)
        return (504, {}) if body["action"] == "erase" else answer

    monkeypatch.setattr(hs, "handle", lost)
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: len(hs.calls) > 3)
    out = _call(p, DELETE, memory_ids=[mid])
    assert mid[5:] not in hs.facts and out["deleted"] == 1
    assert out["results"][0]["receipt"] == hs.receipts[writes(hs)[0]["operation_key"]]
    assert [b["action"] for _, _, b, *_ in hs.calls] == ["inspect", "erase", "receipt"]


def test_selection_socket_uses_lookup_deadline_not_mutation_limit(batch, monkeypatch):
    import time
    from types import SimpleNamespace
    from urllib.request import OpenerDirector

    p, hs, _ = batch
    opened, observed = OpenerDirector.open, []

    def record(self, req, *, timeout):
        observed.append((req.selector, timeout))
        return opened(self, req, timeout=timeout)

    monkeypatch.setattr(OpenerDirector, "open", record)
    assert _call(p, DELETE, filter="of old")["dry_run"]
    assert _call(p, DELETE, memory_id="new", delete_linked=True)["dry_run"]
    assert [path for path, _ in observed] == [SELECT, LINKED]
    assert all(110 < timeout <= 120 for _, timeout in observed), observed
    # Ten seconds left of the batch: neither lookup may outlive them.
    observed.clear()
    monkeypatch.setattr(atomic_batch, "time", SimpleNamespace(
        monotonic=lambda: time.monotonic() - hindsight_backend._DELETE_CALL_S + 10))
    assert _call(p, DELETE, filter="of old")["dry_run"]
    assert _call(p, DELETE, memory_id="new", delete_linked=True)["dry_run"]
    assert [path for path, _ in observed] == [SELECT, LINKED]
    assert all(timeout <= 10 for _, timeout in observed), observed


LOOKUPS = pytest.mark.parametrize("selection", [{"memory_id": "new", "delete_linked": True}, {"filter": "of old"}])


@LOOKUPS
@pytest.mark.parametrize("response,trips", [
    ((502, {}), True), ((503, {}), True), ((408, {}), True), ((None, None), True),
    ((404, {}), False), ((409, {"reason": "changed"}), False), ((422, {}), False)])
def test_lookup_outages_trip_breaker_but_refusals_do_not(batch, monkeypatch, selection, response, trips):
    p, hs, _ = batch
    monkeypatch.setattr(hs, "handle", lambda *args: response)
    for _ in range(_BREAKER_THRESHOLD + 1):
        assert "error" in _call(p, DELETE, **selection)
    assert p._is_breaker_open() is trips
    assert len(hs.calls) == _BREAKER_THRESHOLD + (not trips)


@LOOKUPS
def test_a_call_stopped_before_its_lookup_says_nothing_about_the_store(batch, monkeypatch, selection):
    p, hs, _ = batch
    guard = atomic_delete._guard

    def stopped_after(*args):
        why = guard(*args)
        monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: True)
        return why

    monkeypatch.setattr(atomic_delete, "_guard", stopped_after)
    assert "error" in _call(p, DELETE, **selection)
    assert not hs.calls and p._consecutive_failures == 0



@pytest.mark.parametrize("tool", [FORGET, DELETE])
def test_filter_is_one_search_per_step_and_binds_the_final_write(batch, tool, monkeypatch):
    p, hs, home = batch
    for fact in hs.facts.values():
        fact.update(state="valid", invalidation_reason=None)
    dry = _call(p, tool, filter="of old")
    looks = [ROUTE] * 2 if tool == FORGET else []   # a forget's preview names the documents, which the selection does not
    assert [c[1] for c in hs.calls] == [SELECT, *looks] and dry["count"] == 2 and dry["total_in_scope"] == 3
    assert "text of" not in json.dumps(dry) and not p._ledger_path().exists()
    ids = [r["id"] for r in dry["preview"]]
    handle = hs.handle

    def replace(*args):
        answer = handle(*args)
        if args[1] == SELECT:
            hs.version[ids[1]] = "changed after confirmation"
        return answer

    monkeypatch.setattr(hs, "handle", replace)
    out = _call(p, tool, filter="of old", confirm_token=dry["confirm_token"])
    assert ids[1] in out["error"] and [c[1] for c in hs.calls].count(SELECT) == 2
    assert [(b["id"], b["version"]) for b in writes(hs)] == [(i, "v") for i in ids]
    assert all(r["mode"] == "filter" for r in _ledger(home))
    hs.version.clear()
    assert "token" in _call(p, tool, filter="of old", confirm_token=dry["confirm_token"])["error"]
    assert len(writes(hs)) == 2


def test_linked_explicit_predecessor_blocks_every_successor(batch):
    p, hs, _ = batch
    hs.links["old-1"] = {"ids": ["old-0"]}
    args = dict(memory_ids=["new", "old-1", "old-0"], delete_linked=True)
    hs.refuse["old-0"] = 409, {"reason": "changed"}
    dry = _call(p, DELETE, **args)
    out = _call(p, DELETE, **args, confirm_token=dry["confirm_token"])
    assert out["deleted"] == 0 and set(hs.docs) == {"old-0", "old-1", "new"}
    assert [r["id"] for r in dry["preview"]] == ["old-0", "old-1", "new"] and dry["linked"] == 0
    assert [(r["id"], r["outcome"]) for r in out["results"]] == [
        ("old-0", "fail"), ("old-1", "skipped"), ("new", "skipped")]
    assert [(b["id"], b.get("linked")) for b in writes(hs)] == [("old-0", None)]


def test_explicit_fact_is_not_also_an_inferred_predecessor(batch):
    p, hs, _ = batch
    fact = next(f["id"] for f in hs.facts.values() if f["document_id"] == "old-0")
    hs.links["new"] = {"ids": ["fact:" + fact, "old-1"]}
    args = dict(memory_ids=["new", "fact:" + fact.upper()], delete_linked=True)
    dry = _call(p, DELETE, **args)
    assert [r["id"] for r in dry["preview"]] == ["fact:" + fact, "old-1", "new"]
    assert dry["linked"] == 1 and "linked_to" not in dry["preview"][0]
    out = _call(p, DELETE, **args, confirm_token=dry["confirm_token"])
    assert out["deleted"] == 3 and [b.get("linked", False) for b in writes(hs)] == [False, True, False]


def test_linked_rejects_too_many_roots_before_lookups(batch):
    p, hs, _ = batch
    p._destructive_cfg["max_bulk_hard_force"] = 1
    assert "ceiling" in _call(p, DELETE, memory_ids=["new", "old-0"], delete_linked=True)["error"]
    assert not hs.calls


@pytest.mark.parametrize("selection", [{"memory_id": "new", "delete_linked": True}, {"filter": "of old"}])
def test_hourly_limit_allows_preview_and_leaves_token_unspent(batch, selection):
    p, hs, _ = batch
    p._destructive_cfg["max_delete_per_hour"] = 1
    dry = _call(p, DELETE, **selection)
    assert dry["dry_run"] and not writes(hs)
    confirmed = {**selection, "confirm_token": dry["confirm_token"]}
    assert "velocity" in _call(p, DELETE, **confirmed)["error"] and not writes(hs)
    p._destructive_cfg["max_delete_per_hour"] = 3
    assert _call(p, DELETE, **confirmed)["deleted"] == dry["count"]


@pytest.mark.parametrize("selection", [{"memory_id": "new", "delete_linked": True}, {"filter": "of old"}])
@pytest.mark.parametrize("confirm", [False, True])
def test_token_lock_respects_time_spent_selecting(batch, monkeypatch, selection, confirm):
    from types import SimpleNamespace
    from plugins.memory.mem0 import confirmation

    p, hs, _ = batch
    if confirm:
        selection = {**selection, "confirm_token": _call(p, DELETE, **selection)["confirm_token"]}
    start = atomic_batch.time.monotonic()
    now = start + hindsight_backend._DELETE_CALL_S - 1
    observed = []

    def contended(lock, stop):
        nonlocal now
        observed.append(stop())
        now += 1
        observed.append(stop())
        raise TimeoutError

    monkeypatch.setattr(atomic_batch, "time", SimpleNamespace(monotonic=lambda: start))
    monkeypatch.setattr(confirmation, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(confirmation, "lock_file", contended)
    assert "error" in _call(p, DELETE, **selection) and not writes(hs)
    assert observed == [False, True]


@pytest.mark.parametrize("text", ["all", "everything", "a" * 500])
def test_keyed_filter_is_literal_and_fact_scoped(batch, text):
    p, hs, _ = batch
    hs.retain({"document_id": "new", "content": f"before{text}after\nsibling"})
    dry = _call(p, FORGET, filter=text)
    assert dry["count"] == 1 and hs.calls[0][2]["text"] == text
    inspect = {"bank_id": "ace", "action": "inspect"}
    assert [hs.handle("POST", ROUTE, {**inspect, "id": i}, {})[1]["live"] for i in (dry["preview"][0]["id"], "new")] == [1, 2]
    out = _call(p, FORGET, filter=text, confirm_token=dry["confirm_token"])
    assert out["forgotten"] == 1 and hs.live("new") == ["sibling"]
    assert writes(hs)[0]["id"] == dry["preview"][0]["id"]


@pytest.mark.parametrize("legacy", [False, True])   # True: the keyed tools are off
@pytest.mark.parametrize("tool", [FORGET, DELETE])
def test_a_padded_filter_is_its_trimmed_text(batch, make, monkeypatch, tool, legacy):
    p, hs, _ = batch
    if legacy:
        monkeypatch.setattr(hs, "handle", type(hs).handle.__get__(hs))
        p = make("hindsight", hindsight_curate=True)

    def ask(text):
        hs.calls.clear()
        out = _call(p, tool, filter=text)
        return [b for _, path, b, *_ in hs.calls if path == SELECT], out

    for plain in ("of old", "ab", "no such text"):
        sent, out = ask(plain)
        assert "filter" not in out
        for padded in (f"  {plain}", f"{plain} \n", f"\t{plain}\u00a0"):
            also_sent, also = ask(padded)
            assert also_sent == sent and sent[0]["text"] == plain
            assert also.pop("filter", None) == (None if "error" in out else plain)   # the reply names what was searched
            assert {**also, "confirm_token": 0} == {**out, "confirm_token": 0}
    # a preview of the one confirms the other
    token = ask("of old")[1]["confirm_token"]
    assert "error" not in _call(p, tool, filter=" of old ", confirm_token=token)
    hs.calls.clear()   # the fixture's look at the routes is for the keyed tools


def test_literal_still_checks_mass_and_refuses_blank_or_invalid_length(batch):
    p, hs, _ = batch
    for text in ("", "   "):
        assert "refused" in _call(p, DELETE, filter=text)["error"]
    assert not hs.calls
    for text in ("ab", " x ", "x" * 501):   # the store's own limits, and no outage
        for _ in range(_BREAKER_THRESHOLD):
            assert _call(p, DELETE, filter=text)["error"] == "refused: a filter is a text of 3 to 500 characters."
    assert not p._is_breaker_open() and not writes(hs)
    hs.calls.clear()
    for doc in list(hs.docs):
        hs.retain({"document_id": doc, "content": "everything"})
    assert "mass" in _call(p, DELETE, filter="everything")["error"]
    assert [path for _, path, *_ in hs.calls] == [SELECT]


def test_filter_forget_counts_archived_match_and_reaches_live_match(batch):
    p, hs, home = batch
    ids = sorted(i for i, f in hs.facts.items() if "of old" in f["text"])
    hs.facts[ids[1]].update(state="valid", invalidation_reason=None)
    for expected in (["not_live", "forgotten"], ["not_live"] * 2):
        dry = _call(p, FORGET, filter="of old")
        out = _call(p, FORGET, filter="of old", confirm_token=dry["confirm_token"])
        assert "error" not in out and [r["outcome"] for r in out["results"]] == expected
        assert "already_forgotten" not in out and out["not_live"] == expected.count("not_live")
        assert out["forgotten"] == expected.count("forgotten")
        assert not any(hs.live(doc) for doc in ("old-0", "old-1"))
    assert p._velocity_count("forget") == 4 and len(hs.receipts) == 1
    assert [r["outcome"] for r in _ledger(home) if r["rows"] == 0] == ["not_live", "ok"] + ["not_live"] * 2


def test_only_hide_nothing_continues_an_id_batch(batch):
    p, hs, _ = batch
    hs.refuse["old-1"] = 409, {"reason": "hard"}
    out = _call(p, FORGET, memory_ids=["old-0", "old-1", "new"])
    assert [r["outcome"] for r in out["results"]] == ["not_live", "fail", "skipped"]
    assert "scrubbed" in out["error"] and out["forgotten"] == 0
    hs.refuse["old-0"] = 409, {"reason": "nothing"}
    out = _call(p, DELETE, memory_ids=["old-0", "new"])
    assert [r["outcome"] for r in out["results"]] == ["fail", "skipped"]


@pytest.mark.parametrize("cfg", [{"max_bulk_hard_force": 1}, {"max_delete_per_hour": 1}])
def test_whole_request_caps_apply_before_any_attempt(batch, cfg):
    p, hs, _ = batch
    p._destructive_cfg.update(cfg)
    assert "error" in _call(p, DELETE, memory_ids=["old-0", "old-1"], force=True)
    if "max_bulk_hard_force" in cfg:
        assert "error" in _call(p, DELETE, memory_id="new", delete_linked=True, force=True)
    assert not writes(hs) and not p._ledger_path().exists()


def test_filter_floor_soft_cap_force_and_token(batch):
    p, hs, home = batch
    assert "mass" in _call(p, DELETE, filter="text of")["error"]
    assert "refused" in _call(p, DELETE, filter="*")["error"]
    p._destructive_cfg["max_bulk"] = 1
    dry = _call(p, DELETE, filter="of old")
    assert "soft" in dry["note"] and "soft" in _call(p, DELETE, filter="of old", confirm_token=dry["confirm_token"])["error"]
    assert not writes(hs)
    dry = _call(p, DELETE, filter="of old")
    assert _call(p, DELETE, filter="of old", confirm_token=dry["confirm_token"], force=True)["deleted"] == 2
    assert all(r["force"] for r in _ledger(home))


def test_restore_list_only_calls_typed_restore(batch):
    p, hs, _ = batch
    out = _call(p, FORGET, restore=True, memory_ids=["old-0", "old-1"])
    assert out["restored"] == 2
    assert [(path, b) for _, path, b, *_ in hs.calls] == [
        call for mid in ("old-0", "old-1") for call in (
            (ROUTE, {"bank_id": "ace", "id": mid, "action": "inspect"}),
            (RETIRE, {"bank_id": "ace", "document_id": mid, "restore": True}))]
    assert not writes(hs) and p._velocity_count("forget") == 2


def test_window_and_invalid_shapes_never_select_or_mutate(batch):
    p, hs, _ = batch
    for args in ({"memory_ids": "new"}, {"memory_ids": ["new", None]}, {"memory_id": "new", "filter": "old"},
                 {"memory_id": "new", "force": "true"}, {"filter": "old", "delete_linked": True},
                 {"memory_id": "new", "confirm_token": "stale"}, {"memory_ids": ["new"], "versions": {}}):
        assert "not applied" in _call(p, DELETE, **args)["error"]
    assert "error" in _call(p, FORGET, filter="old", restore=True)
    window.write_flag(hindsight_hold.flag_path(), minutes=1, reason="test")
    assert "maintenance" in _call(p, DELETE, memory_id="new", delete_linked=True)["error"]
    assert "maintenance" in _call(p, DELETE, filter="old")["error"] and not hs.calls

def test_failed_selector_never_falls_back_to_listing(batch, monkeypatch):
    p, hs, _ = batch
    monkeypatch.setattr(hs, "handle", lambda *args: (200, None))
    assert "error" in _call(p, DELETE, filter="of old")
    assert [c[1] for c in hs.calls] == [SELECT]


def test_mid_batch_exception_preserves_receipt_and_stops(batch, monkeypatch):
    p, hs, _ = batch
    guard = p._window_open

    def check_window():
        if hs.receipts:
            raise OSError("window unreadable")
        return guard()

    monkeypatch.setattr(p, "_window_open", check_window)
    out = _call(p, DELETE, memory_ids=["old-0", "old-1", "new"])
    assert out["deleted"] == 1 and "old-1" in out["error"] and len(writes(hs)) == 1
    assert out["results"][0]["receipt"] == next(iter(hs.receipts.values()))
    assert out["results"][2]["outcome"] == "skipped"


def test_batch_deadline_stops_a_later_inspection(batch, monkeypatch):
    from types import SimpleNamespace

    p, hs, _ = batch
    start = atomic_batch.time.monotonic()
    clock = SimpleNamespace(monotonic=lambda: start + (hindsight_backend._DELETE_CALL_S if hs.receipts else 0))
    monkeypatch.setattr(atomic_batch, "time", clock)
    monkeypatch.setattr(atomic_delete, "time", clock)
    out = _call(p, DELETE, memory_ids=["old-0", "new"])
    assert out["deleted"] == 1 and "stopped" in out["error"]
    assert [b["id"] for _, _, b, *_ in hs.calls] == ["old-0", "old-0"]


def test_confirmation_is_scoped_and_expires(batch, make):
    p, hs, _ = batch
    token = _call(p, FORGET, filter="of old")["confirm_token"]
    assert "another operation" in _call(p, DELETE, filter="of old", confirm_token=token)["error"]
    other = make("hindsight", hindsight_atomic_delete=True, agent_id="other")
    assert "another operation" in _call(other, FORGET, filter="of old", confirm_token=token)["error"]
    p._destructive_cfg["token_ttl_seconds"] = 0
    assert "expired" in _call(p, FORGET, filter="of old", confirm_token=token)["error"] and not writes(hs)


def test_confirmations_are_single_use_across_providers(batch, make, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from plugins.memory.mem0 import capture_queue, confirmation

    p, hs, _ = batch
    for fact in hs.facts.values():
        fact.update(state="valid", invalidation_reason=None)
    second = make("hindsight", hindsight_atomic_delete=True)
    token = _call(p, FORGET, filter="of old")["confirm_token"]
    saving, release, contended = Event(), Event(), Event()
    save, poll = confirmation.save, capture_queue.poll_lock

    def hold(*args):
        saving.set()
        assert release.wait(10)
        save(*args)

    def observe(attempt, stop):
        def once():
            got = attempt()
            if not got:
                contended.set()
            return got
        poll(once, stop)

    monkeypatch.setattr(confirmation, "save", hold)
    monkeypatch.setattr(capture_queue, "poll_lock", observe)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_call, p, FORGET, filter="of old", confirm_token=token)
        assert saving.wait(10)
        try:
            other = pool.submit(_call, second, FORGET, filter="of old", confirm_token=token)
            assert contended.wait(5) and not other.done()
        finally:
            release.set()
        assert first.result()["forgotten"] == 2
        assert "token" in other.result()["error"]
    assert len(writes(hs)) == 2
