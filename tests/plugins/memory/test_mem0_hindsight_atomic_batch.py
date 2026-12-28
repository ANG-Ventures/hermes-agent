"""Wider agent calls use only the single-target protocol, including on partial failure."""
import json
import uuid

import pytest

from plugins.memory.mem0 import capture_pipeline, hindsight_backend, hindsight_hold, window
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
        doc = hs.facts[mid[5:]]["document_id"] if mid.startswith("fact:") else mid
        generation = "present:" + mid
        if action == "inspect":
            return 200, dict(document_id=doc, generation=generation, stored=doc in hs.docs,
                             queued=0, hard=False, live=len(hs.live(doc)), facts=1)
        if not key:
            return 400, {}
        if action == "receipt":
            return 200, hs.receipts.get(key, {"pending": True})
        if mid in hs.refuse:
            return hs.refuse[mid]
        if body.get("generation") != generation or body.get("version", "v") != hs.version.get(mid, "v"):
            return 409, {"reason": "changed"}
        if action == "erase":
            code, result = hs.memory_delete(mid, body.get("version"), body.get("linked"))
            if code != 200:
                return code, result
        elif action == "hide":
            backend._replace(hs, doc)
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
    assert out["linked_kept"] == 1 and out["deleted"] == 2 and set(hs.docs) == {"old-0"}
    assert out["results"][0]["outcome"] == "kept_live"


@pytest.mark.parametrize("tool", [FORGET, DELETE])
def test_filter_is_one_search_per_step_and_binds_the_final_write(batch, tool, monkeypatch):
    p, hs, home = batch
    dry = _call(p, tool, filter="of old")
    assert [c[1] for c in hs.calls] == [SELECT] and dry["count"] == 2 and dry["total_in_scope"] == 3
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


@pytest.mark.parametrize("cfg", [{"max_bulk_hard_force": 1}, {"max_delete_per_hour": 1}])
def test_whole_request_caps_apply_before_any_attempt(batch, cfg):
    p, hs, _ = batch
    p._destructive_cfg.update(cfg)
    assert "error" in _call(p, DELETE, memory_ids=["old-0", "old-1"], force=True)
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
    assert out["restored"] == 2 and [b["document_id"] for _, path, b, *_ in hs.calls if path == RETIRE] == ["old-0", "old-1"]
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
    from plugins.memory.mem0 import atomic_batch, atomic_delete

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
