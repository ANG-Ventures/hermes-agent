"""Tests for capture queue retention (t_e8a0cfb8): archive old done rows, read back, then delete.
Run: PYTHONPATH=plugins/memory/mem0 pytest plugins/memory/mem0/test_capture_retention.py -q
"""
import gzip
import json
import os
import stat
import threading
import time

import pytest

import capture_retention as cr
from capture_queue import CaptureQueue, KIND_CONCLUDE

DAY = 86400.0
NOW = 1_800_000_000.0
T = "mem0-a"  # the target (mem0 host) the profile under test writes to


def _seed(tmp_path):
    q = CaptureQueue(str(tmp_path / "cq.db"))
    # old done turns (prunable)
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
    return q


def _keys(q):
    import sqlite3
    c = sqlite3.connect(q.db_path)
    try:
        return {r[0]: r[1] for r in c.execute("SELECT idem_key, status FROM capture_queue")}
    finally:
        c.close()


def test_archives_reads_back_then_deletes_only_old_done(tmp_path):
    q = _seed(tmp_path)
    before = _keys(q)
    arch = tmp_path / "arch"
    s = cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW)
    assert s["selected"] == 7 and s["archived"] == 7 and s["deleted"] == 7
    after = _keys(q)
    assert set(before) - set(after) == {f"old{i}" for i in range(7)}
    assert after["recent"] == "done"
    assert {after["pend"], after["dead"]} <= {"pending", "dead", "inflight"}
    # the archive holds exactly the deleted rows, payloads verbatim, owner-only
    recs = [json.loads(line) for line in gzip.open(s["archive"], "rt")]
    assert {r["idem_key"] for r in recs} == {f"old{i}" for i in range(7)}
    assert json.loads(recs[0]["payload"])["assistant"] == "a"
    assert stat.S_IMODE(os.stat(s["archive"]).st_mode) == 0o600
    # the run is logged with before/after counts and stamped
    log = [json.loads(line) for line in open(arch / cr.LOG_NAME, encoding="utf-8-sig")]
    assert log[-1]["before"]["done"] == 8 and log[-1]["after"]["done"] == 1
    assert not cr.is_due(str(arch), 3600, now=time.time(), target=T)
    # a second pass finds nothing
    assert cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW)["selected"] == 0


def test_readback_mismatch_deletes_nothing(tmp_path, monkeypatch):
    q = _seed(tmp_path)
    real = cr._read_back

    def tampered(path):
        got = real(path)
        got.pop(next(iter(got)))
        return got

    monkeypatch.setattr(cr, "_read_back", tampered)
    s = cr.run_retention(q.db_path, str(tmp_path / "arch"), keep_days=14, target=T, now=NOW)
    assert s["deleted"] == 0 and "mismatch" in s["error"]
    assert sum(1 for v in _keys(q).values() if v == "done") == 8


def test_row_revived_after_archive_is_kept(tmp_path, monkeypatch):
    q = CaptureQueue(str(tmp_path / "cq.db"))
    q.enqueue("c1", {"text": "fact"}, kind=KIND_CONCLUDE, now=NOW - 40 * DAY, target=T)
    q.mark_done("c1", now=NOW - 30 * DAY)
    real = cr._read_back

    def revive_then_read(path):
        # a mem0_conclude of the same fact during an outage revives the done row to pending
        assert q.enqueue("c1", {"text": "fact"}, kind=KIND_CONCLUDE, now=NOW, target=T) is True
        return real(path)

    monkeypatch.setattr(cr, "_read_back", revive_then_read)
    s = cr.run_retention(q.db_path, str(tmp_path / "arch"), keep_days=14, target=T, now=NOW)
    assert s["archived"] == 1 and s["deleted"] == 0
    assert _keys(q) == {"c1": "pending"}


def test_second_process_skips_while_locked(tmp_path):
    import fcntl
    q = _seed(tmp_path)
    arch = tmp_path / "arch"
    arch.mkdir()
    fd = os.open(str(arch / cr.LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW)["skipped"] == "locked"
    finally:
        os.close(fd)
    assert len(_keys(q)) == 11


def test_dry_run_writes_and_deletes_nothing(tmp_path):
    q = _seed(tmp_path)
    arch = tmp_path / "arch"
    s = cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW, dry_run=True)
    assert s["selected"] == 7 and s["deleted"] == 0 and s["archive"] is None
    assert len(_keys(q)) == 11
    assert not any(p.name.endswith(".gz") for p in arch.iterdir())
    assert cr.is_due(str(arch), 3600, target=T)


