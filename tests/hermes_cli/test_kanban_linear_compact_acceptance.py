"""t_eb9d3edf acceptance: ``enrollment_profile: compact`` as a real board-config setting (independent tests).

Written against the unwired base e33b2c2028, before the implementation: NO seam on ``Unbound.bind`` and no
monkeypatch of ``_size_refusal`` or of the compact switch. The only way these tests turn the compact index on is
the board config the operator writes. Synthetic, offline, existing fake provider only; small fixtures.

Planned contract exercised here:
- ``enrollment_profile: compact`` needs the same prerequisites as ``large`` (approved real_text + send: deferred);
  without them it refuses (exit 2, ``enrollment_profile``) before any transport request or enrollment.
- ``linear-sync --dry-run`` on a compact board writes nothing remote and enrols nothing locally.
- Enrollment with comment attribution on stores the comment index as the exact ``ci2`` bytes of the local rows.
- A lost write reply followed by a process restart retries with zero duplicate creations.
- A blank-home ``linear-sync --rebuild`` plus CLI ``show`` and the registered worker ``kanban_show`` recover the
  exact comment ids, bodies, authors and times, with no execution database created.
- 65 distinct author labels on an INCLUDED card refuse before any remote write; 65 on EXCLUDED (closed) history
  do not block enrollment.
"""
from __future__ import annotations

import contextlib
import json
import sys

import pytest

from tools import kanban_tools as kt
from hermes_cli import kanban_db as kb, kanban_linear_comment_index as ci, kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt
from tests.hermes_cli.test_kanban_linear_comment_attribution import ATTR
from tests.hermes_cli.test_kanban_linear_large_enrollment import APPROVAL, DEFERRED, _configured
from tests.hermes_cli.test_kanban_linear_real_board import MUTATING
from tests.hermes_cli.test_kanban_linear_w5 import _CHILD, _child, _store, cli

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fcntl board sync lock")

COMPACT = "        enrollment_profile: compact\n"
AUTHORS = ("synthetic-lane-alpha", "ops.lane:7", "Agent_B", "w/a-b")
CARD = "t_00000000"


def _seed(conn, *, comments=6, authors=AUTHORS, done=0, done_authors=()):
    """One active card with ``comments`` attributed comments; ``done`` closed cards whose history carries
    ``done_authors`` distinct labels. Distinct, non-monotonic created_at values."""
    with kb.write_txn(conn):
        conn.execute("INSERT INTO tasks (id, title, body, status, created_at) "
                     "VALUES (?, 'alpha card', 'alpha body', 'ready', 0)", (CARD,))
        rows = [(10**18 + n, CARD, authors[n % len(authors)], f"alpha comment {n}", 1_790_000_000 - (n * 37) % 997)
                for n in range(comments)]
        for d in range(done):
            tid = f"t_d{d:07x}"
            conn.execute("INSERT INTO tasks (id, title, body, status, created_at) "
                         "VALUES (?, 'closed card', '', 'done', 0)", (tid,))
            rows += [(2 * 10**18 + d * 1000 + j, tid, a, "closed comment", 1_700_000_000 + j)
                     for j, a in enumerate(done_authors)]
        conn.executemany("INSERT INTO task_comments (id, task_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)",
                         rows)


def _writes(fake, start=0):
    return [op for op, _ in fake.requests[start:] if op in MUTATING]


def _local(conn, card=CARD):
    return {str(r[0]): r for r in conn.execute(
        "SELECT id, author, body, created_at FROM task_comments WHERE task_id = ? ORDER BY id", (card,))}


def _meta(issue):
    (record,) = issue["attachments"].values()
    return record["metadata"]


def _issue_for(issues, title="alpha card"):
    (issue,) = [i for i in issues.values() if i["title"] == title]
    return issue


# --- the setting and its prerequisites ---------------------------------------------------------------------------
@pytest.mark.parametrize("extra,approval", [
    (COMPACT + ATTR, APPROVAL),                       # no send: deferred
    (DEFERRED + COMPACT + ATTR, None),                # no approved real_text
    (DEFERRED + COMPACT + ATTR, "{}"),
])
def test_compact_requires_large_prerequisites(tmp_path, monkeypatch, extra, approval):
    conn, fake = _configured(tmp_path, monkeypatch, extra=extra, approval=approval)
    with contextlib.closing(conn):
        _seed(conn)
    db = kb.kanban_db_path()
    before = db.read_bytes()
    result = cli("linear-sync")
    assert result["exit"] == 2 and "enrollment_profile" in result["stderr"], result
    assert not fake.wire and db.read_bytes() == before
    with contextlib.closing(kb.connect()) as original:
        assert lo.cap.enrollment(original) is None


