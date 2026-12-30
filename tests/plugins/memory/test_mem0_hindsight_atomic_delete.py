"""Single-memory tools over HTTP. Only the two store routes below can change anything."""
import contextlib
import json
import os
import stat
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from plugins.memory.mem0 import _BREAKER_THRESHOLD, atomic_delete, capture_pipeline, capture_queue, config_schema
from plugins.memory.mem0 import hindsight_backend, hindsight_hold, window
from plugins.memory.mem0.capture_queue import CaptureQueue
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _ledger

stores, make = backend.stores, backend.make
ROUTE = "/ext/fleet/memory-change"
RETIRE = "/ext/fleet/retire"
BUSY = 409, {"detail": "not applied: this memory is still being written; ask again when the write has ended"}
FORGET, DELETE = "memory_forget", "memory_delete"


class Store:
    def __init__(self):
        self.snapshot = dict(document_id="turn", generation="present:v1", hard=False, queued=0, stored=True, live=1, facts=2)
        self.bank, self.mid = "ace", "turn"
        self.receipts = {}
        self.archive = {"eligible": {}, "scrubbed": {"capture_scrubbed": True}}
        self.actions = []
        self.replies = {}

    def handle(self, method, path, body, params):
        self.actions.append(body)
        if method != "POST" or path not in (ROUTE, RETIRE):
            return 405, {}
        if path == RETIRE:
            if body != {"bank_id": "ace", "document_id": "turn", "restore": True}:
                return 400, {}
            if "restore" in self.replies:
                return self.replies["restore"]
            restored = [i for i, meta in self.archive.items() if not meta.get("capture_scrubbed")]
            for i in restored:
                del self.archive[i]
            return 200, {"document_id": "turn", "restored": restored}
        if (body.get("bank_id"), body.get("id")) != (self.bank, self.mid):
            return 400, {"detail": "wrong target"}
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
    yield server
    # Check in the test thread too: the client can catch a server disconnect.
    for body in server.actions:
        assert body["bank_id"] == server.bank
        assert body["id" if "action" in body else "document_id"] == server.mid


@pytest.fixture
def agent(store, make):
    return make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)


@pytest.mark.parametrize("tool,options", [(DELETE, {}), (FORGET, {}), (FORGET, {"restore": True})])
def test_legacy_store_is_never_asked_to_delete(make, stores, tool, options):
    _, legacy, _ = stores
    legacy.retain({"document_id": "turn", "content": "keep me"})
    p = make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)
    out = _call(p, tool, memory_id="turn", **options)
    assert legacy.live("turn") == ["keep me"], out
    assert [(m, path, b["action"]) for m, path, b, *_ in legacy.calls] == [("POST", ROUTE, "inspect")]
    assert out["error"] == "not applied: this store has no keyed route"
    assert not p._ledger_path().exists()


def test_invalid_hindsight_can_fall_back_for_reads_but_not_changes(make, stores):
    mem0, hs, _ = stores
    backend._import(mem0, hs, "turn", "keep me")
    cfg = dict(hindsight_atomic_delete=True, hindsight_host="hindsight.internal")
    p = make("hindsight", **cfg)
    assert _call(p, "memory_search", query="keep")["results"][0]["id"] == "turn"
    mem0.calls.clear()
    for tool, options in [(DELETE, {}), (FORGET, {}), (FORGET, {"restore": True})]:
        out = _call(p, tool, memory_id="turn", **options)
        assert "turn" in mem0.rows and hs.live("turn") == ["keep me"], out
        assert "error" in out and not mem0.calls and not hs.calls
    assert _call(make("mem0", **cfg), DELETE, memory_id="turn")["deleted"] == 1
    assert not mem0.rows and hs.live("turn") == ["keep me"]


