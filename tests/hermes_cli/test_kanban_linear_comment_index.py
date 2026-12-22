"""t_eb9d3edf: the compact (ci2) comment index at the Linear wire boundary. Synthetic, offline, fake provider only.

The board-config switch that turns ``compact_index`` on is NOT wired yet (see the module docstring of
kanban_linear_comment_index); the end-to-end tests here turn it on through ``_compact`` below, a test seam on
``Unbound.bind``/``bind_recovery`` and on the enrollment preflight.
"""
from __future__ import annotations

import base64
import contextlib
import functools
import json
import random
import sys
import uuid

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_comment_index as ci, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, PROFILE, _configured
from tests.hermes_cli.test_kanban_linear_w5 import cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

READS = {"Viewer", "Team", "Issues", "Issue", "Comment", "Comments", "ReadBatch", "IssueNativeObservation",
         "RecoveryIssues", "RecoveryAttachments"}


# --- the codec ---------------------------------------------------------------------------------------------------
def _index(n, *, labels=None, seed=7, sparse=True):
    rnd = random.Random(seed)
    ids = set()
    while len(ids) < n:
        ids.add(rnd.randrange(10**18, 10**19) if sparse else len(ids))
    out = {}
    for k in ids:
        attr = (labels[rnd.randrange(len(labels))], rnd.randrange(1_600_000_000, 1_790_000_000)) if labels else None
        out[str(k)] = lt.comment_entry(str(uuid.UUID(int=rnd.getrandbits(128), version=4)), f"c{k}", attr)
    return out


MIXED = ["a", "synthetic-lane-alpha", "u" * 64, "ops.lane:7", "x9", "Agent_B", "w/a-b", "M" * 33, "zz", "q1"]


@pytest.mark.parametrize("labels", [None, MIXED])
def test_roundtrip_2154_same_identities(labels):
    index = _index(2154, labels=labels)
    enc = ci.encode(index)
    back = ci.decode(enc)
    assert back == index and set(back) == set(index)
    assert all(list(back[k]) == list(index[k]) for k in index)            # same entry key order as comment_entry
    assert [e["id"] for e in back.values()].count(None) == 0 and len({e["id"] for e in back.values()}) == 2154
    assert ci.decode(ci.encode(back)) == index


def test_empty_and_dense():
    assert ci.decode(ci.encode({})) == {}
    dense = _index(50, sparse=False)
    assert ci.decode(ci.encode(dense)) == dense


def _raw(payload: bytes) -> str:
    return ci.PREFIX + base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


def test_decode_refusals():
    good = ci.encode(_index(3, labels=["a", "b"]))
    body = base64.urlsafe_b64decode(good[4:] + "=" * (-len(good[4:]) % 4))
    cases = {
        "prefix": "ci3:" + good[4:], "alphabet": good + "+", "len": good + "A",
        "version": _raw(bytes([3]) + body[1:]), "zlib_flag": _raw(bytes([2, body[1] | 2]) + body[2:]),
        "truncated": _raw(body[:-1]), "trailing": _raw(body + b"\0"),
        "oversized": ci.PREFIX + "A" * ci.MAX_ENCODED, "not_str": {"x": 1},
    }
    for name, value in cases.items():
        with pytest.raises(ci.IndexRefused):
            ci.decode(value)
    # a duplicate local id (second delta 0) is refused, never merged
    one = ci.encode({"5": lt.comment_entry(str(uuid.UUID(int=1, version=4)), "x", None)})
    b = base64.urlsafe_b64decode(one[4:] + "=" * (-len(one[4:]) % 4))
    entry = b[3:]                     # ver, flags, count(1) | id-delta(5) uuid digest
    dup = bytes([2, 0, 2]) + entry + bytes([0]) + entry[1:]
    with pytest.raises(ci.IndexRefused, match="duplicate_id"):
        ci.decode(_raw(dup))
    # a label table over the cap is refused before its entries are read
    over = bytearray([2, 1])
    ci._uv(ci.MAX_LABELS + 1, over)
    with pytest.raises(ci.IndexRefused, match="too_many_labels"):
        ci.decode(_raw(bytes(over)))


def test_encode_refusals():
    e = lt.comment_entry(str(uuid.UUID(int=1, version=4)), "x", ("a", 1_700_000_000))
    p = lt.comment_entry(str(uuid.UUID(int=2, version=4)), "y", None)
    bad = [
        {"1": e, "2": p},                                        # mixed attributed/plain: refused, never dropped
        {"01": p}, {"-1": p}, {1: p},                            # local ids
        {"1": {**p, "id": "ABCDEF00-0000-4000-8000-000000000002"}}, {"1": {**p, "1": p["1"][:-1]}},
        {"1": {**e, "a": "bad label!"}}, {"1": {**e, "t": True}}, {"1": {**e, "t": 0}},
        {"1": {"1": p["1"], "id": p["id"]}},                     # key order is part of the exact entry
        {str(i): lt.comment_entry(str(uuid.UUID(int=i + 1, version=4)), "x", (f"l{i}", 1_700_000_000))
         for i in range(ci.MAX_LABELS + 1)},
    ]
    for index in bad:
        with pytest.raises(ci.IndexRefused):
            ci.encode(index)