def test_policy_default_off_and_floor(tmp_path):
    qp = str(tmp_path / "cq.db")
    assert cr.resolve_policy(None, qp) is None
    assert cr.resolve_policy({}, qp) is None
    assert cr.resolve_policy({"enabled": False, "keep_days": 14}, qp) is None
    assert cr.resolve_policy({"enabled": True, "keep_days": 0.5}, qp) is None
    with pytest.raises(ValueError):
        cr.run_retention(qp, str(tmp_path / "a"), keep_days=0, target=T)
    pol = cr.resolve_policy({"enabled": "true"}, qp)
    assert pol["keep_days"] == cr.DEFAULT_KEEP_DAYS
    assert pol["archive_dir"] == str(tmp_path / "archive")
    assert pol["interval_s"] == cr.DEFAULT_INTERVAL_H * 3600
    assert pol["max_rows"] == 5000 and pol["archive_keep_days"] == 365


@pytest.mark.parametrize("bad", [0, 0.5, -30, "x", None, True, float("nan"), float("inf"),
                                 "nan", "-1", [365]])
def test_bad_archive_keep_days_refuses_retention_and_keeps_archives(tmp_path, bad):
    # Prism cb1bcde1ea05: a bad archive_keep_days was clamped to 1 day; it must refuse instead.
    q = CaptureQueue(str(tmp_path / "cq.db"))
    arch = tmp_path / "arch"
    arch.mkdir()
    old = arch / f"{cr.ARCHIVE_PREFIX}{cr._target_key(T)}-20260101T000000Z-x{cr.ARCHIVE_SUFFIX}"
    old.write_bytes(b"x")
    two_days_ago = time.time() - 2 * DAY
    os.utime(old, (two_days_ago, two_days_ago))
    before = cr.POLICY_REFUSALS
    pol = cr.resolve_policy({"enabled": True, "archive_dir": str(arch),
                             "archive_keep_days": bad}, q.db_path)
    assert pol is None
    assert cr.POLICY_REFUSALS == before + 1
    assert old.exists()
    for days in (float("nan"), float("inf"), 0.5):
        with pytest.raises(ValueError):
            cr.prune_archives(str(arch), days, target=T)
        with pytest.raises(ValueError):
            cr.run_retention(q.db_path, str(arch), keep_days=14, target=T,
                             archive_keep_days=days)
    assert old.exists()


def test_bad_archive_keep_days_pipeline_never_starts_retention(tmp_path):
    arch = tmp_path / "arch"
    p = make_pipeline(tmp_path, FakeStore(),
                      retention={"enabled": True, "archive_dir": str(arch),
                                 "archive_keep_days": -5})
    _old_done(p._queue)
    assert p._maybe_retention() is None
    assert p._queue.counts()["done"] == 1
    assert not arch.exists()


def test_config_schema_accepts_block():
    import config_schema as cs
    def mine(cfg):
        return [e for e in cs.validate(cfg) if "capture_retention" in e[1]]
    assert mine({"capture_retention": {"enabled": True, "keep_days": 14,
                                       "archive_dir": "/x", "interval_h": 24,
                                       "max_rows_per_run": 5000,
                                       "archive_keep_days": 365}}) == []
    assert mine({"capture_retention": {"keep_dayz": 14}})  # a typo'd sub-key is flagged


# ---- pipeline wiring ---------------------------------------------------------------------------

from test_capture_pipeline import FakeStore, make_pipeline  # noqa: E402


def _old_done(q):
    # the pipeline runs retention at the real clock, so age the row relative to it
    now = time.time()
    q.enqueue("old", {"user": "u"}, now=now - 40 * DAY)
    q.mark_done("old", now=now - 30 * DAY)


