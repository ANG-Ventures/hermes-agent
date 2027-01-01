"""mem0.json ``capture_drain_workers``: several queued rows at once on ``backend: hindsight``.

The store is a fake whose add() sleeps; the queue file, the leases and the threads are real.
"""

import json
import threading
import time
from collections import Counter

import pytest

from plugins.memory.mem0 import Mem0MemoryProvider, config_schema
from plugins.memory.mem0 import capture_drain, capture_pipeline
from plugins.memory.mem0.capture_drain import CaptureDrainWorker, worker_count
from plugins.memory.mem0.capture_queue import CaptureQueue


class _SlowStore:
    def __init__(self, add_s):
        self.add_s = add_s
        self.sent, self.landed, self.spans = [], Counter(), {}
        self.busy = self.most_busy = 0
        self.lock = threading.Lock()
        self.before_add = lambda key: None

    def add(self, messages, kwargs):
        key = kwargs["metadata"]["capture_idem"]
        with self.lock:
            self.sent.append(key)
        self.before_add(key)
        with self.lock:
            self.busy += 1
            self.most_busy = max(self.most_busy, self.busy)
        start = time.monotonic()
        time.sleep(self.add_s(key) if callable(self.add_s) else self.add_s)
        with self.lock:
            self.busy -= 1
            self.landed[key] += 1
            self.spans[key] = (start, time.monotonic())
        return 1

    def written(self, key):
        return [{"id": key, "memory": "x"}] * self.landed[key]


@pytest.fixture
def rig(tmp_path):
    made = []

    def _make(add_s, **kw):
        q, store = CaptureQueue(str(tmp_path / "q.db")), _SlowStore(add_s)
        w = CaptureDrainWorker(
            q, add_fn=store.add, recall_idem_fn=lambda k: store.landed[k], scrub_fn=lambda facts: (facts, []),
            forget_fn=lambda mid: None, get_written_fn=store.written, target="hs#ace", **kw)
        made.append((w, store))
        return q, store, w

    yield _make
    for w, _ in made:
        w.stop()


def _enqueue(q, keys, session=lambda k: k):
    for n, key in enumerate(keys):
        q.enqueue(key, {"user": key, "assistant": "ok", "session_id": session(key)}, target="hs#ace",
                  now=time.time() - 100 + n)