def test_worst_case_bytes_fit_max_body():
    """2,154 entries, MAX_LABELS distinct 64-char labels, random sparse ids and times, at the maximum body."""
    labels = [f"{chr(97 + i % 26)}{i:02d}" + "x" * 61 for i in range(ci.MAX_LABELS)]
    index = _index(2154, labels=labels, seed=11)
    assert len(ci.labels(index)) == ci.MAX_LABELS
    meta = {"schema": lt.SCHEMA, "task_id": "t_00000000", "comments": ci.encode(index), "links": {},
            "card": {lt._WIRE_BODY: "x" * lt.LARGE_BODY_CHARS}}
    assert len(json.dumps(meta).encode()) + 400 <= lt.LARGE_METADATA_BYTES


# --- transport wire boundary -------------------------------------------------------------------------------------
def test_compact_requires_large():
    with pytest.raises(lt.TransportRefused, match="compact_index_requires_large"):
        lt.LinearTransport(None, "team", "ns", lambda: "t", "org", post=lambda *a: None, compact_index=True)


# --- end to end through the real CLI and the recording fake ------------------------------------------------------
def _compact(monkeypatch, *, attribution):
    bind, recovery = lt.Unbound.bind, lt.Unbound.bind_recovery
    switch = {"on": True}

    def bind_compact(self, conn, *, dry_run=False):
        tr = bind(self, conn, dry_run=dry_run)
        tr.compact_index = switch["on"]
        return tr

    def recovery_compact(self):
        tr = recovery(self)
        tr.compact_index = switch["on"]
        return tr

    monkeypatch.setattr(lt.Unbound, "bind", bind_compact)
    monkeypatch.setattr(lt.Unbound, "bind_recovery", recovery_compact)
    monkeypatch.setattr(lo, "_size_refusal", functools.partial(lo._size_refusal, compact=True,
                                                               attribution=attribution))
    return switch


def _seed(conn, counts, *, authors=("synthetic-lane-alpha",), body_first="x" * 1000):
    with kb.write_txn(conn):
        conn.executemany("INSERT INTO tasks (id, title, body, status, created_at) VALUES (?, 'alpha card', ?, "
                         "'ready', 0)", ((f"t_{i:08x}", body_first if i == 0 else "") for i in range(len(counts))))
        rows, n = [], 0
        for i, c in enumerate(counts):
            for _ in range(c):
                rows.append((10**18 + n, f"t_{i:08x}", authors[n % len(authors)], 1_790_000_000 - (n * 37) % 9973))
                n += 1
        conn.executemany("INSERT INTO task_comments (id, task_id, author, body, created_at) "
                         "VALUES (?, ?, ?, 'alpha comment', ?)", rows)


def _ops(fake, start=0):
    subs = fake.requests[start:]
    return [(op, v) for op, v in subs if op not in READS]


def _stored_meta(fake):
    (issue,) = fake.issues.values()
    (record,) = issue["attachments"].values()
    return record["metadata"]


_SLOW = pytest.mark.slow_test(240, reason="busiest-card enrollment of 1,795-2,154 comments through the real CLI and "
                               "fake provider, two syncs; the 2,154 case ran past the 60 s default on msa2-2 (t_eb9d3edf)")


@pytest.mark.parametrize("n,attributed", [pytest.param(1795, True, marks=_SLOW), pytest.param(1795, False, marks=_SLOW),
                                          pytest.param(2154, True, marks=_SLOW)])
