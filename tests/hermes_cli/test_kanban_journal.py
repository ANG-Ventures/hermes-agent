"""Tests for the append-only kanban mutation journal and its replay tool.

Card t_357330bf. The headline test is :func:`test_incident_replay_recovers_the
_comment_threads`, which reproduces the 2026-09-21 loss shape end to end:
snapshot the board, keep writing (including comments), destroy the board, then
restore snapshot + journal and assert the post-snapshot comment BODIES come
back. That is the exact thing that was unrecoverable in the real incident.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest


@pytest.fixture()
def journal_env(tmp_path, monkeypatch):
    """Isolate the journal directory; never touch the live one."""
    jdir = tmp_path / "journal"
    monkeypatch.setenv("HERMES_KANBAN_JOURNAL_DIR", str(jdir))
    monkeypatch.delenv("HERMES_KANBAN_JOURNAL", raising=False)
    from hermes_cli import kanban_journal

    return kanban_journal, jdir


def test_append_writes_one_json_line_per_mutation(journal_env):
    kanban_journal, jdir = journal_env
    assert kanban_journal.append("b1", "t_a", "created", {"title": "x"}) is True
    assert kanban_journal.append("b1", "t_a", "commented", {"author": "ace"}) is True

    path = jdir / "b1.jsonl"
    lines = path.read_text(encoding="utf-8").split("\n")
    assert lines[::2] == ["", "", ""]       # a write starts with a newline: it ends what a torn write left
    lines = lines[1::2]
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["board"] == "b1"
    assert first["task_id"] == "t_a"
    assert first["kind"] == "created"
    assert first["payload"] == {"title": "x"}
    assert isinstance(first["ts"], float)


def test_journal_lives_outside_the_kanban_home(tmp_path, monkeypatch):
    """The deleter took ~/.hermes/kanban wholesale; the journal must not be in it."""
    monkeypatch.delenv("HERMES_KANBAN_JOURNAL_DIR", raising=False)
    monkeypatch.setenv("HERMES_KANBAN_SANDBOX", "1")
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from hermes_cli import kanban_journal

    d = kanban_journal.journal_dir().resolve()
    kanban_home = (Path(tmp_path) / "kanban").resolve()
    assert kanban_home not in d.parents and d != kanban_home, (
        "journal must not live under the kanban home: " + str(d))
    assert "state" in d.parts


def test_a_journal_failure_never_raises(journal_env, monkeypatch):
    """A safety net that can break the thing it protects is a liability."""
    kanban_journal, jdir = journal_env
    monkeypatch.setenv("HERMES_KANBAN_JOURNAL_DIR", "/proc/nonexistent-cannot-write")
    assert kanban_journal.append("b1", "t_a", "created", {}) is False
    health = kanban_journal.journal_health()
    assert health["failed"] >= 1
    assert health["last_error"]


def test_text_with_half_a_surrogate_pair_never_raises(journal_env):
    kanban_journal, _ = journal_env
    assert kanban_journal.append("b1", "t_a", "comment_body", {"body": "before \ud83d after"}) is True
    assert [r["payload"]["body"] for r in kanban_journal.read_entries("b1")] == ["before ? after"]


def test_off_switch(journal_env, monkeypatch):
    kanban_journal, jdir = journal_env
    monkeypatch.setenv("HERMES_KANBAN_JOURNAL", "off")
    assert kanban_journal.append("b1", "t_a", "created", {}) is False
    assert not (jdir / "b1.jsonl").exists()


def test_reader_skips_a_torn_trailing_line(journal_env):
    """A crash mid-write leaves a partial line; that is expected, not corruption."""
    kanban_journal, jdir = journal_env
    kanban_journal.append("b1", "t_a", "created", {"n": 1})
    path = jdir / "b1.jsonl"
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"ts": 1.0, "kind": "trunc')  # torn, no newline
    kanban_journal.append("b1", "t_a", "created", {"n": 2})     # it does not run into the next line
    assert [e["payload"] for e in kanban_journal.read_entries("b1")] == [{"n": 1}, {"n": 2}]


def test_reader_gives_the_commit_order_and_leaves_older_lines_in_place(journal_env):
    kanban_journal, jdir = journal_env
    s = 10**9
    rows = [(None, "old1"), (None, "old2"), (102 * s, "c"), (101 * s, "b"), (None, "old3"), (103 * s, "d"),
            (103 * s, "e"), (500 * s, "f"), (104 * s, "too late to sort")]
    jdir.mkdir()
    (jdir / "b1.jsonl").write_text("".join(
        json.dumps({"ts": 1.0, "kind": kind, **({"seq": seq} if seq else {})}) + "\n" for seq, kind in rows))
    assert [e["kind"] for e in kanban_journal.read_entries("b1")] == [
        "old1", "old2", "b", "c", "old3", "d", "e", "too late to sort", "f"]


def test_reader_does_not_hold_the_lines_from_before_seq(journal_env):
    """The default board has 2 GB of them."""
    kanban_journal, jdir = journal_env
    jdir.mkdir()
    path = jdir / "b1.jsonl"
    path.write_text(json.dumps({"ts": 1.0, "kind": "old"}) + "\n")
    entries = kanban_journal.read_entries("b1")
    with path.open("a") as handle:      # the reader has not come this far when it gives the first line
        first = next(entries)
        handle.write(json.dumps({"ts": 1.0, "kind": "added"}) + "\n")
    assert [first["kind"], *(e["kind"] for e in entries)] == ["old", "added"]


def test_append_is_concurrency_safe(journal_env):
    """O_APPEND: separate writers interleave whole lines, never shred each other."""
    import threading

    kanban_journal, jdir = journal_env
    errors = []

    def writer(n):
        try:
            for i in range(25):
                kanban_journal.append("b1", "t_" + str(n), "tick", {"i": i})
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    lines = [line for line in (jdir / "b1.jsonl").read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 100
    for line in lines:
        json.loads(line)  # every line is whole


# ---------------------------------------------------------------- replay


def _make_board_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, status TEXT,
                            created_at INTEGER);
        CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT,
                            task_id TEXT, author TEXT, body TEXT, run_id INTEGER,
                            session_ref TEXT, created_at INTEGER);
        CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT,
                            task_id TEXT, run_id INTEGER, kind TEXT,
                            payload TEXT, created_at INTEGER);
        """
    )
    conn.commit()
    return conn