@pytest.mark.parametrize("failure", ["unreadable", "invalid", "non_object", "NaN", "Infinity", "-Infinity"])
def test_unreadable_config_never_authorizes_changes(stores, monkeypatch, failure):
    mem0, hs, home = stores
    backend._import(mem0, hs, "turn", "keep me")
    monkeypatch.setenv("MEM0_HOST", mem0.url)
    monkeypatch.setenv("MEM0_ADMIN_API_KEY", "mem0-admin")
    monkeypatch.setenv("MEM0_DESTRUCTIVE_TOOLS", "true")
    path = home / "mem0.json"
    if failure == "unreadable":
        path.write_text('{"backend":"hindsight","hindsight_atomic_delete":true}')
        read = type(path).read_text

        def denied(self, *args, **kwargs):
            if self == path:
                raise PermissionError
            return read(self, *args, **kwargs)

        monkeypatch.setattr(type(path), "read_text", denied)
    elif failure in ("invalid", "non_object"):
        path.write_text("{" if failure == "invalid" else "[]")
    else:
        monkeypatch.delenv("MEM0_HOST")
        path.write_text(json.dumps({"host": mem0.url, "max_delete_per_hour": float(failure)}))
    p = backend.Mem0MemoryProvider()
    p.initialize("session")
    for tool, options in [(DELETE, {}), (FORGET, {}), (FORGET, {"restore": True})]:
        out = _call(p, tool, memory_id="turn", **options)
        assert out.get("error") == "not applied: the memory config cannot be read", out
        assert not mem0.calls and not hs.calls
    assert not {FORGET, DELETE} & {s["name"] for s in p.get_tool_schemas()}
    assert _call(p, "memory_search", query="keep")["results"][0]["id"] == "turn"
    assert _call(p, "memory_conclude", conclusion="the office opens at nine")["result"] == "Fact stored."
    assert len(mem0.rows) == 2 and not hs.calls


@pytest.mark.parametrize("value", [False, 0, [], {}, None, ""])
def test_explicit_invalid_backend_never_deletes_imported_copy(make, stores, value):
    mem0, hs, home = stores
    backend._import(mem0, hs, "turn", "keep me")
    p = make(hindsight_atomic_delete=True)
    path = home / "mem0.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "backend": value}))
    p.initialize("session")
    out = _call(p, DELETE, memory_id="turn")
    assert "turn" in mem0.rows and hs.live("turn") == ["keep me"], out
    assert "error" in out and not mem0.calls and not hs.calls
    assert _call(make(hindsight_atomic_delete=True), DELETE, memory_id="turn")["deleted"] == 1


@pytest.mark.parametrize("key", ["hindsight_atomic_delete", "hindsight_curate", "hindsight_direct_delete_cap"])
@pytest.mark.parametrize("value", ["treu", "true", "false", "", None, 1, 0])
def test_invalid_switch_cannot_cancel_waiting_save(make, stores, key, value):
    p = make("hindsight", **{key: value})
    q = CaptureQueue(capture_pipeline.default_queue_path())
    assert q.enqueue("turn", {"text": "keep me"}, kind="conclude", target=p._get_client()._target)
    for tool, options in [(FORGET, {}), (DELETE, {}), (FORGET, {"restore": True})]:
        out = _call(p, tool, memory_id="turn", **options)
        assert q.counts().get("pending") == 1, out
        assert out.get("error") == f"not applied: {key} is not true or false", out
        assert not stores[0].calls and not stores[1].calls
    assert not {FORGET, DELETE} & {s["name"] for s in p.get_tool_schemas()}
    assert any(level == "error" and k == key for level, k, _ in config_schema.validate({key: value}))


def test_fact_target_survives_document_resolution_and_receipt_lookup(make, store, stores, clock):
    store.bank = "other-bank"
    store.mid = "fact:" + str(uuid.uuid4())
    p = make("hindsight", pin_user_id=True, hindsight_bank=store.bank, hindsight_atomic_delete=True)

    def lose_answer(*args):
        reply = store.handle(*args)
        return (None, None) if args[2]["action"] == "hide" else reply
    stores[1].handle = lose_answer
    out = _call(p, FORGET, memory_id=store.mid)
    assert out["forgotten"] == 1 and out["results"][0]["id"] == store.mid
    assert store.verbs() == ["inspect", "hide", "receipt"]
    rows = _ledger(stores[2])
    assert [(row["outcome"], row["id"], row["document_id"]) for row in rows] == [
        ("sent", store.mid, "turn"), ("ok", store.mid, "turn")]