def test_busiest_card_enrolls_and_retry_is_read_only(tmp_path, monkeypatch, all_assignees_spawnable, n, attributed):
    _compact(monkeypatch, attribution=attributed)
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE + (ATTR if attributed else ""))
    with contextlib.closing(conn):
        _seed(conn, [n], authors=tuple(MIXED[:7]) if attributed else ("synthetic-lane-alpha",))
    r1 = cli("linear-sync")
    w1 = _ops(fake)
    cc1 = [v["input"]["id"] for op, v in w1 if op == "CommentCreate"]
    assert r1["exit"] == 0, r1["stderr"][-600:]
    assert len(cc1) == len(set(cc1)) == n == len(fake.comments)
    meta = _stored_meta(fake)
    assert ci.is_encoded(meta["comments"])                                   # compact on the wire (stored form)
    assert len(json.dumps(meta).encode()) <= lt.LARGE_METADATA_BYTES
    index = ci.decode(meta["comments"])
    with contextlib.closing(kb.connect()) as c:
        local = {str(r[0]): r for r in c.execute("SELECT id, author, created_at FROM task_comments")}
        sent = dict(c.execute("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind='comment'").fetchall())
        assert lo.card_state(c, "t_00000000") == "confirmed" and not lo.unconfirmed(c, "t_00000000")
    assert set(index) == set(local) == set(sent)                            # same identities, nothing dropped
    for k, e in index.items():
        assert lt.linear_id(sent[k]) == e["id"]
        if attributed:
            assert (e["a"], e["t"]) == (local[k][1], local[k][2])
        else:
            assert set(e) == {"id", "1"}
    stored_before, issues_before = json.dumps(fake.issues, sort_keys=True, default=str), dict(fake.comments)
    start = len(fake.requests)
    r2 = cli("linear-sync")
    assert r2["exit"] == 0 and _ops(fake, start) == []                       # retry: reads only, zero writes
    assert json.dumps(fake.issues, sort_keys=True, default=str) == stored_before and fake.comments == issues_before


def test_default_large_unchanged_attributed_refusal(tmp_path, monkeypatch, all_assignees_spawnable):
    """Without the compact index the large profile behaves as before: plain dict on the wire, 1,537 of 1,795."""
    monkeypatch.setattr(lo, "LARGE_MAX_CARDS", 647)
    monkeypatch.setattr(lo, "LARGE_MAX_COMMENTS", 2154)
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [1795])
    r1 = cli("linear-sync")
    assert r1["exit"] == 3 and len(fake.comments) == 1537
    assert isinstance(_stored_meta(fake)["comments"], dict)
    start = len(fake.requests)
    assert cli("linear-sync")["exit"] == 3 and _ops(fake, start) == []


def test_malformed_remote_index_fails_closed(tmp_path, monkeypatch, all_assignees_spawnable):
    _compact(monkeypatch, attribution=True)
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [40])
    assert cli("linear-sync")["exit"] == 0
    meta = _stored_meta(fake)
    meta["comments"] = meta["comments"][:-3]                                  # truncated on the remote
    with contextlib.closing(kb.connect()) as c, kb.write_txn(c):
        c.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) "
                  "VALUES (5, 't_00000000', 'a', 'late', 1790000000)")
    start = len(fake.requests)
    r = cli("linear-sync")
    assert r["exit"] != 0 and _ops(fake, start) == []
    assert "comment_index_refused" in r["stdout"] + r["stderr"]


def test_plain_transport_does_not_decode(tmp_path, monkeypatch, all_assignees_spawnable):
    """A transport without the switch never reads ci2: the record's index is not a dict and is refused as today,
    with nothing written over it."""
    switch = _compact(monkeypatch, attribution=False)
    conn, fake = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        _seed(conn, [3])
    assert cli("linear-sync")["exit"] == 0
    stored = json.dumps(_stored_meta(fake), sort_keys=True)
    switch["on"] = False
    with contextlib.closing(kb.connect()) as c, kb.write_txn(c):
        c.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) "
                  "VALUES (5, 't_00000000', 'a', 'late', 1790000000)")
    start = len(fake.requests)
    r = cli("linear-sync")
    assert r["exit"] != 0 and _ops(fake, start) == []
    assert json.dumps(_stored_meta(fake), sort_keys=True) == stored


def test_over_cap_labels_refused_before_enrollment(tmp_path, monkeypatch, all_assignees_spawnable):
    _compact(monkeypatch, attribution=True)
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [ci.MAX_LABELS + 1], authors=tuple(f"lane{i}" for i in range(ci.MAX_LABELS + 1)))
    r = cli("linear-sync")
    assert r["exit"] == 2 and "linear_enrol_too_large" in r["stderr"] and "author label" in r["stderr"]
    assert not fake.issues and not fake.comments and _ops(fake) == []
    with contextlib.closing(kb.connect()) as c:
        assert not c.execute("SELECT 1 FROM sqlite_master WHERE name='kanban_capture_dirty'").fetchone()


@pytest.mark.parametrize("cards,refused", [(675, False), (676, True)])
def test_card_admission_675(tmp_path, monkeypatch, all_assignees_spawnable, cards, refused):
    conn, _ = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        _seed(conn, [1] * cards)
        got = lo._size_refusal(conn, large=True, compact=True)
        assert bool(got) is refused
        assert lo._size_refusal(conn, large=True)                         # the plain large profile still refuses