def test_incident_replay_recovers_the_comment_threads(journal_env, tmp_path):
    """The 2026-09-21 loss shape, end to end.

    Snapshot -> keep working (comments!) -> board destroyed -> restore snapshot
    + replay journal -> the post-snapshot comment BODIES are back. In the real
    incident these threads were the only unrecoverable part.
    """
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    live = tmp_path / "live.db"
    conn = _make_board_db(live)
    base = int(time.time()) - 1000
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?)",
        ("t_8388f4f6", "PR #827 review", "running", base),
    )
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) "
        "VALUES (?, ?, ?, ?)",
        ("t_8388f4f6", "apollo", "pre-snapshot note", base + 1),
    )
    conn.commit()

    # --- the snapshot the hourly backup would have taken
    snapshot = tmp_path / "snapshot.db"
    snapshot.write_bytes(live.read_bytes())
    snap_watermark = base + 1

    # --- work continues AFTER the snapshot, and is journaled
    later = snap_watermark + 10
    lost_threads = [
        ("apollo", "review round 1: the fallback is wrong", later),
        ("daedalus", "agreed, re-pinned the oracle", later + 5),
        ("ace", "ship it", later + 9),
    ]
    for author, body, when in lost_threads:
        conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) "
            "VALUES (?, ?, ?, ?)",
            ("t_8388f4f6", author, body, when),
        )
        kanban_journal.append(
            "subs-ace", "t_8388f4f6", "comment_body",
            {"author": author, "body": body, "created_at": when},
        )
    kanban_journal.append(
        "subs-ace", "t_8388f4f6", "status_changed",
        {"to": "completed"},
    )
    conn.commit()
    conn.close()

    # --- THE WIPE
    live.unlink()
    assert not live.exists()

    # --- recovery: snapshot + journal
    recovered = tmp_path / "recovered.db"
    result = kanban_journal_replay.replay_into("subs-ace", snapshot, recovered)

    assert result.comments_restored == 3, result.as_dict()
    assert result.events_restored == 1, result.as_dict()
    assert result.orphan_events == 0

    rc = sqlite3.connect(str(recovered))
    bodies = [r[0] for r in rc.execute(
        "SELECT body FROM task_comments ORDER BY created_at").fetchall()]
    rc.close()
    assert bodies == [
        "pre-snapshot note",
        "review round 1: the fallback is wrong",
        "agreed, re-pinned the oracle",
        "ship it",
    ]