@pytest.mark.parametrize("response,trips", [((502, {}), True), ((503, {"detail": "not applied: rollback"}), False),
                                            ((404, {"detail": "Memory unit not found"}), False)])
def test_inspection_outages_trip_breaker_but_refusals_do_not(agent, store, response, trips):
    store.replies["inspect"] = response
    for _ in range(_BREAKER_THRESHOLD + 1):
        out = _call(agent, DELETE, memory_id="turn")
        assert "error" in out
    assert agent._is_breaker_open() is trips
    assert store.verbs() == ["inspect"] * (_BREAKER_THRESHOLD if trips else _BREAKER_THRESHOLD + 1)
    if response[0] == 404:
        assert out["error"] == "not applied: memory not found"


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
    assert fields(p) == fields(make("mem0"))
    for extra in ({"memory_ids": "two"}, {"filter": "one"}, {"delete_linked": 1}, {"force": "false"}):
        assert "not applied" in _call(p, DELETE, memory_id="turn", **extra)["error"]
    assert "error" in _call(p, FORGET, memory_id="turn", restore="false")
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


@pytest.mark.parametrize("tool,options", [(DELETE, {}), (FORGET, {}), (FORGET, {"restore": True})])
def test_write_before_act_is_mandatory(agent, store, monkeypatch, tool, options):
    def denied(row, **kw):
        raise OSError("no space")
    monkeypatch.setattr(agent, "_ledger_append", denied)
    result = _call(agent, tool, memory_id="turn", **options)
    assert "not applied" in result["error"] and "ledger" in result["error"]
    assert store.verbs() == ["inspect"]


def test_outcome_failure_does_not_hide_commit_or_reset_cap(make, store, monkeypatch):
    p = make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1)
    append = p._ledger_append

    def only_sent(row, **kw):
        if row["outcome"] != "sent":
            raise OSError("no space")
        append(row, **kw)
    monkeypatch.setattr(p, "_ledger_append", only_sent)
    result = _call(p, DELETE, memory_id="turn")
    assert result["deleted"] == 1 and "warning" in result
    assert "hour" in _call(p, DELETE, memory_id="turn")["error"]
    assert store.verbs().count("erase") == 1


def test_two_providers_share_one_available_attempt(make, store, stores, monkeypatch):
    first, second = (make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1) for _ in range(2))
    counted, waiting, release = threading.Event(), threading.Event(), threading.Event()
    count, poll = first._velocity_count, capture_queue.poll_lock

    def hold(*args, **kw):
        used = count(*args, **kw)
        counted.set()  # counted the budget, slot not written yet
        assert release.wait(20)
        return used

    def contended(attempt, stop):
        def once():
            got = attempt()
            if not got:
                waiting.set()
            return got
        poll(once, stop)

    monkeypatch.setattr(first, "_velocity_count", hold)
    monkeypatch.setattr(capture_queue, "poll_lock", contended)
    with ThreadPoolExecutor(2) as pool:
        try:
            one = pool.submit(_call, first, DELETE, memory_id="turn")
            assert counted.wait(20)
            two = pool.submit(_call, second, DELETE, memory_id="turn")
            assert waiting.wait(20), "the second call passed admission while the first held it"
            assert not two.done() and "erase" not in store.verbs()
        finally:
            release.set()
        assert one.result()["deleted"] == 1 and "hour" in two.result()["error"]
    assert len(store.receipts) == 1
    assert [r["outcome"] for r in _ledger(stores[2])] == ["sent", "ok"]


