"""Helpers of the compact comment index tests, and the busiest-card enrollment each of three test files runs once.

Not a test file: it holds no tests. CI's test selection (scripts/ci/test_impact.py) follows the imports at the top of
helpers and of test files alike.
"""
from __future__ import annotations

import contextlib
import json

import pytest

from hermes_cli import kanban_db as kb, kanban_linear_comment_index as ci, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.linear_fake import Clock
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_large_enrollment import DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_w5 import cli

READS = {"Viewer", "Team", "Issues", "Issue", "Comment", "Comments", "ReadBatch", "IssueNativeObservation",
         "RecoveryIssues", "RecoveryAttachments"}


MIXED = ["a", "synthetic-lane-alpha", "u" * 64, "ops.lane:7", "x9", "Agent_B", "w/a-b", "M" * 33, "zz", "q1"]


# --- end to end through the real CLI and the recording fake ------------------------------------------------------
COMPACT = "        enrollment_profile: compact\n"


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


def _check_busiest_card(tmp_path, monkeypatch, n, attributed):
    """Each caller takes 110-145 s, so each has its own test file and CI can run them side by side."""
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