def _wait(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not predicate():
        time.sleep(0.01)
    return predicate()


def _row(q, key):
    conn = q._connect()
    try:
        return dict(conn.execute("SELECT * FROM capture_queue WHERE idem_key=?", (key,)).fetchone())
    finally:
        conn.close()


def test_four_workers_drain_twelve_two_second_rows_in_under_eight_seconds(rig):
    q, store, w = rig(2.0, workers=4)
    keys = [f"k{i}" for i in range(12)]
    _enqueue(q, keys)
    start = time.monotonic()
    w.start()
    assert _wait(lambda: q.counts()["done"] == 12, 20)
    assert time.monotonic() - start < 8
    assert sorted(store.sent) == sorted(keys) and store.most_busy == 4
    assert all(_row(q, k)["add_committed"] == 1 and _row(q, k)["attempts"] == 0 for k in keys)
    # An empty queue ends every thread, as it ends the single one today.
    assert _wait(lambda: not any(t.is_alive() for t in [w._thread, *w._helpers]), 5)


def test_without_the_setting_one_row_at_a_time_in_queue_order(rig):
    q, store, w = rig(0.05)
    keys = [f"k{i}" for i in range(5)]
    _enqueue(q, keys)
    w.start()
    assert _wait(lambda: q.counts()["done"] == 5, 10)
    assert store.sent == keys and store.most_busy == 1 and w._helpers == []


@pytest.mark.parametrize("dies", ["mem0-capture-drain-helper", "mem0-capture-drain"])
def test_a_worker_that_dies_mid_row_leaves_it_leased_and_it_is_sent_once_more(rig, dies):
    q, store, w = rig(0.05, workers=4, lease_s=1.5, poll_interval_s=0.05)
    crashed = []

    def crash_once(key):
        with store.lock:
            if crashed or threading.current_thread().name != dies:
                return
            crashed.append(key)
        raise SystemExit  # not an Exception: the thread ends without touching the row

    store.before_add = crash_once
    keys = [f"k{i}" for i in range(8)]
    _enqueue(q, keys)
    w.start()
    assert _wait(lambda: crashed, 5)
    assert _row(q, crashed[0])["status"] == "inflight"
    if dies == "mem0-capture-drain":  # as today: the next enqueue starts it again
        assert _wait(lambda: not w._thread.is_alive(), 5)
        w.start()
    assert _wait(lambda: q.counts()["done"] == 8, 15)
    assert Counter(store.sent) == {**dict.fromkeys(keys, 1), crashed[0]: 2}
    assert store.landed == dict.fromkeys(keys, 1) and _row(q, crashed[0])["attempts"] == 0


def test_a_slow_row_past_its_lease_is_not_sent_again_by_a_sibling(rig):
    q, store, w = rig(lambda k: 1.5 if k == "slow" else 0.05, workers=3, lease_s=0.3, poll_interval_s=0.05)
    _enqueue(q, ["slow", *(f"k{i}" for i in range(20))])
    w.start()
    assert _wait(lambda: q.counts()["done"] == 21, 15)
    assert Counter(store.sent)["slow"] == 1 and capture_drain._HELD == set()


def test_a_worker_of_another_profile_neither_resends_a_held_row_nor_overtakes_its_session(rig):
    """One process, two profiles, one store: each drains one row at a time, on a thread of its own."""
    q, store, w = rig(lambda k: 1.5 if k == "a1" else 0.05, lease_s=0.3, poll_interval_s=0.05, home="/a")
    _, _, other = rig(0.05, lease_s=0.3, poll_interval_s=0.05, home="/b")
    other._add = store.add
    other._recall_idem = lambda k: store.landed[k]
    other._get_written = store.written
    _enqueue(q, ["a1", "a2", "b1"], session=lambda k: k[0])
    w.start()
    assert _wait(lambda: store.sent == ["a1"], 5)
    other.start()
    assert _wait(lambda: q.counts()["done"] == 3, 15)
    assert store.sent == ["a1", "b1", "a2"] and store.spans["a1"][1] <= store.spans["a2"][0]


def test_turns_of_one_session_never_overlap_and_keep_their_order(rig):
    q, store, w = rig(0.2, workers=4, poll_interval_s=0.02)
    _enqueue(q, ["a1", "a2", "a3", "b1", "b2", "b3"], session=lambda k: k[0])
    w.start()
    assert _wait(lambda: q.counts()["done"] == 6, 10)
    for s in "ab":
        spans = [store.spans[f"{s}{i}"] for i in (1, 2, 3)]
        assert spans[0][1] <= spans[1][0] and spans[1][1] <= spans[2][0]
    assert store.most_busy == 2  # the two sessions did run side by side


@pytest.mark.parametrize("backend, value, workers", [
    ("hindsight", 4, 4), ("hindsight", None, 1), ("mem0", 4, 1), ("hindsight", 0, 1), ("hindsight", "4", 1)])
def test_only_the_hindsight_backend_reads_the_key(monkeypatch, tmp_path, backend, value, workers):
    monkeypatch.setattr(capture_pipeline, "_DEFAULT_QUEUE_PATH", str(tmp_path / "q.db"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    for name in ("MEM0_HOST", "MEM0_API_KEY", "MEM0_ADMIN_API_KEY", "MEM0_CAPTURE", "MEM0_USER_ID"):
        monkeypatch.delenv(name, raising=False)
    cfg = {"host": "http://127.0.0.1:9", "admin_api_key": "k", "user_id": "ace", "capture": "auto",
           "backend": backend, "hindsight_host": "http://127.0.0.1:9"}
    if value is not None:
        cfg["capture_drain_workers"] = value
    (tmp_path / "mem0.json").write_text(json.dumps(cfg), encoding="utf-8")
    p = Mem0MemoryProvider()
    p.initialize("s")
    assert p._get_capture_pipeline()._worker._workers == workers
    p.shutdown()


def test_the_setting_is_a_whole_number_from_one_to_eight():
    assert [worker_count(v) for v in (None, 1, 4, 8, 9, -1, True, 2.0, "4")] == [1, 1, 4, 8, 1, 1, 1, 1, 1]
    good = {"backend": "hindsight", "hindsight_host": "http://h", "capture_drain_workers": 4}
    assert config_schema.validate(good) == []
    assert [k for _, k, _ in config_schema.validate({**good, "capture_drain_workers": "4"})] == ["capture_drain_workers"]
