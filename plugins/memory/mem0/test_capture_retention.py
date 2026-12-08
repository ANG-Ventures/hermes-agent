"""Tests for capture queue retention (t_e8a0cfb8): delete old done turn rows of this target.
Run: PYTHONPATH=plugins/memory/mem0 pytest plugins/memory/mem0/test_capture_retention.py -q
"""
import sqlite3
import time

import pytest

import capture_retention as cr
from capture_queue import CaptureQueue, KIND_CONCLUDE

DAY = 86400.0
NOW = 1_800_000_000.0
T = "mem0-a"  # the target (mem0 host) the profile under test writes to


def _seed(tmp_path):
    q = CaptureQueue(str(tmp_path / "cq.db"))
    # old done turns of this target (prunable)
    for i in range(7):
        q.enqueue(f"old{i}", {"user": f"u{i}", "assistant": "a"}, now=NOW - 40 * DAY, target=T)
        q.mark_done(f"old{i}", now=NOW - 30 * DAY)
    # recent done (kept), pending, dead, inflight (never touched)
    q.enqueue("recent", {"user": "r"}, now=NOW - 2 * DAY, target=T)
    q.mark_done("recent", now=NOW - 1 * DAY)
    q.enqueue("pend", {"user": "p"}, now=NOW - 60 * DAY, target=T)
    q.enqueue("dead", {"user": "d"}, now=NOW - 60 * DAY, target=T)
    q.mark_retry("dead", backoff_s=1, max_attempts=1, now=NOW - 50 * DAY)
    q.enqueue("infl", {"user": "i"}, now=NOW - 60 * DAY, target=T)
    assert q.lease_one(now=NOW - 59 * DAY, kinds=None)["idem_key"] in ("pend", "dead", "infl")
    # an old done conclude row of this target, old done turns of another target and of the
    # legacy empty target (all kept)
    q.enqueue("conc", {"text": "fact"}, kind=KIND_CONCLUDE, now=NOW - 40 * DAY, target=T)
    q.mark_done("conc", now=NOW - 30 * DAY)
    for tgt, k in (("mem0-b", "other"), ("", "legacy")):
        q.enqueue(k, {"user": k}, now=NOW - 40 * DAY, target=tgt)
        q.mark_done(k, now=NOW - 30 * DAY)
    return q


def _keys(q):
    c = sqlite3.connect(q.db_path)
    try:
        return {r[0]: r[1] for r in c.execute("SELECT idem_key, status FROM capture_queue")}
    finally:
        c.close()


OLD = {f"old{i}" for i in range(7)}


def test_deletes_only_old_done_turns_of_this_target(tmp_path):
    q = _seed(tmp_path)
    before = _keys(q)
    s = cr.run_retention(q.db_path, keep_days=14, target=T, now=NOW)
    assert s["selected"] == 7 and s["deleted"] == 7 and s["more"] is False
    after = _keys(q)
    assert set(before) - set(after) == OLD
    assert after["recent"] == "done"                      # recent
    assert after["conc"] == "done"                        # conclude row
    assert after["other"] == "done"                       # another target
    assert after["legacy"] == "done"                      # empty (legacy) target
    assert {after["pend"], after["dead"], after["infl"]} <= {"pending", "dead", "inflight"}
    assert s["before"]["done"] == 8 and s["after"]["done"] == 1
    # a second pass finds nothing
    assert cr.run_retention(q.db_path, keep_days=14, target=T, now=NOW)["selected"] == 0


def test_row_whose_updated_at_changed_after_selection_is_kept(tmp_path, monkeypatch):
    q = _seed(tmp_path)
    real_connect = sqlite3.connect

    class Conn:
        """Wraps the run's connection: right after the selection, touch old0's updated_at
        (another process re-finished it) as a second writer would."""

        def __init__(self, *a, **k):
            self._c = real_connect(*a, **k)

        def execute(self, sql, *args):
            cur = self._c.execute(sql, *args)
            if sql.lstrip().startswith("SELECT idem_key, updated_at"):
                rows = cur.fetchall()
                w = real_connect(q.db_path)
                w.execute("UPDATE capture_queue SET updated_at=updated_at+1 WHERE idem_key='old0'")
                w.commit()
                w.close()
                return _Rows(rows)
            return cur

        def close(self):
            self._c.close()

    monkeypatch.setattr(cr.sqlite3, "connect", Conn)
    s = cr.run_retention(q.db_path, keep_days=14, target=T, now=NOW)
    monkeypatch.undo()
    assert s["selected"] == 7 and s["deleted"] == 6
    assert _keys(q)["old0"] == "done"


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows


def test_cap_per_run_and_later_runs_continue(tmp_path):
    q = _seed(tmp_path)
    got = []
    for _ in range(3):
        s = cr.run_retention(q.db_path, keep_days=14, target=T, max_rows=3, now=NOW)
        got.append((s["selected"], s["deleted"], s["more"]))
    assert got == [(3, 3, True), (3, 3, True), (1, 1, False)]
    assert not OLD & set(_keys(q))


