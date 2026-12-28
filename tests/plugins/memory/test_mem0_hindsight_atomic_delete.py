"""Single-memory tools over HTTP. Only the two store routes below can change anything."""
import contextlib
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from plugins.memory.mem0 import atomic_delete, capture_pipeline, config_schema, hindsight_backend, hindsight_hold, window
from plugins.memory.mem0.capture_queue import CaptureQueue
from tests.plugins.memory import test_mem0_hindsight_backend as backend
from tests.plugins.memory.test_mem0_hindsight_backend import _call, _ledger

stores, make = backend.stores, backend.make
ROUTE = "/ext/fleet/memory-delete"
RETIRE = "/ext/fleet/retire"
BUSY = 409, {"detail": "not applied: this memory is still being written; ask again when the write has ended"}
FORGET, DELETE = "memory_forget", "memory_delete"


class Store:
    def __init__(self):
        self.snapshot = dict(document_id="turn", generation="present:v1", hard=False, queued=0, stored=True, live=1, facts=2)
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
    return server


@pytest.fixture
def agent(store, make):
    return make("hindsight", hindsight_atomic_delete=True, hindsight_curate=True)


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
    assert fields(p)[FORGET] == {"memory_id", "reason", "restore"} and fields(p)[DELETE] == {"memory_id"}
    for extra in ({"memory_ids": ["two"]}, {"filter": "one"}, {"delete_linked": True}, {"force": True}):
        assert "not applied" in _call(p, DELETE, memory_id="turn", **extra)["error"]
    assert "error" in _call(p, FORGET, memory_id="turn", restore="false")
    assert "error" in _call(p, FORGET, memory_id="fact:x", restore=True)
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
    def denied(row):
        raise OSError("no space")
    monkeypatch.setattr(agent, "_ledger_append", denied)
    result = _call(agent, tool, memory_id="turn", **options)
    assert "not applied" in result["error"] and "ledger" in result["error"]
    assert store.verbs() == ["inspect"]


def test_outcome_failure_does_not_hide_commit_or_reset_cap(make, store, monkeypatch):
    p = make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1)
    append = p._ledger_append

    def only_sent(row):
        if row["outcome"] != "sent":
            raise OSError("no space")
        append(row)
    monkeypatch.setattr(p, "_ledger_append", only_sent)
    result = _call(p, DELETE, memory_id="turn")
    assert result["deleted"] == 1 and "warning" in result
    assert "hour" in _call(p, DELETE, memory_id="turn")["error"]
    assert store.verbs().count("erase") == 1


def test_two_providers_share_one_available_attempt(make, store, stores):
    agents = [make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1) for _ in range(2)]
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda p: _call(p, DELETE, memory_id="turn"), agents))
    assert sum("error" in r for r in answers) == len(store.receipts) == 1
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
        result = _call(agent, DELETE if verb == "erase" else FORGET, memory_id=mid,
                       **({"restore": True} if verb == "restore" else {}))
        assert "queued on this machine" in result["error"]
        assert conn.execute("SELECT * FROM capture_queue ORDER BY idem_key").fetchall() == before
    assert set(store.verbs()) <= {"inspect"} and not agent._ledger_path().exists()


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
def test_no_mutation_on_bad_inspection(agent, store, snapshot, reason):
    store.snapshot.update(snapshot)
    out = _call(agent, FORGET, memory_id="turn")
    assert reason in out["error"] and store.verbs() == ["inspect"]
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


@pytest.mark.parametrize("busy", [BUSY, (409, {"reason": "queue", "detail": "not applied: the save queue is busy, run it again"})])
def test_busy_stops_within_one_wait(agent, store, clock, busy):
    store.replies["hide"] = busy
    result = _call(agent, FORGET, memory_id="turn")
    assert "not applied" in result["error"] and "busy" in result["error"]
    assert store.verbs().count("hide") == 6 and len({b.get("operation_key") for b in store.actions[1:]}) == 1
    assert agent._velocity_count("forget") == 1


@pytest.mark.parametrize("refusal", [(409, {"reason": "hard"}), (503, {"detail": "not applied: rollback"}),
                                     (403, {}), (400, {}), (404, {})])
def test_refusal_never_escalates_or_falls_back(agent, store, refusal):
    store.replies["hide"] = refusal
    assert "not applied" in _call(agent, FORGET, memory_id="turn")["error"]
    assert store.verbs() == ["inspect", "hide"]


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
        assert out["error"] == "unconfirmed, nothing more will be sent" and out["operation_key"] == key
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

@pytest.mark.parametrize("action", ["receipt", "hide", "erase"])
def test_store_requires_key(store, action):
    assert store.handle("POST", ROUTE, {"action": action, "generation": "present:v1"}, {})[0] == 400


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
            assert all(f.name in (window.LOCK_NAME, p._ledger_path().name) for f in
                       set(stores[2].rglob("*")) - before if f.is_file())
            raise SystemExit
        return answer
    monkeypatch.setattr(client, "_request", die)
    with pytest.raises(SystemExit):
        _call(p, DELETE, memory_id="turn")
    again = make("hindsight", hindsight_atomic_delete=True, max_delete_per_hour=1)
    assert "hour" in _call(again, DELETE, memory_id="turn")["error"]
    assert store.verbs().count("erase") == 1 and len(store.receipts) == 1


def test_partial_ledger_write_stops_the_send(agent, store, monkeypatch):
    from plugins.memory.mem0 import capture_queue
    write = capture_queue.os.write

    def short(fd, data):
        return write(fd, data[:10]) if b'"sent"' in data else write(fd, data)
    with monkeypatch.context() as m:
        m.setattr(capture_queue.os, "write", short)
        assert "ledger" in _call(agent, DELETE, memory_id="turn")["error"]
    assert "ledger" in _call(agent, DELETE, memory_id="turn")["error"]
    assert store.verbs() == ["inspect", "inspect"]


def test_stop_after_inspection_cannot_send_change(agent, store, monkeypatch):
    monkeypatch.setattr(hindsight_backend, "is_interrupted", lambda: bool(store.actions))
    assert "stopped" in _call(agent, DELETE, memory_id="turn")["error"]
    assert store.verbs() == ["inspect"]