@pytest.mark.parametrize("verb", ["hide", "erase", "restore"])
@pytest.mark.parametrize("status", ["pending", "inflight"])
def test_refuse_the_document_queue_without_changing_any_row(agent, store, verb, status):
    q = CaptureQueue(capture_pipeline.default_queue_path())
    assert q.enqueue("turn", {"text": "untouched"}, kind="conclude" if status == "pending" else "turn",
                     target=agent._get_client()._target)
    if status == "inflight":
        assert q.lease_one()
    assert q.enqueue("unrelated", {"text": "also untouched"})
    with contextlib.closing(q._connect()) as conn:
        before = conn.execute("SELECT * FROM capture_queue ORDER BY idem_key").fetchall()
        mid = "turn" if verb == "restore" else "fact:" + str(uuid.uuid4())
        store.mid = mid
        result = _call(agent, DELETE if verb == "erase" else FORGET, memory_id=mid,
                       **({"restore": True} if verb == "restore" else {}))
        assert "queued on this machine" in result["error"]
        assert conn.execute("SELECT * FROM capture_queue ORDER BY idem_key").fetchall() == before
    assert set(store.verbs()) <= {"inspect"} and not agent._ledger_path().exists()


@pytest.mark.platforms("posix")
def test_inaccessible_queue_is_not_empty(agent, store):
    path = capture_pipeline.default_queue_path()
    q = CaptureQueue(path)
    assert q.enqueue("turn", {"text": "untouched"}, kind="conclude", target=agent._get_client()._target)
    directory = os.path.dirname(path)
    mode = os.stat(directory).st_mode
    try:
        os.chmod(directory, 0)
        if os.access(directory, os.X_OK):
            pytest.skip("process bypasses directory permissions")
        out = _call(agent, DELETE, memory_id="turn")
        assert not store.actions and "cannot check" in out["error"], out
    finally:
        os.chmod(directory, mode)
    assert q.counts()["pending"] == 1


@pytest.mark.parametrize("during", ["before", "inspect", "erase"])
def test_maintenance_never_holds_or_replays(agent, stores, store, during):
    def start():
        window.write_flag(hindsight_hold.flag_path(), minutes=1, reason="test")

    def handle(*args):
        answer = store.handle(*args)
        if args[2]["action"] == during:
            start()
        return answer
    if during == "before":
        start()
    stores[1].handle = handle
    store.replies["erase"] = BUSY
    result = _call(agent, DELETE, memory_id="turn")
    assert "maintenance" in result["error"] and not hindsight_hold.held()
    assert store.verbs() == {"before": [], "inspect": ["inspect"], "erase": ["inspect", "erase"]}[during]


@pytest.mark.parametrize("snapshot,reason", [({"hard": True}, "scrubbed"), ({"queued": 1}, "written"),
                                            ({"stored": False}, "not found"), ({"generation": None}, "inspection")])
def test_no_mutation_on_bad_inspection(agent, store, clock, snapshot, reason):
    store.snapshot.update(snapshot)
    out = _call(agent, FORGET, memory_id="turn")
    assert reason in out["error"] and set(store.verbs()) == {"inspect"}
    assert not agent._ledger_path().exists()


def test_busy_never_refreshes_key_or_generation(agent, store, stores):
    def handle(*args):
        answer = store.handle(*args)
        if store.verbs() == ["inspect", "erase"]:
            store.snapshot["generation"] = "present:replacement"
            del store.replies["erase"]
        return answer
    store.replies["erase"] = BUSY
    stores[1].handle = handle
    result = _call(agent, DELETE, memory_id="turn")
    assert "changed" in result["error"] and not store.receipts
    assert store.verbs() == ["inspect", "erase", "erase"] and store.actions[1] == store.actions[2]
    assert [r["outcome"] for r in _ledger(stores[2])] == ["sent", "fail"]
    assert agent._velocity_count("delete") == 1


@pytest.fixture
def clock(monkeypatch):
    # Advance the retry clock, not the socket clock: a loaded runner must not turn
    # the last definite Busy into a lost HTTP reply (a different outcome).
    now = [time.monotonic()]

    def advance(seconds):
        now[0] += seconds
    monkeypatch.setattr(atomic_delete, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=advance))
    monkeypatch.setattr(hindsight_backend, "_DELETE_POLL_S", 5)
    return advance