def test_replay_is_idempotent(journal_env, tmp_path):
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    base = int(time.time()) - 500
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_x", "t", "running", base))
    conn.commit()
    conn.close()

    kanban_journal.append(
        "b2", "t_x", "comment_body",
        {"author": "ace", "body": "only once", "created_at": base + 50},
    )

    out = tmp_path / "out.db"
    first = kanban_journal_replay.replay_into("b2", snapshot, out)
    second = kanban_journal_replay.replay_into("b2", snapshot, out)
    assert first.comments_restored == 1
    assert second.comments_restored == 1  # fresh copy of the snapshot each time

    rc = sqlite3.connect(str(out))
    n = rc.execute("SELECT count(*) FROM task_comments").fetchone()[0]
    rc.close()
    assert n == 1, "replaying twice must not duplicate a comment"


def test_replay_reports_orphans_instead_of_inventing_tasks(journal_env, tmp_path):
    """An event does not carry a full task row; a fabricated one is worse than a gap."""
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    conn.commit()
    conn.close()

    kanban_journal.append(
        "b3", "t_never_seen", "comment_body",
        {"author": "ace", "body": "orphan", "created_at": int(time.time())},
    )
    out = tmp_path / "out.db"
    result = kanban_journal_replay.replay_into("b3", snapshot, out)
    assert result.orphan_events == 1
    assert result.orphan_task_ids == {"t_never_seen"}
    assert result.comments_restored == 0

    rc = sqlite3.connect(str(out))
    assert rc.execute("SELECT count(*) FROM tasks").fetchone()[0] == 0
    rc.close()


def test_replay_skips_entries_already_in_the_snapshot(journal_env, tmp_path):
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    base = int(time.time()) - 200
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_y", "t", "running", base))
    conn.execute(
        "INSERT INTO task_comments (task_id, author, body, created_at) "
        "VALUES (?,?,?,?)", ("t_y", "ace", "already here", base + 10))
    conn.commit()
    conn.close()

    # Journaled BEFORE the snapshot watermark -> must not be replayed again.
    kanban_journal.append(
        "b4", "t_y", "comment_body",
        {"author": "ace", "body": "already here", "created_at": base + 10},
    )
    out = tmp_path / "out.db"
    result = kanban_journal_replay.replay_into("b4", snapshot, out, since=base + 10)
    assert result.comments_restored == 0

    rc = sqlite3.connect(str(out))
    n = rc.execute("SELECT count(*) FROM task_comments").fetchone()[0]
    rc.close()
    assert n == 1


GID = "g-0123456789abcdef"


@pytest.mark.parametrize("migrated", [False, True])
def test_replay_of_a_granted_comment_matches_the_target_schema(journal_env, tmp_path, migrated):
    """A granted comment replays into a pre-grant snapshot and into a migrated one (t_19c567a8).

    Either way the comment comes back under the grant-marked author
    (``[grant:<id>] apollo (subagent)``), so no label reader takes it for a real
    operator comment past the grant's revoke/expiry (Prism 4f220d2636c1, Apollo
    r8). Pre-migration: no crash, the grant_id column loss is counted and a
    second replay inserts nothing. Migrated: grant_id is restored too.
    """
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    if migrated:
        conn.execute("ALTER TABLE task_comments ADD COLUMN grant_id TEXT")
    base = int(time.time()) - 300
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_g", "t", "running", base))
    conn.commit()
    conn.close()

    kanban_journal.append(
        "b5", "t_g", "comment_body",
        {"author": "apollo", "body": "granted APPROVE", "created_at": base + 20,
         "grant_id": GID},
    )
    out = tmp_path / "out.db"
    result = kanban_journal_replay.replay_into("b5", snapshot, out)
    assert result.comments_restored == 1, result.as_dict()
    assert result.grant_ids_dropped == (0 if migrated else 1)

    rc = sqlite3.connect(str(out))
    cols = {r[1] for r in rc.execute("PRAGMA table_info(task_comments)")}
    assert ("grant_id" in cols) == migrated, "replay must not migrate the snapshot"
    if migrated:
        row = rc.execute("SELECT body, grant_id FROM task_comments").fetchone()
        assert row == ("granted APPROVE", GID)
    row = rc.execute("SELECT author, body FROM task_comments").fetchone()
    assert row == (f"[grant:{GID}] apollo (subagent)", "granted APPROVE")
    rc.close()

    again = kanban_journal_replay.replay_into("b5", out, tmp_path / "out2.db")
    assert again.comments_restored == 0 and again.comments_already_present == 1, again.as_dict()


