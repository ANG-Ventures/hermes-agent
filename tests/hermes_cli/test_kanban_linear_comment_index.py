"""t_eb9d3edf: the compact (ci2) comment index at the Linear wire boundary. Synthetic, offline, fake provider only.

The switch is real board config: ``kanban.linear.boards.<slug>.enrollment_profile: compact`` (the large profile's
prerequisites, plus the ci2 index). The format is persisted at enrollment (``kanban_linear_out_format``) and config
drift either way refuses every bind (reads, writes, claims) before any request.
"""
from __future__ import annotations

import base64
import contextlib
import json
import random
import sys
import uuid

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_comment_index as ci, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import Clock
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
        {"1": e, "2": {**p, "a": "partial"}},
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
COMPACT = "        enrollment_profile: compact\n"


def _set_profile(value):
    """Rewrite the board's enrollment_profile line in place (config drift after enrollment)."""
    cfg = kb.kanban_home() / "config.yaml"
    lines = [ln for ln in cfg.read_text().splitlines(keepends=True) if "enrollment_profile:" not in ln]
    cfg.write_text("".join(lines) + (f"        enrollment_profile: {value}\n" if value else ""))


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


_SLOW = pytest.mark.slow_test(480, reason="busiest-card enrollment of 1,795-1,900 comments through the real CLI and "
                               "fake provider, 100 a run; the largest case ran past the 60 s default on msa2-2 (t_eb9d3edf)")


@pytest.mark.parametrize("n,attributed", [pytest.param(1795, True, marks=_SLOW), pytest.param(1795, False, marks=_SLOW),
                                          pytest.param(1900, True, marks=_SLOW)])
def test_busiest_card_enrolls_and_retry_is_read_only(tmp_path, monkeypatch, all_assignees_spawnable, n, attributed):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + (ATTR if attributed else ""))
    with contextlib.closing(conn):
        _seed(conn, [n], authors=tuple(MIXED[:7]) if attributed else ("synthetic-lane-alpha",))
    r1, runs = Clock.install(monkeypatch).sync(cli)
    assert runs == -(-n // lo.NEW_COMMENTS_PER_RUN) and fake.refused_comments == {"cap": 0, "rate": 0}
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


@pytest.mark.slow_test(180, reason="seeds and enrolls a large card; 52 s alone, past 60 s under load on ci-box")
def test_default_large_unchanged_attributed_refusal(tmp_path, monkeypatch, all_assignees_spawnable):
    """Without the compact index the large profile behaves as before: plain dict on the wire, 1,537 of 1,795."""
    monkeypatch.setattr(lo, "LARGE_MAX_CARDS", 647)
    monkeypatch.setattr(lo, "LARGE_MAX_COMMENTS", 2154)
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + PROFILE + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [1795])
    clock = Clock.install(monkeypatch)
    r1, _ = clock.sync(cli)
    clock.sleep(60)
    assert r1["exit"] == 3 and len(fake.comments) == 1537
    assert isinstance(_stored_meta(fake)["comments"], dict)
    start = len(fake.requests)
    assert cli("linear-sync")["exit"] == 3 and _ops(fake, start) == []


def test_malformed_remote_index_fails_closed(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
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


@pytest.mark.parametrize("before,after", [("compact", "large"), ("compact", None), ("large", "compact")])
def test_config_drift_refuses_before_any_request(tmp_path, monkeypatch, all_assignees_spawnable, before, after):
    """The format persisted at enrollment wins: config drift either way refuses linear-sync, the gate's bind (the
    claim and flush door) and recovery-free reads, with no request sent and the stored record untouched."""
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + f"        enrollment_profile: {before}\n")
    with contextlib.closing(conn):
        _seed(conn, [3])
    assert cli("linear-sync")["exit"] == 0
    stored = json.dumps(_stored_meta(fake), sort_keys=True)
    assert ci.is_encoded(_stored_meta(fake)["comments"]) is (before == "compact")
    with contextlib.closing(kb.connect()) as c:
        assert [tuple(r) for r in c.execute("SELECT comment_index FROM kanban_linear_out_format")] == [
            ("ci2" if before == "compact" else "plain",)]
    _set_profile(after)
    with contextlib.closing(kb.connect()) as c, kb.write_txn(c):
        c.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) "
                  "VALUES (5, 't_00000000', 'a', 'late', 1790000000)")
    start = len(fake.requests)
    r = cli("linear-sync")
    assert r["exit"] != 0 and "comment_index_format_mismatch" in r["stdout"] + r["stderr"]
    assert fake.requests[start:] == [] and json.dumps(_stored_meta(fake), sort_keys=True) == stored
    with contextlib.closing(kb.connect()) as c:
        gate = lo.linear_gate(c)
        with pytest.raises(lt.TransportRefused, match="comment_index_format_mismatch"):
            gate.transport.bind(c)
        with pytest.raises(lt.TransportRefused, match="comment_index_format_mismatch"):
            gate.transport.bind(c, dry_run=True)
        with pytest.raises(lo.LinearOutRefused):
            lo._observe_claim(c, "t_00000000", gate)
        assert [tuple(r) for r in c.execute("SELECT comment_index FROM kanban_linear_out_format")] == [
            ("ci2" if before == "compact" else "plain",)]
    assert fake.requests[start:] == []
    _set_profile(before)                                                       # drift undone: works again
    assert cli("linear-sync")["exit"] == 0