# --- dry run, enrollment, exact stored bytes ---------------------------------------------------------------------
def test_dry_run_then_attributed_enrollment_stores_exact_compact_bytes(tmp_path, monkeypatch,
                                                                       all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    with contextlib.closing(conn):
        _seed(conn)
    dry = cli("linear-sync", "--dry-run")
    assert dry["exit"] == 0 and "would send cards=1 comments=6" in dry["stdout"], dry
    assert _writes(fake) == [] and not fake.issues and not fake.comments
    with contextlib.closing(kb.connect()) as original:
        assert lo.cap.enrollment(original) is None

    result = cli("linear-sync")
    assert result["exit"] == 0, result
    creates = [v["input"]["id"] for op, v in fake.requests if op == "CommentCreate"]
    assert len(creates) == len(set(creates)) == 6 == len(fake.comments)
    stored = _meta(_issue_for(fake.issues))["comments"]
    assert ci.is_encoded(stored), stored
    with contextlib.closing(kb.connect()) as c:
        local = _local(c)
        sent = dict(c.execute("SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind='comment'").fetchall())
        assert lo.card_state(c, CARD) == lo.CONFIRMED and not lo.unconfirmed(c, CARD)
    expected = {k: lt.comment_entry(lt.linear_id(sent[k]), body, (author, created))
                for k, (_, author, body, created) in local.items()}
    assert stored == ci.encode(expected)                      # the exact compact bytes, attribution included
    start = len(fake.requests)
    again = cli("linear-sync")
    assert again["exit"] == 0 and _writes(fake, start) == []


# --- lost reply, restart, retry ----------------------------------------------------------------------------------
def test_lost_reply_and_restart_retry_creates_no_duplicates(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, _ = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    with contextlib.closing(conn):
        _seed(conn)
    script = tmp_path / "w5_child.py"
    script.write_text(_CHILD)
    store = tmp_path / "linear.json"
    # The first process's write lands remotely and the process dies before it reads any reply.
    store.write_text(json.dumps({"die_after": ["WriteBatch"]}))
    first = _child(tmp_path, store, "verb", "linear-sync")
    assert first.returncode != 0, first.stdout + first.stderr
    state = _store(store)
    assert state["issues"] or state["comments"]               # something really was applied before the loss
    state["die_after"] = []
    store.write_text(json.dumps(state))
    second = _child(tmp_path, store, "verb", "linear-sync")   # a fresh interpreter, connection and transport
    assert second.returncode == 0, second.stdout + second.stderr
    state = _store(store)
    for op, key in (("IssueCreate", "id"), ("CommentCreate", "id")):
        ids = [v["input"][key] for o, v in state["requests"] if o == op]
        assert len(ids) == len(set(ids)), (op, ids)          # never the same create twice
    assert len(state["issues"]) == 1 and len(state["comments"]) == 6
    stored = _meta(_issue_for(state["issues"]))["comments"]
    assert ci.is_encoded(stored)
    with contextlib.closing(kb.connect()) as c:
        assert set(ci.decode(stored)) == set(_local(c))
        assert lo.card_state(c, CARD) == lo.CONFIRMED


# --- blank-home recovery -----------------------------------------------------------------------------------------
def test_blank_home_rebuild_cli_and_worker_show_recover_exact_comments(tmp_path, monkeypatch,
                                                                       all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    with contextlib.closing(conn):
        _seed(conn)
        local = _local(conn)
    assert cli("linear-sync")["exit"] == 0
    assert ci.is_encoded(_meta(_issue_for(fake.issues))["comments"])
    config = (kb.kanban_home() / "config.yaml").read_bytes()
    fresh = tmp_path / "blank-home"
    fresh.mkdir()
    (fresh / "config.yaml").write_bytes(config)
    monkeypatch.setenv("HERMES_HOME", str(fresh))
    rebuilt = cli("linear-sync", "--rebuild")
    assert rebuilt["exit"] == 0, rebuilt
    want = [(int(k), body, author, created) for k, (_, author, body, created) in local.items()]
    shown = cli("show", CARD, "--json")
    assert shown["exit"] == 0, shown
    show = json.loads(shown["stdout"])
    assert show["task"]["body"] == "alpha body"
    assert [(c["id"], c["body"], c["author"], c["created_at"]) for c in show["comments"]] == want
    worker = json.loads(kt._handle_show({"task_id": CARD}))
    assert [(c["id"], c["body"], c["author"], c["created_at"]) for c in worker["comments"]] == want
    assert not kb.kanban_db_path().exists()                   # recovered without an execution database


# --- the 64-label cap: included versus excluded history ----------------------------------------------------------
def test_65_labels_on_included_card_refuse_before_remote_writes(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    labels = tuple(f"lane{i}" for i in range(ci.MAX_LABELS + 1))
    with contextlib.closing(conn):
        _seed(conn, comments=len(labels), authors=labels)
    for flags in [("--dry-run",), ()]:
        result = cli("linear-sync", *flags)
        assert result["exit"] == 2 and "linear_enrol_too_large" in result["stderr"], result
    assert _writes(fake) == [] and not fake.issues and not fake.comments
    with contextlib.closing(kb.connect()) as original:
        assert lo.cap.enrollment(original) is None


def test_65_labels_on_excluded_history_do_not_block(tmp_path, monkeypatch, all_assignees_spawnable):
    conn, fake = _configured(tmp_path, monkeypatch, extra=DEFERRED + COMPACT + ATTR)
    labels = tuple(f"lane{i}" for i in range(ci.MAX_LABELS + 1))
    with contextlib.closing(conn):
        _seed(conn, done=1, done_authors=labels)
    result = cli("linear-sync")
    assert result["exit"] == 0, result
    assert len(fake.issues) == 1 and len(fake.comments) == 6  # only the active card and its comments
    stored = _meta(_issue_for(fake.issues))["comments"]
    assert ci.is_encoded(stored) and len(ci.labels(ci.decode(stored))) == len(AUTHORS)
    with contextlib.closing(kb.connect()) as c:
        assert lo.card_state(c, CARD) == lo.CONFIRMED