def test_pipeline_retention_off_by_default_keeps_done_rows(tmp_path):
    p = make_pipeline(tmp_path, FakeStore())
    _old_done(p._queue)
    assert p._maybe_retention() is None
    assert p._queue.counts()["done"] == 1


def test_pipeline_retention_on_runs_once_in_background(tmp_path):
    arch = tmp_path / "arch"
    p = make_pipeline(tmp_path, FakeStore(),
                      retention={"enabled": True, "keep_days": 14, "archive_dir": str(arch)})
    _old_done(p._queue)
    t = p._maybe_retention()
    assert t is not None
    t.join(10)
    assert p._queue.counts()["done"] == 0
    assert len(list(arch.glob("capture-done-*.jsonl.gz"))) == 1
    # throttled in memory; past the throttle the thread finds the stamp not due and does nothing
    assert p._maybe_retention() is None
    p._retention_checked_at = 0.0
    t2 = p._maybe_retention()
    t2.join(10)
    assert len(list(arch.glob("capture-done-*.jsonl.gz"))) == 1


# ---- operator ruling 2026-12-07 (PR 737 round 2) -----------------------------------------------

def test_cap_per_run_streams_and_later_runs_continue(tmp_path):
    q = _seed(tmp_path)
    arch = tmp_path / "arch"
    got = []
    for _ in range(3):
        s = cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, max_rows=3, now=NOW)
        got.append((s["selected"], s["deleted"], s["more"]))
        # a capped run leaves the target due so the next hourly check continues
        assert cr.is_due(str(arch), 3600, now=time.time(), target=T) is s["more"]
    assert got == [(3, 3, True), (3, 3, True), (1, 1, False)]
    assert len(list(arch.glob("capture-done-*.jsonl.gz"))) == 3
    assert _keys(q)["recent"] == "done" and len(_keys(q)) == 4


def test_turn_thread_does_no_archive_io(tmp_path, monkeypatch):
    """A hung archive mount (is_due blocks) must not hold the caller: every touch is on the
    retention thread."""
    p = make_pipeline(tmp_path, FakeStore(),
                      retention={"enabled": True, "keep_days": 14, "archive_dir": str(tmp_path / "a")})
    gate, seen = threading.Event(), []

    def hung_is_due(*a, **k):
        seen.append(threading.current_thread().name)
        gate.wait(10)
        return False

    monkeypatch.setattr(cr, "is_due", hung_is_due)
    monkeypatch.setattr(cr, "os", _NoIO(threading.current_thread()), raising=True)
    t0 = time.monotonic()
    t = p._maybe_retention()
    assert time.monotonic() - t0 < 1.0
    monkeypatch.undo()
    gate.set()
    t.join(10)
    assert seen == ["mem0-capture-retention"]


class _NoIO:
    """Stands in for capture_retention.os: any call from the caller's thread fails the test."""

    def __init__(self, caller):
        self._caller = caller

    def __getattr__(self, name):
        real = getattr(os, name)
        caller = self._caller

        def guard(*a, **k):
            assert threading.current_thread() is not caller, f"os.{name} on the turn thread"
            return real(*a, **k)
        return guard if callable(real) else real


def test_failed_archive_write_removes_tmp(tmp_path, monkeypatch):
    q = _seed(tmp_path)
    arch = tmp_path / "arch"
    real, n = cr._scrub_record, [0]

    def boom(rec):
        n[0] += 1
        if n[0] == 3:
            raise OSError("disk full")
        return real(rec)

    monkeypatch.setattr(cr, "_scrub_record", boom)
    with pytest.raises(OSError):
        cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW)
    assert [p.name for p in arch.iterdir() if p.name.startswith("capture-done-")] == []
    assert len(_keys(q)) == 11


def test_archive_dir_fsynced_after_rename(tmp_path, monkeypatch):
    q = _seed(tmp_path)
    arch = tmp_path / "arch"
    real_fsync, dir_syncs = os.fsync, []

    def spy(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            dir_syncs.append(sorted(p.name for p in arch.glob("capture-done-*")))
        return real_fsync(fd)

    monkeypatch.setattr(cr.os, "fsync", spy)
    s = cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW)
    assert dir_syncs == [[os.path.basename(s["archive"])]]  # once, with the final name present