def test_replay_keeps_a_granted_and_an_identical_ungranted_record(journal_env, tmp_path):
    """grant_id is part of the dedupe key (Prism 3ee6a1868ab2): an operator's own
    record and a granted child's byte-identical record are two comments, and the
    ungranted (durable) one must not be lost to the granted one."""
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    conn.execute("ALTER TABLE task_comments ADD COLUMN grant_id TEXT")
    base = int(time.time()) - 300
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_d", "t", "running", base))
    conn.commit()
    conn.close()
    same = {"author": "apollo", "body": "APPROVE", "created_at": base + 20}
    kanban_journal.append("b6", "t_d", "comment_body", {**same, "grant_id": "g-0123456789abcdef"})
    kanban_journal.append("b6", "t_d", "comment_body", dict(same))

    out = tmp_path / "out.db"
    result = kanban_journal_replay.replay_into("b6", snapshot, out)
    assert result.comments_restored == 2, result.as_dict()
    rc = sqlite3.connect(str(out))
    grants = sorted(r[0] or "" for r in rc.execute("SELECT grant_id FROM task_comments"))
    rc.close()
    assert grants == ["", "g-0123456789abcdef"]
    again = kanban_journal_replay.replay_into("b6", out, tmp_path / "out2.db")
    assert again.comments_restored == 0 and again.comments_already_present == 2, again.as_dict()


def test_rereplay_after_migration_backfills_the_grant_id_instead_of_duplicating(journal_env, tmp_path):
    """Prism 39c9e9e4455a: replay into a pre-migration snapshot keeps the grant-marked author and drops
    grant_id; once the board is migrated a re-replay with since=0 must backfill that NULL-grant_id row
    (its author marker names the same grant) rather than insert a second copy."""
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    base = int(time.time()) - 300
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_m", "t", "running", base))
    conn.commit()
    conn.close()
    kanban_journal.append("b7", "t_m", "comment_body",
                          {"author": "apollo", "body": "granted APPROVE", "created_at": base + 20, "grant_id": GID})
    first = tmp_path / "first.db"
    assert kanban_journal_replay.replay_into("b7", snapshot, first).grant_ids_dropped == 1

    mc = sqlite3.connect(str(first))
    mc.execute("ALTER TABLE task_comments ADD COLUMN grant_id TEXT")
    mc.commit()
    mc.close()
    again = kanban_journal_replay.replay_into("b7", first, tmp_path / "second.db", since=0)
    assert again.comments_restored == 0 and again.comments_already_present == 1, again.as_dict()
    rc = sqlite3.connect(str(tmp_path / "second.db"))
    rows = rc.execute("SELECT author, grant_id FROM task_comments").fetchall()
    rc.close()
    assert rows == [(f"[grant:{GID}] apollo (subagent)", GID)]