def test_legacy_enrollment_without_format_row_stays_plain(tmp_path, monkeypatch, all_assignees_spawnable):
    """A board enrolled before the format table existed has no row: it is plain, and compact is refused on it."""
    conn, fake = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        _seed(conn, [2])
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as c, kb.write_txn(c):
        c.execute("DROP TABLE kanban_linear_out_format")
    assert cli("linear-sync")["exit"] == 0                                     # legacy board, unchanged behaviour
    with contextlib.closing(kb.connect()) as c:
        assert lo.stored_index_format(c) == "plain"
    _set_profile("compact")
    start = len(fake.requests)
    r = cli("linear-sync")
    assert r["exit"] != 0 and "comment_index_format_mismatch" in r["stdout"] + r["stderr"]
    assert fake.requests[start:] == []
    with contextlib.closing(kb.connect()) as c:
        assert lo.stored_index_format(c) == "plain"
        assert c.execute("SELECT * FROM kanban_linear_out_format").fetchall() == []   # never written later


def test_compact_profile_config_parsing():
    from hermes_cli import kanban_backend_setting as kbs
    ok = {"real_text": {"approved_ref": "1" * 18}, "send": "deferred"}
    assert kbs.compact_enrollment({**ok, "enrollment_profile": "compact"}) is True
    assert kbs.large_enrollment({**ok, "enrollment_profile": "compact"}) is True    # the large prerequisites hold
    assert kbs.compact_enrollment({**ok, "enrollment_profile": "large"}) is False
    assert kbs.compact_enrollment(ok) is False and kbs.compact_enrollment(None) is False
    for bad in ({"enrollment_profile": "compact"}, {"send": "deferred", "enrollment_profile": "compact"},
                {**ok, "enrollment_profile": "Compact"}, {**ok, "enrollment_profile": "ci2"}):
        with pytest.raises(ValueError):
            kbs.compact_enrollment(bad)


def test_compact_without_prerequisites_refused(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=COMPACT)                 # no send: deferred
    with contextlib.closing(conn):
        _seed(conn, [2])
    r = cli("linear-sync")
    assert r["exit"] == 2 and "enrollment_profile" in r["stderr"]
    assert _ops(fake) == [] and not fake.issues


def test_bind_and_recovery_carry_compact_and_attribution(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [2])
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and _ops(fake) == [] and not fake.issues, dry["stderr"][-600:]
    assert cli("linear-sync")["exit"] == 0
    with contextlib.closing(kb.connect()) as c:
        unbound = lo.linear_gate(c).transport
        tr = unbound.bind(c)
        assert tr.compact_index and tr.large and tr.attribution
        dry = unbound.bind(c, dry_run=True)
        assert isinstance(dry, lt.DryRunTransport) and dry.compact_index
    rec = unbound.bind_recovery()
    assert rec.compact_index and rec.large


def test_compact_reenrollment_preserves_format_and_ids(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [3])
    assert cli("linear-sync")["exit"] == 0
    original = set(fake.issues), set(fake.comments)
    for action in ("linear-unenrol", "linear-sync", "linear-sync"):
        step = cli(action)
        assert step["exit"] == 0, step
        assert (set(fake.issues), set(fake.comments)) == original


def test_compact_growing_label_table_is_size_refusal():
    tr = object.__new__(lt.LinearTransport)
    tr.compact_index = True
    index = _index(65, labels=["a"])
    for n, entry in enumerate(index.values()):
        entry["a"] = f"lane-{n}"
    meta = {"schema": lt.SCHEMA, "comments": index}
    last = index.popitem()
    assert ci.is_encoded(tr._wire_meta(meta)["comments"])
    index[last[0]] = last[1]
    with pytest.raises(lt.TransportRefused) as err:
        tr._wire_meta(meta)
    assert tr.size_refused(str(err.value))
    assert "too_many_labels" in str(err.value)


