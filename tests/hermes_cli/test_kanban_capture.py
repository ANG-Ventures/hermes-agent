"""Durable revisioned capture of card-record changes (store slice 2, S2-B).

``test_capture_writer_commit_and_ack_matrix`` drives two isolated synthetic boards with the same
script: one enrolled for capture, one never enrolled. Producers are the public kanban functions
(create, link, comment, edit, assign, claim, heartbeat, complete, archive, hard delete), a real
comment-patch producer, and raw SQL from a second SQLite connection (eventless edit, retention
move, heartbeat-only write). After every step a second raw connection reads the source tables and
the capture tables and checks:

* exactly the keys whose logical record changed got a newer generation (and the revision moved iff
  something logical changed): heartbeat-only and liveness writes capture nothing;
* every dirty key read back carries the committed source state (or a tombstone when gone);
* a retention move of a comment is not a delete; a hard delete tombstones card, comments, links;
* the never-enrolled board has the same records and no capture schema at all.

Then the delivery half: exact-generation ack (a newer write after the read stays dirty), an aborted
commit changes nothing, capture continues while paused, a process killed at the revision, read and
ack cuts leaves the committed state intact, and the fail-closed epochs (foreign enrollment, altered
trigger, generation from the future) refuse. All boards are synthetic and local; nothing is sent.
"""
from __future__ import annotations

import contextlib
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_studio_allowlist as allowlist

REPO = Path(__file__).resolve().parents[2]
NS = "synthetic-capture"
_KILL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _raw(path: Path) -> sqlite3.Connection:
    """A second, independent connection (not the kanban opener)."""
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=30)
    return conn


def _logical(path: Path, *, retained: bool = True) -> dict[tuple[str, str], tuple]:
    """Record state read from the SOURCE tables; with ``retained``, comments a retention move took
    out of ``task_comments`` (kept by the capture) still count as logical rows."""
    with _raw(path) as conn:
        out: dict[tuple[str, str], tuple] = {}
        for row in conn.execute(f"SELECT id, {', '.join(cap.CARD_COLUMNS)} FROM tasks"):
            out[("card", row[0])] = tuple(row[1:])
        for row in conn.execute("SELECT id, task_id, author, body FROM task_comments"):
            out[("comment", str(row[0]))] = tuple(row[1:])
        has_retained = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'kanban_capture_retained'").fetchone()
        if has_retained and retained:
            for row in conn.execute("SELECT comment_id, task_id, author, body FROM kanban_capture_retained"):
                out.setdefault(("comment", str(row[0])), tuple(row[1:]))
        for row in conn.execute("SELECT parent_id, child_id, kind FROM task_links"):
            out[("link", f"{row[0]}>{row[1]}")] = (row[2],)
        # A comment or link whose card is gone is logically gone (a raw card delete orphans it).
        cards = {key for kind, key in out if kind == "card"}
        out = {k: v for k, v in out.items()
               if (k[0] != "comment" or v[0] in cards)
               and (k[0] != "link" or set(k[1].split(">")) <= cards)}
    return out


def _capture(path: Path) -> tuple[int, dict[tuple[str, str], int]]:
    with _raw(path) as conn:
        rev = conn.execute("SELECT revision FROM kanban_capture_meta").fetchone()[0]
        dirty = {(k, key): g for k, key, g in conn.execute("SELECT kind, key, generation FROM kanban_capture_dirty")}
    return rev, dirty


def _schema(path: Path) -> list[tuple]:
    with _raw(path) as conn:
        return sorted(conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall(),
                      key=lambda r: (r[0], r[1]))


def _relabel(state: dict, ids: dict[str, str]) -> dict:
    """Replace a board's card ids with script labels so two boards compare."""
    back = {v: k for k, v in ids.items()}

    def sub(text):
        if not isinstance(text, str):
            return text
        for real, label in back.items():
            text = text.replace(real, label)
        return text

    out = {}
    for (kind, key), value in state.items():
        if kind == "comment":
            key = "#"  # comment ids are board-local autoincrements; compare by content
            out.setdefault((kind, sub(value[0]), value[1], sub(value[2])), 0)
            out[(kind, sub(value[0]), value[1], sub(value[2]))] += 1
            continue
        out[(kind, sub(key))] = tuple(sub(v) for v in value)
    return out