def test_dry_run_deletes_nothing(tmp_path):
    q = _seed(tmp_path)
    n = len(_keys(q))
    s = cr.run_retention(q.db_path, keep_days=14, target=T, now=NOW, dry_run=True)
    assert s["selected"] == 7 and s["deleted"] == 0
    assert len(_keys(q)) == n


@pytest.mark.parametrize("bad", ["", "   ", None, 0])
def test_empty_or_missing_target_refused_on_direct_call(tmp_path, bad):
    # Prism 94c27b65bb67: an empty target is the legacy marker, never a profile's own rows.
    q = _seed(tmp_path)
    n = len(_keys(q))
    before = cr.POLICY_REFUSALS
    with pytest.raises(ValueError):
        cr.run_retention(q.db_path, keep_days=14, target=bad, now=NOW)
    assert cr.POLICY_REFUSALS == before + 1
    assert len(_keys(q)) == n and _keys(q)["legacy"] == "done"
    assert cr.main(["--db", q.db_path, "--target", "", "--keep-days", "14"]) == 2
    assert len(_keys(q)) == n


BAD_DAYS = [True, False, "14", "x", None, [14], {}, 0, 0.5, -30, float("nan"), float("inf")]


@pytest.mark.parametrize("bad", BAD_DAYS)
def test_bad_keep_days_refused_on_every_entry_point(tmp_path, bad):
    # Prism 9698ca4b4973: a bool (True == 1) or any non-number keep_days must never act as days.
    q = _seed(tmp_path)
    n = len(_keys(q))
    before = cr.POLICY_REFUSALS
    assert cr.resolve_policy({"enabled": True, "keep_days": bad}) is None
    with pytest.raises(ValueError):
        cr.run_retention(q.db_path, keep_days=bad, target=T, now=NOW)
    assert cr.POLICY_REFUSALS == before + 2
    assert len(_keys(q)) == n


@pytest.mark.parametrize("bad", [True, 0, -1, 2.5, "5000", None])
def test_bad_max_rows_refused(tmp_path, bad):
    q = _seed(tmp_path)
    n = len(_keys(q))
    assert cr.resolve_policy({"enabled": True, "max_rows_per_run": bad}) is None
    with pytest.raises(ValueError):
        cr.run_retention(q.db_path, keep_days=14, target=T, max_rows=bad, now=NOW)
    assert len(_keys(q)) == n


def test_policy_default_off_and_defaults():
    assert cr.resolve_policy(None) is None
    assert cr.resolve_policy({}) is None
    assert cr.resolve_policy({"enabled": False, "keep_days": 14}) is None
    assert cr.resolve_policy({"enabled": "true"}) == {"keep_days": 14.0, "max_rows": 5000}
    assert cr.resolve_policy({"enabled": True, "max_rows_per_run": 200.0})["max_rows"] == 200


def test_config_schema_accepts_block():
    import config_schema as cs

    def mine(cfg):
        return [e for e in cs.validate(cfg) if "capture_retention" in e[1]]
    assert mine({"capture_retention": {"enabled": True, "keep_days": 14,
                                       "max_rows_per_run": 5000}}) == []
    assert mine({"capture_retention": {"keep_dayz": 14}})  # a typo'd sub-key is flagged
    assert mine({"capture_retention": {"archive_dir": "/x"}})  # archive keys are gone


# ---- pipeline wiring ---------------------------------------------------------------------------

from test_capture_pipeline import FakeStore, make_pipeline  # noqa: E402


def _old_done(q, target=T):
    # the pipeline runs retention at the real clock, so age the row relative to it
    now = time.time()
    q.enqueue("old", {"user": "u"}, now=now - 40 * DAY, target=target)
    q.mark_done("old", now=now - 30 * DAY)


def test_pipeline_retention_off_by_default_keeps_done_rows(tmp_path):
    p = make_pipeline(tmp_path, FakeStore(), target=T)
    _old_done(p._queue)
    assert p._maybe_retention() is None
    assert p._queue.counts()["done"] == 1


def test_pipeline_retention_on_runs_in_background_throttled(tmp_path):
    p = make_pipeline(tmp_path, FakeStore(), target=T,
                      retention={"enabled": True, "keep_days": 14})
    _old_done(p._queue)
    t = p._maybe_retention()
    assert t is not None and t.name == "mem0-capture-retention"
    t.join(10)
    assert p._queue.counts()["done"] == 0
    assert p._maybe_retention() is None  # throttled in memory


def test_pipeline_without_target_never_runs_retention(tmp_path):
    # Prism 94c27b65bb67: a hostless (cloud) profile has target '' and owns no rows.
    p = make_pipeline(tmp_path, FakeStore(), retention={"enabled": True, "keep_days": 14})
    _old_done(p._queue, target="")
    assert p._retention is None
    assert p._maybe_retention() is None
    assert p._queue.counts()["done"] == 1


def test_pipeline_bad_keep_days_never_starts_retention(tmp_path):
    p = make_pipeline(tmp_path, FakeStore(), target=T,
                      retention={"enabled": True, "keep_days": True})
    _old_done(p._queue)
    assert p._maybe_retention() is None
    assert p._queue.counts()["done"] == 1