@pytest.mark.parametrize("approved", [True, False])
def test_compact_attribution_toggle(tmp_path, monkeypatch, all_assignees_spawnable, approved):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + (ATTR if approved else ""))
    with contextlib.closing(conn):
        _seed(conn, [1])
    assert cli("linear-sync")["exit"] == 0
    old = ci.decode(_stored_meta(fake)["comments"])
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text().replace(ATTR, "") if approved else cfg.read_text() + ATTR)
    with contextlib.closing(kb.connect()) as c, kb.write_txn(c):
        c.execute("INSERT INTO task_comments (id, task_id, author, body, created_at) "
                  "VALUES (5, 't_00000000', 'a', 'late', 1790000000)")
    for _ in range(2):
        step = cli("linear-sync")
        assert step["exit"] == 0, step
        now = ci.decode(_stored_meta(fake)["comments"])
        assert ("a" in now.pop("5")) is not approved
        assert now == old and len(fake.comments) == 2


@pytest.mark.parametrize("bad", [None, "ci3:abc", [], 1])
def test_compact_refuses_unknown_index(bad):
    tr = object.__new__(lt.LinearTransport)
    tr.namespace = "ours"
    node = {"url": lt.URL_ROOT + "ours/t_12345678", "metadata": {"task_id": "t_12345678", "schema": lt.SCHEMA, "comments": bad}}
    with pytest.raises(lt.TransportRefused, match="comment_index_refused"):
        tr._decode_reply(node)


@pytest.mark.parametrize("damage", ["schema", "task_id", "missing_index", "null_meta"])
def test_compact_never_repairs_over_unreadable_owned_record(tmp_path, monkeypatch, all_assignees_spawnable, damage):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    with contextlib.closing(conn):
        _seed(conn, [1])
    assert cli("linear-sync")["exit"] == 0
    node, = next(iter(fake.issues.values()))["attachments"].values()
    assert len(ci.decode(node["metadata"]["comments"])) == 1
    if damage == "null_meta":
        node["metadata"] = None
    elif damage == "missing_index":
        del node["metadata"]["comments"]
    else:
        node["metadata"][damage] = "hermes-kanban-linear/2" if damage == "schema" else "t_ffffffff"
    before = json.dumps(node, sort_keys=True)
    with contextlib.closing(kb.connect()) as c, kb.write_txn(c):
        c.execute("UPDATE tasks SET assignee='lane-a' WHERE id='t_00000000'")
    start = len(fake.requests)
    step = cli("linear-sync")
    assert not _ops(fake, start) and step["exit"] != 0
    assert json.dumps(next(iter(next(iter(fake.issues.values()))["attachments"].values())), sort_keys=True) == before


def test_compact_ignores_other_namespace_metadata():
    tr = object.__new__(lt.LinearTransport)
    tr.namespace = "ours"
    foreign = {"url": lt.URL_ROOT + "other/t_12345678", "metadata": {"schema": lt.SCHEMA, "comments": {}}}
    tr._decode_reply({"nodes": [foreign]})
    assert foreign["metadata"]["comments"] == {}


def test_compact_transport_refuses_plain_index_on_the_wire():
    tr = object.__new__(lt.LinearTransport)                                  # no viewer query: the decoder only
    tr.namespace = "ours"
    plain = {"url": lt.URL_ROOT + "ours/t_12345678", "metadata": {"task_id": "t_12345678", "schema": lt.SCHEMA, "comments": {}}}
    with pytest.raises(lt.TransportRefused, match="comment_index_refused"):
        tr._decode_reply({"data": [plain]})
    other = {"metadata": {"schema": "other", "comments": {}}}
    tr._decode_reply(other)                                                    # not our record: left alone


def test_over_cap_labels_refused_before_enrollment(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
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


def test_label_cap_counts_included_cohort_and_retained(tmp_path, monkeypatch, all_assignees_spawnable):
    """The 64-label cap reads the included cohort only (an excluded done card with 65 labels does not refuse) and
    counts retained comments (they stay in the index)."""
    conn, _ = _configured(tmp_path, monkeypatch)
    with contextlib.closing(conn):
        _seed(conn, [1, ci.MAX_LABELS + 1], authors=tuple(f"lane{i}" for i in range(ci.MAX_LABELS + 2)))
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status = 'done' WHERE id = 't_00000001'")
        assert lo._size_refusal(conn, large=True, compact=True, attribution=True) is None
        with kb.write_txn(conn):
            conn.execute("CREATE TABLE kanban_capture_retained (comment_id INTEGER PRIMARY KEY, task_id TEXT NOT "
                         "NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL)")
            conn.executemany("INSERT INTO kanban_capture_retained VALUES (?, 't_00000000', ?, 'gone', 1700000000)",
                             ((i, f"ret{i}") for i in range(1, ci.MAX_LABELS + 1)))
        got = lo._size_refusal(conn, large=True, compact=True, attribution=True)
        assert got and "author label" in got
        assert lo._size_refusal(conn, large=True, compact=True, attribution=False) is None
