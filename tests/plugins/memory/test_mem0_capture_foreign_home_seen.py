"""foreign_home_seen detector on the capture drain (t_6f6d9fad, operator ruling 2, 2026-12-07).

Every home on a machine shares one capture queue file. A turn row stamped (PR 739) with a home other
than the draining worker's is processed exactly as any other row; the drain only counts it in
stats["foreign_home_seen"] (surfaced by capture_stats to the daily digest) and debug-logs its key.
Homes are compared by realpath, so an own row reached through a symlink is not counted, and
unstamped rows are never counted.
"""
import logging
import os

from plugins.memory.mem0.capture_drain import CaptureDrainWorker
from plugins.memory.mem0.capture_queue import CaptureQueue, idem_key
from plugins.memory.mem0.capture_scrub import filter_facts


class _Store:
    def __init__(self):
        self.rows, self.kwargs = [], []

    def add(self, messages, kwargs):
        self.kwargs.append(kwargs)
        idem = (kwargs.get("metadata") or {}).get("capture_idem", "")
        self.rows.append({"id": f"m{len(self.rows)}", "memory": messages[0]["content"],
                          "capture_idem": idem})
        return 1

    def recall_idem(self, key):
        return sum(1 for r in self.rows if r["capture_idem"] == key)

    def get_written(self, key):
        return [r for r in self.rows if r["capture_idem"] == key]

    def forget(self, mid):
        self.rows = [r for r in self.rows if r["id"] != mid]


class _SpyRouter:
    def __init__(self):
        self.calls = []

    def route_turn(self, user, assistant, *, turn_id, session, ts=None, profile=None, **kw):
        self.calls.append(turn_id)
        return {"error": None}


def _drain(tmp_path, payload, worker_home):
    tmp_path.mkdir(parents=True, exist_ok=True)
    q = CaptureQueue(str(tmp_path / "q.db"))
    key = idem_key("s", 1, payload["user"], payload["assistant"])
    q.enqueue(key, payload)
    store, router = _Store(), _SpyRouter()
    w = CaptureDrainWorker(
        q, add_fn=store.add, recall_idem_fn=store.recall_idem,
        scrub_fn=lambda facts: filter_facts(facts), forget_fn=store.forget,
        get_written_fn=store.get_written, gate="G", model="m",
        write_filters={"user_id": "ace"}, router=router, home=worker_home,
        experience_lane_fn=lambda h: (None, False))
    assert w.drain_once() is True
    conn = q._connect()
    try:
        row = dict(conn.execute("SELECT status,attempts,last_error FROM capture_queue").fetchone())
    finally:
        conn.close()
    return key, row, store, router, w


def _turn(home=None):
    p = {"user": "User runs AdGuard on 192.168.1.208.", "assistant": "noted",
         "session_id": "s", "profile": "default"}
    if home is not None:
        p["home"] = home
    return p


def _assert_same_processing(a, b):
    _, row_a, store_a, router_a, w_a = a
    _, row_b, store_b, router_b, w_b = b
    assert row_a == row_b == {"status": "done", "attempts": 0, "last_error": None}
    assert store_a.rows == store_b.rows and len(store_a.rows) == 1
    assert store_a.kwargs == store_b.kwargs
    assert router_a.calls == router_b.calls and len(router_a.calls) == 1
    strip = lambda s: {k: v for k, v in s.items() if k != "foreign_home_seen"}
    assert strip(w_a.stats) == strip(w_b.stats)


def test_foreign_stamped_row_processed_as_main_and_counted(tmp_path, caplog):
    home_a, home_b = tmp_path / "homeA", tmp_path / "homeB"
    home_a.mkdir()
    home_b.mkdir()
    payload = _turn(str(home_b))
    with caplog.at_level(logging.DEBUG, logger="plugins.memory.mem0.capture_drain"):
        seen = _drain(tmp_path / "detector", payload, str(home_a))
    # "" = no own home known: detector off, i.e. main's behaviour.
    base = _drain(tmp_path / "main", payload, "")
    _assert_same_processing(seen, base)
    assert seen[4].stats["foreign_home_seen"] == 1
    assert base[4].stats["foreign_home_seen"] == 0
    lines = [r.getMessage() for r in caplog.records if "foreign_home_seen" in r.getMessage()]
    assert len(lines) == 1
    assert seen[0] in lines[0] and str(home_a) in lines[0] and str(home_b) in lines[0]
    assert "AdGuard" not in caplog.text and "noted" not in caplog.text   # never payload text
    assert all(r.levelno == logging.DEBUG for r in caplog.records
               if "foreign_home_seen" in r.getMessage())


def test_own_home_row_not_counted_including_through_a_symlink(tmp_path):
    real = tmp_path / "real-home"
    real.mkdir()
    link = tmp_path / "link-home"
    os.symlink(real, link)
    for i, (stamp, worker) in enumerate([(real, real), (link, real), (real, link),
                                         (str(real) + "/", real)]):
        r = _drain(tmp_path / f"own{i}", _turn(str(stamp)), str(worker))
        assert r[4].stats["foreign_home_seen"] == 0, (stamp, worker)
        _assert_same_processing(r, _drain(tmp_path / f"own{i}-main", _turn(str(stamp)), ""))


def test_unstamped_row_not_counted(tmp_path):
    home = tmp_path / "homeA"
    home.mkdir()
    for i, payload in enumerate([_turn(None), _turn("")]):
        r = _drain(tmp_path / f"legacy{i}", payload, str(home))
        assert r[4].stats["foreign_home_seen"] == 0
        _assert_same_processing(r, _drain(tmp_path / f"legacy{i}-main", payload, ""))


def test_worker_resolves_its_own_home_when_not_given(tmp_path, monkeypatch):
    home = tmp_path / "homeA"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    other = tmp_path / "homeB"
    other.mkdir()
    assert _drain(tmp_path / "q1", _turn(str(home)), None)[4].stats["foreign_home_seen"] == 0
    assert _drain(tmp_path / "q2", _turn(str(other)), None)[4].stats["foreign_home_seen"] == 1