@pytest.mark.parametrize("busy", [BUSY, (409, {"reason": "queue", "detail": "not applied: the save queue is busy, run it again"})])
def test_busy_stops_within_one_wait(agent, store, clock, busy):
    store.replies["hide"] = busy
    result = _call(agent, FORGET, memory_id="turn")
    assert result["error"] == "not applied: " + ("the store's save queue is busy; ask again later" if "reason" in busy[1] else
                                                 "this memory is still being written; ask again when the write has ended")
    assert store.verbs().count("hide") == 4 and len({b.get("operation_key") for b in store.actions[1:]}) == 1
    assert agent._velocity_count("forget") == 1


@pytest.mark.parametrize("refusal", [(409, {"reason": "hard"}), (503, {"detail": "not applied: rollback"}),
                                     (403, {}), (400, {}), (404, {})])
def test_refusal_never_escalates_or_falls_back(agent, store, stores, refusal):
    mem0 = stores[0]
    mem0.seed("turn", "keep me")
    before = json.dumps(mem0.rows)
    store.replies["hide"] = refusal
    assert "not applied" in _call(agent, FORGET, memory_id="turn")["error"]
    assert store.verbs() == ["inspect", "hide"]
    assert not mem0.calls and json.dumps(mem0.rows) == before


@pytest.mark.parametrize("commit", [True, False])
def test_lost_answer_only_polls_matching_receipt(agent, store, stores, clock, commit):
    if not commit:
        store.replies["erase"] = (504, {})

    def handle(*args):
        status, answer = store.handle(*args)
        if args[2]["action"] == "erase":
            return None, None  # reset connection
        if args[2]["action"] == "receipt" and store.verbs().count("receipt") == 1:
            return 200, dict(answer, operation_key=str(uuid.uuid4()))
        return status, answer
    stores[1].handle = handle
    out = _call(agent, DELETE, memory_id="turn")
    key = store.actions[1]["operation_key"]
    assert len(store.verbs()) >= 4 and store.verbs()[:2] == ["inspect", "erase"]
    assert all(b == {"bank_id": agent._get_client().bank, "id": "turn", "action": "receipt", "operation_key": key}
               for b in store.actions[2:])
    assert all((m, path) == ("POST", ROUTE) for m, path, *_ in stores[1].calls)
    if commit:
        assert out["receipt"] == store.receipts[key] and out["deleted"] == 1
    else:
        assert out["error"].startswith("unconfirmed, nothing more will be sent") and out["operation_key"] == key
        assert not store.receipts
    assert [r["outcome"] for r in _ledger(stores[2])] == ["sent", "ok" if commit else "unconfirmed"]


def test_budget_covers_inspection_and_each_read(agent, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(atomic_delete, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=lambda n: now.__setitem__(0, now[0] + n)))
    monkeypatch.setattr(hindsight_backend, "_DELETE_WAIT_S", 10)
    calls = []

    def send(method, path, *, body, deadline, **kw):
        calls.append((body["action"], now[0], deadline))
        if body["action"] == "inspect":
            now[0] += 1
            return Store().snapshot
        if body["action"] == "erase":
            now[0] += 2
        else:
            now[0] = deadline
        raise TimeoutError
    monkeypatch.setattr(agent._get_client(), "_request", send)
    assert "unconfirmed" in _call(agent, DELETE, memory_id="turn")["error"]
    assert calls[0] == ("inspect", 100, 110)
    assert calls[1][2] < 110 and len(calls) > 3
    assert all(start < end <= 110 and end - start <= 2 for _, start, end in calls[2:])
    assert now[0] == 110