def _kill_child(path: Path, body: str, enrollment: cap.Enrollment) -> None:
    """Run ``body`` in a fresh process with a trace hook that SIGKILLs it at the marked statement."""
    code = textwrap.dedent(f"""
        import os, signal, sqlite3, sys
        from pathlib import Path
        sys.path.insert(0, {str(REPO)!r})
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_capture as cap
        NS, EID = {enrollment.namespace!r}, {enrollment.enrollment_id!r}
        def killer(match):
            def hook(sql):
                if match(sql):
                    os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))
            return hook
        with kb.connect_closing(Path({str(path)!r})) as conn:
    """) + textwrap.indent(textwrap.dedent(body), "    ")
    env = dict(os.environ, PYTHONPATH=str(REPO))
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(REPO), env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    assert proc.returncode == -_KILL, (proc.returncode, proc.stderr[-3000:])


@pytest.mark.skipif(sys.platform == "win32", reason="kills child processes with SIGKILL at commit cuts")
def test_link_tombstone_evidence_rolls_back_and_cas_never_clears_a_newer_kind(tmp_path):
    path = tmp_path / "board.db"
    with contextlib.closing(kb.connect(path)) as conn:
        p = kb.create_task(conn, title="parent")
        c = kb.create_task(conn, title="child")
        kb.link_tasks(conn, p, c, kind="after-merge")
        enr = cap.enroll(conn, NS)
        key = f"{p}>{c}"
        with contextlib.closing(_raw(path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("DELETE FROM task_links WHERE parent_id = ? AND child_id = ?", (p, c))
            assert cap.pending_removed_kind(writer, key) == "after-merge"
            writer.execute("ROLLBACK")
        assert cap.enrollment(conn) == enr
        assert cap.pending_removed_kind(conn, key) is None
        assert kb.unlink_tasks(conn, p, c)
        _, items = cap.read_batch(conn, namespace=NS, enrollment_id=enr.enrollment_id)
        old = next(i for i in items if i.key == key)
        assert old.state is None and cap.pending_removed_kind(conn, key, old.generation) == "after-merge"
        kb.link_tasks(conn, p, c, kind="derived-from")
        assert cap.pending_removed_kind(conn, key) is None
        assert kb.unlink_tasks(conn, p, c)
        assert cap.ack(conn, [old], namespace=NS, enrollment_id=enr.enrollment_id) == 0
        assert cap.pending_removed_kind(conn, key, old.generation) is None
        assert cap.pending_removed_kind(conn, key) == "derived-from"


def test_capture_writer_commit_and_ack_matrix(tmp_path, monkeypatch, all_assignees_spawnable):
    enrolled_path, plain_path, fresh_path = tmp_path / "enrolled.db", tmp_path / "plain.db", tmp_path / "fresh.db"
    with kb.connect_closing(fresh_path):
        pass
    fresh_schema = _schema(fresh_path)

    boards = {}
    ids: dict[Path, dict[str, str]] = {enrolled_path: {}, plain_path: {}}
    for path in (enrolled_path, plain_path):
        boards[path] = kb.connect(path)
        conn = boards[path]
        # Existing records before enrollment: the snapshot must carry them.
        ids[path]["S"] = kb.create_task(conn, title="seed", body="seed body", assignee="lane-a")
        ids[path]["T"] = kb.create_task(conn, title="seed child", assignee="lane-a")
        kb.link_tasks(conn, ids[path]["S"], ids[path]["T"])
        kb.add_comment(conn, ids[path]["S"], "tester", "seed comment")

    # Enrollment: schema + snapshot in one transaction; every existing record dirty at generation 1.
    pre_enroll_logical = _logical(enrolled_path)
    enrollment = cap.enroll(boards[enrolled_path], NS)
    rev, dirty = _capture(enrolled_path)
    assert rev == 1 and dirty == {key: 1 for key in pre_enroll_logical}
    assert cap.enroll(boards[enrolled_path], NS) == enrollment  # idempotent, no second snapshot
    with pytest.raises(cap.CaptureError):
        cap.enroll(boards[enrolled_path], "other-namespace")
    assert _capture(enrolled_path) == (1, dirty)

    def comment_id_of(path, task_label, body):
        with _raw(path) as raw:
            return raw.execute("SELECT id FROM task_comments WHERE task_id = ? AND body = ?",
                               (ids[path][task_label], body)).fetchone()[0]

    def raw_exec(path, sql, params=()):
        with _raw(path) as raw:
            raw.execute(sql, params)

    # (label, fn(path, conn), logical change expected?)
    steps = [
        ("create A", lambda p, c: ids[p].__setitem__("A", kb.create_task(c, title="alpha", assignee="lane-a")), True),
        ("create B", lambda p, c: ids[p].__setitem__("B", kb.create_task(c, title="beta", assignee="lane-a")), True),
        ("link A->B (child demoted)", lambda p, c: kb.link_tasks(c, ids[p]["A"], ids[p]["B"]), True),
        ("comment on B", lambda p, c: kb.add_comment(c, ids[p]["B"], "tester", "beta comment"), True),
        ("edit A title", lambda p, c: kb.edit_task(c, ids[p]["A"], title="alpha v2"), True),
        ("assign A", lambda p, c: kb.assign_task(c, ids[p]["A"], "lane-b"), True),
        ("claim A (status)", lambda p, c: kb.claim_task(c, ids[p]["A"]), True),
        ("heartbeat claim A", lambda p, c: kb.heartbeat_claim(c, ids[p]["A"]), False),
        ("heartbeat worker A", lambda p, c: kbd.heartbeat_worker(c, ids[p]["A"], note="tick"), False),
        ("raw heartbeat-only write", lambda p, c: raw_exec(
            p, "UPDATE tasks SET last_heartbeat_at = ?, claim_expires = ? WHERE id = ?",
            (int(time.time()) + 5, int(time.time()) + 900, ids[p]["A"])), False),
        ("complete A (B ready)", lambda p, c: kb.complete_task(c, ids[p]["A"], result="done"), True),
        ("claim B", lambda p, c: kb.claim_task(c, ids[p]["B"]), True),
        ("complete B", lambda p, c: kb.complete_task(c, ids[p]["B"], result="done"), True),
        ("done-child kind UPSERT", lambda p, c: kb.link_tasks(c, ids[p]["A"], ids[p]["B"], kind="derived-from"), True),
        ("same-kind re-link (no change)", lambda p, c: kb.link_tasks(c, ids[p]["A"], ids[p]["B"], kind="derived-from"), False),
        ("comment patch: add", lambda p, c: allowlist._count_comment(c, ids[p]["A"], "cap-x", ids[p]["B"], "op", 0.0), True),
        ("comment patch: amend", lambda p, c: allowlist._count_comment(c, ids[p]["A"], "cap-x", ids[p]["S"], "op", 0.0), True),
        ("raw eventless edit of B", lambda p, c: raw_exec(
            p, "UPDATE tasks SET title = 'beta edited raw' WHERE id = ?", (ids[p]["B"],)), True),
        ("raw retention move of B's comment", lambda p, c: raw_exec(
            p, "DELETE FROM task_comments WHERE id = ?", (comment_id_of(p, "B", "beta comment"),)), False),
        ("archive A", lambda p, c: kb.archive_task(c, ids[p]["A"]), True),
        ("hard delete A", lambda p, c: kb.delete_archived_task(c, ids[p]["A"]), True),
        ("archive B", lambda p, c: kb.archive_task(c, ids[p]["B"]), True),
        ("hard delete B (retained comment)", lambda p, c: kb.delete_archived_task(c, ids[p]["B"]), True),
        ("create C", lambda p, c: ids[p].__setitem__("C", kb.create_task(c, title="gamma", assignee="lane-a")), True),
        ("create D", lambda p, c: ids[p].__setitem__("D", kb.create_task(c, title="delta", assignee="lane-a")), True),
        ("link C->D", lambda p, c: kb.link_tasks(c, ids[p]["C"], ids[p]["D"]), True),
        ("comment on C", lambda p, c: kb.add_comment(c, ids[p]["C"], "tester", "gamma comment"), True),
        ("ack all", lambda p, c: p == enrolled_path and cap.ack(
            c, cap.read_batch(c, namespace=NS, enrollment_id=enrollment.enrollment_id, limit=10_000)[1],
            namespace=NS, enrollment_id=enrollment.enrollment_id), False),
        ("raw card-only delete of C (orphans comment, link)", lambda p, c: raw_exec(
            p, "DELETE FROM tasks WHERE id = ?", (ids[p]["C"],)), True),
    ]

    retained_body = None
    for label, fn, logical_change in steps:
        before_logical, (before_rev, before_dirty) = _logical(enrolled_path), _capture(enrolled_path)
        if label.startswith("raw retention"):
            retained_body = "beta comment"
            retained_id = str(comment_id_of(enrolled_path, "B", "beta comment"))
        for path in (enrolled_path, plain_path):
            fn(path, boards[path])
        after_logical, (after_rev, after_dirty) = _logical(enrolled_path), _capture(enrolled_path)

        changed = {k for k in before_logical.keys() | after_logical.keys()
                   if before_logical.get(k) != after_logical.get(k)}
        bumped = {k for k, g in after_dirty.items() if g != before_dirty.get(k)}
        if label == "ack all":
            assert not after_dirty and after_rev == before_rev
            continue
        assert bool(changed) is logical_change, (label, changed)
        assert bumped == changed, (label, "captured", bumped, "logical", changed)
        assert (after_rev > before_rev) is logical_change, label
        assert all(g <= after_rev for g in after_dirty.values()), label
        assert all(after_dirty.get(k) == g for k, g in before_dirty.items() if k not in changed), \
            (label, "an unchanged key lost or moved its dirty generation")

        # Read back through the capture reader: one committed source state per generation.
        rev, items = cap.read_batch(boards[enrolled_path], namespace=NS,
                                    enrollment_id=enrollment.enrollment_id, limit=10_000)
        assert rev == after_rev
        assert {(i.kind, i.key): i.generation for i in items} == after_dirty, label
        for item in items:
            src = after_logical.get((item.kind, item.key))
            if src is None:
                assert item.state is None, (label, item)
            elif item.kind == "card":
                assert tuple(item.state[c] for c in cap.CARD_COLUMNS) == src, (label, item)
            elif item.kind == "comment":
                assert (item.state["task_id"], item.state["author"], item.state["body"]) == src, (label, item)
            else:
                assert (item.state["kind"],) == src, (label, item)

        # The never-enrolled board: same records, no capture schema.
        assert _relabel(_logical(plain_path), ids[plain_path]) == \
            _relabel(_logical(enrolled_path, retained=False), ids[enrolled_path]), label
        assert not [r for r in _schema(plain_path) if "kanban_capture" in (r[1] or "")], label

        if label.startswith("raw retention"):
            # Not a delete: the logical comment survives with its body, card still live.
            (match,) = [i for i in items if i.kind == "comment" and i.key == retained_id]
            assert match.state is not None and match.state["retained"] and match.state["body"] == retained_body
        if label == "hard delete A":
            gone = {(i.kind, i.key) for i in items if i.state is None}
            a = ids[enrolled_path]["A"]
            assert ("card", a) in gone and ("link", f"{a}>{ids[enrolled_path]['B']}") in gone
            assert any(k == "comment" for k, _ in gone)
        if label.startswith("raw card-only delete"):
            c_id = ids[enrolled_path]["C"]
            gone = {(i.kind, i.key) for i in items if i.state is None}
            assert ("card", c_id) in gone and ("link", f"{c_id}>{ids[enrolled_path]['D']}") in gone
            assert any(k == "comment" for k, _ in gone), items
        if label.startswith("hard delete B"):
            assert ("comment", retained_id) in {(i.kind, i.key) for i in items if i.state is None}
            with _raw(enrolled_path) as raw:
                assert raw.execute("SELECT count(*) FROM kanban_capture_retained").fetchone()[0] == 0

    assert _schema(plain_path) == fresh_schema, "an unenrolled board's schema changed"

    # ---- delivery half on the enrolled board ----
    conn = boards[enrolled_path]
    eid = enrollment.enrollment_id
    s_id = ids[enrolled_path]["S"]
    kb.edit_task(conn, s_id, title="seed v1")
    rev, items = cap.read_batch(conn, namespace=NS, enrollment_id=eid, limit=10_000)
    assert items
    # A newer change committed after the read: acking the delivered generation must not clear it.
    kb.edit_task(conn, s_id, title="seed v2")
    cleared = cap.ack(conn, items, namespace=NS, enrollment_id=eid)
    assert cleared == len(items) - 1
    rev2, left = cap.read_batch(conn, namespace=NS, enrollment_id=eid)
    assert [(i.kind, i.key) for i in left] == [("card", s_id)] and left[0].generation > rev
    assert left[0].state["title"] == "seed v2"

    # An aborted commit: neither the source nor the capture moves.
    before = (_logical(enrolled_path), _capture(enrolled_path))
    with pytest.raises(RuntimeError):
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET title = 'never' WHERE id = ?", (s_id,))
            raise RuntimeError("abort")
    assert (_logical(enrolled_path), _capture(enrolled_path)) == before

    # Pause retains capture: nothing skipped, nothing cleared.
    cap.set_paused(conn, True, namespace=NS, enrollment_id=eid)
    kb.add_comment(conn, s_id, "tester", "while paused")
    assert cap.enrollment(conn).paused
    _, during = cap.read_batch(conn, namespace=NS, enrollment_id=eid)
    assert {i.kind for i in during} == {"card", "comment"}
    cap.set_paused(conn, False, namespace=NS, enrollment_id=eid)
    assert _capture(enrolled_path)[1] == {(i.kind, i.key): i.generation for i in during}

    # Kill at the revision cut: the trigger bumped the revision inside the writer's transaction,
    # the process dies before COMMIT. After reopen: no source change, no revision, no dirty move.
    before = (_logical(enrolled_path), _capture(enrolled_path))
    _kill_child(enrolled_path, f"""
        conn.set_trace_callback(killer(lambda s: s.strip().upper() == "COMMIT"))
        kb.edit_task(conn, {s_id!r}, title="killed before commit")
    """, enrollment)
    assert (_logical(enrolled_path), _capture(enrolled_path)) == before

    # Kill at the read cut: a reader dies mid-read; nothing is consumed.
    _kill_child(enrolled_path, """
        conn.set_trace_callback(killer(lambda s: "FROM kanban_capture_dirty" in s))
        cap.read_batch(conn, namespace=NS, enrollment_id=EID)
    """, enrollment)
    assert (_logical(enrolled_path), _capture(enrolled_path)) == before

    # Kill at the ack cut: the CAS delete ran, the process dies before COMMIT; the key stays dirty
    # at its generation and a later ack of the same generation clears it.
    _, pending = cap.read_batch(conn, namespace=NS, enrollment_id=eid)
    triples = [(i.kind, i.key, i.generation) for i in pending]
    _kill_child(enrolled_path, f"""
        conn.set_trace_callback(killer(lambda s: s.strip().upper() == "COMMIT"))
        cap.ack(conn, {triples!r}, namespace=NS, enrollment_id=EID)
    """, enrollment)
    assert (_logical(enrolled_path), _capture(enrolled_path)) == before
    assert cap.ack(conn, triples, namespace=NS, enrollment_id=eid) == len(triples)
    assert cap.read_batch(conn, namespace=NS, enrollment_id=eid)[1] == []

    # Fail closed on epochs this capture cannot prove.
    with pytest.raises(cap.CaptureUnsupported):
        cap.read_batch(conn, namespace=NS, enrollment_id="0" * 32)  # replaced / foreign file
    with pytest.raises(cap.CaptureUnsupported):
        cap.ack(conn, [("card", s_id, _capture(enrolled_path)[0] + 1)], namespace=NS, enrollment_id=eid)
    with pytest.raises(cap.CaptureUnsupported):
        cap.read_batch(boards[plain_path], namespace=NS, enrollment_id=eid)  # never enrolled
    conn.execute("DROP TRIGGER kanban_capture_comment_retain")  # e.g. a table rebuild took it down
    with pytest.raises(cap.CaptureUnsupported):
        cap.read_batch(conn, namespace=NS, enrollment_id=eid)
    with pytest.raises(cap.CaptureUnsupported):
        cap.enroll(conn, NS)

    for path in (enrolled_path, plain_path):
        boards[path].close()

    # No kanban verb surface imports the capture module: unenrolled boards pay nothing.
    probe = subprocess.run(
        [sys.executable, "-c",
         "import sys; import hermes_cli.kanban, hermes_cli.kanban_db, tools.kanban_tools; "
         "print('hermes_cli.kanban_db_capture' in sys.modules)"],
        cwd=str(REPO), env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    assert probe.returncode == 0, probe.stderr[-2000:]
    assert probe.stdout.strip().splitlines()[-1] == "False"