def test_archive_is_scrubbed_and_old_archives_expire(tmp_path):
    q = CaptureQueue(str(tmp_path / "cq.db"))
    fx = "sk-ant-" + "fake1234567890fixture"  # a fake; '1234567890' is a .gitleaks.toml stopword
    q.enqueue("s1", {"user": f"use {fx} please", "assistant": "ok"}, now=NOW - 40 * DAY, target=T)
    q.mark_done("s1", now=NOW - 30 * DAY)
    q.enqueue("s2", {"user": "the sudo password is 'Zxcv!9876q'", "assistant": "noted"},
              now=NOW - 40 * DAY, target=T)
    q.mark_done("s2", now=NOW - 30 * DAY)
    arch = tmp_path / "arch"
    arch.mkdir()
    old = arch / f"capture-done-{cr._target_key(T)}-20250101T000000Z-h-1-ab.jsonl.gz"
    theirs = arch / f"capture-done-{cr._target_key('mem0-b')}-20250101T000000Z-h-1-ab.jsonl.gz"
    other = arch / "notes.txt"
    for f in (old, theirs, other):
        f.write_bytes(b"x")
        os.utime(f, (NOW - 400 * DAY, NOW - 400 * DAY))
    s = cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW)
    assert s["deleted"] == 2 and s["redacted_rows"] == 2 and s["archives_pruned"] == 1
    raw = gzip.open(s["archive"], "rt", encoding="utf-8").read()
    assert fx not in raw and "Zxcv!9876q" not in raw
    recs = {r["idem_key"]: r for r in map(json.loads, raw.splitlines())}
    p1 = json.loads(recs["s1"]["payload"])
    assert p1["user"] == "use [REDACTED:anthropic_key] please" or "[REDACTED:" in p1["user"]
    assert p1["assistant"] == "ok"
    assert json.loads(recs["s2"]["payload"])["user"].startswith("[REDACTED:nl_credential")
    assert recs["s2"]["scrubbed"] == ["nl_credential_quoted"]
    # only this target's expired archive goes; another target's archive and other files stay
    assert not old.exists() and theirs.exists() and other.exists() and os.path.exists(s["archive"])


def test_redact_keeps_clean_text_and_op_refs():
    import capture_scrub as scrub
    assert scrub.redact("deploy at 5pm, see op://vault/item/password") == (
        "deploy at 5pm, see op://vault/item/password", [])
    pem = "-----BEGIN RSA " + "PRIVATE KEY-----\nfake\n-----END RSA " + "PRIVATE KEY-----"
    out, hits = scrub.redact(pem + " done")
    assert out == "[REDACTED:pem_private_key] done" and hits == ["pem_private_key"]
    for label in ("ENCRYPTED PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
        block = ("-----BEGIN " + label + "-----\nVersion: x\n\nbodyline1\nbodyline2\n"
                 "-----END " + label + "-----")
        out, hits = scrub.redact("key: " + block + " end")
        assert out == "key: [REDACTED:pem_private_key] end", label
        assert "bodyline" not in out


def test_only_own_target_rows_are_pruned(tmp_path):
    q = _seed(tmp_path)
    for tgt, k in (("mem0-b", "other"), ("", "legacy")):
        q.enqueue(k, {"user": k}, now=NOW - 40 * DAY, target=tgt)
        q.mark_done(k, now=NOW - 30 * DAY)
    s = cr.run_retention(q.db_path, str(tmp_path / "arch"), keep_days=14, target=T, now=NOW)
    assert s["deleted"] == 7
    after = _keys(q)
    assert after["other"] == "done" and after["legacy"] == "done"
    with pytest.raises(SystemExit):  # the CLI refuses to run without a target
        cr.main(["--db", q.db_path, "--archive-dir", str(tmp_path / "arch")])


def test_invalid_archive_keep_days_refused_before_any_write(tmp_path):
    q = _seed(tmp_path)
    arch = tmp_path / "arch"
    with pytest.raises(ValueError):
        cr.run_retention(q.db_path, str(arch), keep_days=14, target=T, now=NOW,
                         archive_keep_days=-1)
    assert len(_keys(q)) == 11 and not arch.exists()