@pytest.mark.parametrize("status", [200, 404, 503, None])
def test_restore_uses_only_typed_route_even_when_mixed_or_reply_lost(agent, store, stores, status):
    store.snapshot["hard"] = True  # one scrubbed archive alongside an eligible fact
    if status != 200:
        store.replies["restore"] = status, {"changed": ["eligible"], "unknown": []}
    out = _call(agent, FORGET, memory_id="turn", restore=True)
    assert [(m, path) for m, path, *_ in stores[1].calls] == [("POST", ROUTE), ("POST", RETIRE)]
    assert store.actions[-1] == {"bank_id": agent._get_client().bank, "document_id": "turn", "restore": True}
    if status == 200:
        assert out["result"] == "restored" and out["facts"] == 1
        assert set(store.archive) == {"scrubbed"}
    else:
        assert ("not applied" if status == 404 else "unconfirmed") in out["error"]
    assert agent._velocity_count("forget") == 1


def test_crash_leaves_just_one_counted_attempt_and_no_replay(stores, store, make, monkeypatch):
    p = make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1)
    client = p._get_client()
    request = client._request
    before = set(stores[2].rglob("*"))

    def die(*args, **kw):
        answer = request(*args, **kw)
        if kw["body"]["action"] == "erase":
            assert [r["outcome"] for r in _ledger(stores[2])] == ["sent"]
            assert not hindsight_hold.held()
            ledger = p._ledger_path().name
            assert all(f.name in (window.LOCK_NAME, ledger, ledger + ".lock") for f in
                       set(stores[2].rglob("*")) - before if f.is_file())
            raise SystemExit
        return answer
    monkeypatch.setattr(client, "_request", die)
    with pytest.raises(SystemExit):
        _call(p, DELETE, memory_id="turn")
    again = make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1)
    assert "hour" in _call(again, DELETE, memory_id="turn")["error"]
    assert store.verbs().count("erase") == 1 and len(store.receipts) == 1


@pytest.mark.platforms("posix")
def test_writer_locks_only_the_sidecar(agent, store, monkeypatch):
    import fcntl
    ledger = agent._ledger_path()
    sync = os.fsync
    checked = []

    def check_lock(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode) and os.path.samestat(os.fstat(fd), ledger.stat()):
            with ledger.open("rb") as reader, open(str(ledger) + ".lock", "rb") as sidecar:
                fcntl.flock(reader, fcntl.LOCK_SH | fcntl.LOCK_NB)
                with pytest.raises(BlockingIOError):
                    fcntl.flock(sidecar, fcntl.LOCK_EX | fcntl.LOCK_NB)
                checked.append(reader.read())
        sync(fd)

    monkeypatch.setattr(os, "fsync", check_lock)
    assert _call(agent, DELETE, memory_id="turn")["deleted"] == 1
    assert len(checked) == 2 and checked[1].startswith(checked[0])


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("holder", ["sidecar", "thread"])
@pytest.mark.parametrize("stop", ["interrupt", "deadline"])
def test_stalled_lock_holder_cannot_outlast_the_call(agent, store, stores, monkeypatch, holder, stop):
    import fcntl
    if stop == "deadline":
        monkeypatch.setattr(hindsight_backend, "_DELETE_WAIT_S", 2)
    else:
        polled = capture_queue.poll_lock

        def interrupted(attempt, stopped):
            def once():
                got = attempt()
                if not got:  # interrupted while waiting for this holder, not before
                    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: True)
                return got
            polled(once, stopped)
        monkeypatch.setattr(capture_queue, "poll_lock", interrupted)
    with contextlib.ExitStack() as held, ThreadPoolExecutor(1) as pool:
        if holder == "thread":
            agent._ledger_lock.acquire()
            free = agent._ledger_lock.release
        else:
            path = str(agent._ledger_path()) + ".lock"
            os.makedirs(os.path.dirname(path), exist_ok=True)
            f = held.enter_context(open(path, "a+b"))
            fcntl.flock(f, fcntl.LOCK_EX)

            def free():
                fcntl.flock(f, fcntl.LOCK_UN)
        call = pool.submit(_call, agent, DELETE, memory_id="turn")
        try:
            out = call.result(20)
        finally:
            free()  # a blocking wait would never end
    assert "stopped" in out["error"] and store.verbs() == ["inspect"]
    assert not agent._ledger_path().exists()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("existing", [True, False])