def test_backfill_never_collapses_an_ordinary_comment_into_a_granted_one(journal_env, tmp_path):
    """Prism af6b6e94038c: an ordinary row whose author string carries the grant marker, with equal body and
    created_at second, but written by another session/run, is not the granted write restored pre-migration.
    Replay inserts the granted row next to it instead of stamping the grant onto the ordinary one."""
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    marked = f"[grant:{GID}] apollo (subagent)"
    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    conn.execute("ALTER TABLE task_comments ADD COLUMN grant_id TEXT")
    base = int(time.time()) - 300
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_o", "t", "running", base))
    conn.execute("INSERT INTO task_comments (task_id, author, body, run_id, session_ref, created_at) "
                 "VALUES (?,?,?,?,?,?)", ("t_o", marked, "granted APPROVE", None, "sr-other", base + 20))
    conn.commit()
    conn.close()
    kanban_journal.append("b8", "t_o", "comment_body",
                          {"author": "apollo", "body": "granted APPROVE", "created_at": base + 20,
                           "session_ref": "sr-child", "grant_id": GID}, run_id=7)
    out = tmp_path / "out.db"
    result = kanban_journal_replay.replay_into("b8", snapshot, out, since=0)
    assert result.comments_restored == 1, result.as_dict()
    rc = sqlite3.connect(str(out))
    rows = rc.execute("SELECT session_ref, run_id, grant_id FROM task_comments ORDER BY id").fetchall()
    rc.close()
    assert rows == [("sr-other", None, None), ("sr-child", 7, GID)]



def _journal_at(kanban_journal, monkeypatch, ts, *args, **kw):
    monkeypatch.setattr(kanban_journal.time, "time", lambda: ts)
    assert kanban_journal.append(*args, **kw) is True


@pytest.mark.parametrize("gap", [0, 7], ids=["same-second", "different-second"])
def test_replay_upserts_a_replaced_placement_by_run(journal_env, tmp_path, monkeypatch, gap):
    """t_4b313c15 / Prism 12234d70b060: ``_write_placement`` replaces a worker's ``unrecorded`` placeholder in
    place and journals the replacement as a plain ``placement`` record. Replay must end with ONE row for the
    run carrying the launcher's full record: not the placeholder (same second), not two rows (later second)."""
    kanban_journal, _ = journal_env
    from hermes_cli import kanban_journal_replay

    snapshot = tmp_path / "snap.db"
    conn = _make_board_db(snapshot)
    base = int(time.time()) - 500
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_p", "t", "running", base))
    conn.execute("INSERT INTO tasks VALUES (?,?,?,?)", ("t_q", "q", "running", base))
    conn.commit()
    conn.close()

    placeholder = {"run_id": 34, "host": "ci-box", "route_class": None, "reason": "unrecorded",
                   "entry": "worker_registered"}
    full = {"run_id": 34, "host": "ci-box", "route": "remote-policy", "rule": "policy"}
    _journal_at(kanban_journal, monkeypatch, base + 10.1, "bp", "t_p", "placement", placeholder, run_id=34)
    _journal_at(kanban_journal, monkeypatch, base + 10.6 + gap, "bp", "t_p", "placement", full, run_id=34)
    # A repeated full record for the same run never appends (mirrors _write_placement).
    _journal_at(kanban_journal, monkeypatch, base + 20, "bp", "t_p", "placement", dict(full, rule="again"),
                run_id=34)
    # A run with no prior row still inserts.
    _journal_at(kanban_journal, monkeypatch, base + 21, "bp", "t_p", "placement", {"run_id": 35, "host": "x"},
                run_id=35)
    # Another card's record that carries the same run id never matches t_p's row (lookup keyed by task + run).
    _journal_at(kanban_journal, monkeypatch, base + 22, "bp", "t_q", "placement", {"run_id": 34, "host": "y"},
                run_id=34)

    out = tmp_path / "out.db"
    kanban_journal_replay.replay_into("bp", snapshot, out, since=base)
    again = tmp_path / "out2.db"
    kanban_journal_replay.replay_into("bp", out, again, since=base)

    for db in (out, again):
        rc = sqlite3.connect(str(db))
        rows = rc.execute("SELECT run_id, payload FROM task_events WHERE kind = 'placement' AND task_id = 't_p' "
                          "ORDER BY run_id, id").fetchall()
        other = rc.execute("SELECT run_id, payload FROM task_events WHERE kind = 'placement' AND task_id = 't_q'"
                           ).fetchall()
        rc.close()
        assert [r[0] for r in rows] == [34, 35], rows
        assert [(r[0], json.loads(r[1])["host"]) for r in other] == [(34, "y")], other
        assert json.loads(rows[0][1]) == full