def test_ledger_directory_sync_failure_stops_send(agent, store, monkeypatch, existing):
    if existing:
        agent._ledger_path().touch()  # creator died before syncing the directory
    sync = os.fsync
    parent = agent._ledger_path().parent.stat()

    def fail_directory(fd):
        if os.path.samestat(os.fstat(fd), parent):
            raise OSError("cannot persist ledger directory entry")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory)
    out = _call(agent, DELETE, memory_id="turn")
    assert "ledger" in out["error"] and store.verbs() == ["inspect"]


@pytest.mark.parametrize("stalls", [True, False])
def test_short_ledger_write_completes_or_refuses_only_this_call(make, store, stores, monkeypatch, stalls):
    p = make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1)
    write = capture_queue.os.write
    torn_fd = None

    def short(fd, data):
        nonlocal torn_fd
        if torn_fd == fd and stalls:
            return 0
        if b'"sent"' in data:
            torn_fd = fd
            return write(fd, data[:10])
        return write(fd, data)
    with monkeypatch.context() as m:
        m.setattr(capture_queue.os, "write", short)
        result = _call(p, DELETE, memory_id="turn")
    if stalls:
        assert "ledger" in result["error"] and store.verbs() == ["inspect"]
        result = _call(p, DELETE, memory_id="turn")
    else:
        assert [r["outcome"] for r in _ledger(stores[2])] == ["sent", "ok"]
    assert result["deleted"] == 1
    assert "hour" in _call(p, DELETE, memory_id="turn")["error"]
    assert store.verbs().count("erase") == 1


def test_malformed_rows_do_not_discard_valid_attempts(make, store, caplog):
    p = make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=2)
    assert _call(p, DELETE, memory_id="turn")["deleted"] == 1
    with p._ledger_path().open("ab") as f:
        f.write(b'invalid\n{"torn":"\xe2')
    assert _call(p, DELETE, memory_id="turn")["deleted"] == 1
    assert "hour" in _call(p, DELETE, memory_id="turn")["error"]
    assert store.verbs().count("erase") == 2
    assert len([m for m in caplog.messages if "2 malformed" in m]) == 1


@pytest.mark.parametrize("rows", [-1, "1", 1.0, True])
def test_malformed_counts_cannot_change_the_budget(agent, store, caplog, rows):
    agent._destructive_cfg["max_delete_per_hour"] = 1
    agent._ledger_append({"op": "delete", "outcome": "ok", "rows": rows})
    assert _call(agent, DELETE, memory_id="turn")["deleted"] == 1
    assert "hour" in _call(agent, DELETE, memory_id="turn")["error"]
    assert store.verbs().count("erase") == 1
    assert len([m for m in caplog.messages if "1 malformed" in m]) == 1


def test_deep_ledger_row_does_not_block_admission(agent, store, caplog):
    row = "[" * 500_000 + "]" * 500_000
    with pytest.raises(RecursionError):
        json.loads(row)
    agent._ledger_path().write_text(row + "\n")
    assert _call(agent, DELETE, memory_id="turn")["deleted"] == 1
    assert any("1 malformed" in m for m in caplog.messages)


@pytest.mark.parametrize("stop", ["interrupt", "deadline"])
def test_stop_during_count_does_not_spend_the_slot(agent, store, monkeypatch, clock, stop):
    count = agent._velocity_count

    def delayed(*args, **kwargs):
        n = count(*args, **kwargs)
        if stop == "interrupt":
            monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: True)
        else:
            clock(hindsight_backend._DELETE_WAIT_S)
        return n

    monkeypatch.setattr(agent, "_velocity_count", delayed)
    out = _call(agent, DELETE, memory_id="turn")
    assert "stopped" in out["error"] and store.verbs() == ["inspect"]
    assert not agent._ledger_path().exists()


def test_nothing_live_is_a_refusal(agent, store):
    store.replies["hide"] = 409, {"reason": "nothing"}
    out = _call(agent, FORGET, memory_id="turn")
    assert out["error"] == "not applied: this memory has no live fact to forget; delete removes it"
    assert store.verbs() == ["inspect", "hide"] and not store.receipts


@pytest.mark.platforms("posix")
def test_admission_does_not_need_the_host_journal(agent, store):
    with ThreadPoolExecutor(1) as pool, window._journal_lock():
        assert pool.submit(_call, agent, DELETE, memory_id="turn").result(5)["deleted"] == 1


@pytest.mark.parametrize("stop", ["interrupt", "deadline"])
def test_stop_at_sidecar_acquisition_spends_no_slot(agent, store, monkeypatch, clock, stop):
    acquire = capture_queue.lock_file

    def late(lock, stopped):
        acquire(lock, stopped)
        if str(lock.name) == str(agent._ledger_path()) + ".lock":
            if stop == "interrupt":
                monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: True)
            else:
                clock(hindsight_backend._DELETE_WAIT_S)

    monkeypatch.setattr(capture_queue, "lock_file", late)
    out = _call(agent, DELETE, memory_id="turn")
    assert "stopped" in out["error"] and store.verbs() == ["inspect"]
    assert not agent._ledger_path().exists()


def test_queue_read_uses_remaining_budget_and_stops_before_sqlite(agent, store, monkeypatch, clock):
    CaptureQueue(capture_pipeline.default_queue_path())
    connect = hindsight_backend.sqlite3.connect
    waits = []

    def timed(*args, **kwargs):
        conn = connect(*args, **kwargs)
        waits.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        clock(hindsight_backend._DELETE_WAIT_S - .25 if len(waits) == 1 else .25)
        return conn

    monkeypatch.setattr(hindsight_backend.sqlite3, "connect", timed)
    assert "stopped" in _call(agent, DELETE, memory_id="turn")["error"]
    assert store.verbs() == ["inspect"] and len(waits) == 2 and waits[1] <= 250
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: True)
    assert "stopped" in _call(agent, DELETE, memory_id="turn")["error"]
    assert len(waits) == 2


def test_open_breaker_never_enters_legacy_queue_check(agent, store, monkeypatch):
    reads = []
    monkeypatch.setattr(agent._get_client(), "save_waits", lambda mid: reads.append(mid))
    for _ in range(_BREAKER_THRESHOLD):
        agent._record_failure()
    assert "DOWN" in _call(agent, DELETE, memory_id="turn")["error"]
    assert not reads and not store.actions


def test_late_local_refusal_does_not_close_breaker(agent, store, monkeypatch):
    append = agent._ledger_append

    def trip(row, **kwargs):
        append(row, **kwargs)
        if row["outcome"] == "sent":
            for _ in range(_BREAKER_THRESHOLD):
                agent._record_failure()

    monkeypatch.setattr(agent, "_ledger_append", trip)
    assert "unavailable" in _call(agent, DELETE, memory_id="turn")["error"]
    assert store.verbs() == ["inspect"] and agent._is_breaker_open()


def test_cancel_during_poll_does_not_wait_on_outcome(agent, store, stores, monkeypatch, clock):
    store.replies["erase"] = 504, {}
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: "receipt" in store.verbs())
    monkeypatch.setattr(capture_queue, "time", SimpleNamespace(sleep=clock))
    request = agent._get_client()._request

    def hold(*args, **kwargs):
        if kwargs["body"]["action"] == "receipt":
            agent._ledger_lock.acquire()
        return request(*args, **kwargs)

    monkeypatch.setattr(agent._get_client(), "_request", hold)
    start = atomic_delete.time.monotonic()
    try:
        out = _call(agent, DELETE, memory_id="turn")
    finally:
        agent._ledger_lock.release()
    assert "unconfirmed" in out["error"] and [r["outcome"] for r in _ledger(stores[2])] == ["sent"]
    assert atomic_delete.time.monotonic() - start < hindsight_backend._DELETE_WAIT_S


def test_stop_after_inspection_cannot_send_change(agent, store, monkeypatch):
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: bool(store.actions))
    assert "stopped" in _call(agent, DELETE, memory_id="turn")["error"]
    assert store.verbs() == ["inspect"]