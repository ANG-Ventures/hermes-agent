"""Rebuild a kanban board DB from a snapshot plus the mutation journal.

The recovery half of :mod:`hermes_cli.kanban_journal`. The snapshot bounds loss
to the snapshot interval; replaying the journal tail on top of it closes that
window to a single fsync.

There is no CLI verb. Usage, with the hermes interpreter; it prints every count::

    from pathlib import Path
    from hermes_cli.kanban_journal_replay import replay_into
    print(replay_into("subs-ace", Path("<backup>/subs-ace.kanban.db"), Path("/tmp/recovered.db")).as_dict())

What replay restores, and what it deliberately does not:

* **Comment bodies -- the reason this exists.** ``comment_body`` records carry
  the full text, so threads written after the snapshot come back. On
  2026-09-21 the subs-ace comment threads were the ONLY unrecoverable part of
  the wipe (card t_357330bf); everything else could be reconstructed. A comment
  keeps its id, which events and records refer to. When another comment has that id,
  it gets a new one, and so does its event.
* **Status / lifecycle events** are replayed into ``task_events`` so the
  audit trail is continuous across the restore seam. An ``operator_override`` also gets
  back the decision row that its writer made: with ``records.decisions`` on, only the
  row tells which message it cited.
* **Close conditions** come back from ``close_condition`` records, each the whole
  row as committed. Nothing is read out of a comment. A settlement made under a
  grant that the snapshot lacks reads as unreadable, never as settled. For which
  time a journal has them all: :mod:`hermes_cli.kanban_journal`.
* **PR links** (``lands-after:``, ``stacked-on:``) of every board live on the default
  board. A restore of the default board writes them; a restore of a named board has no
  default board to write to, so it lists those comments in ``links_not_restored`` and
  the operator posts the lines again once the restored board is in place.
* It does **not** attempt to synthesise task ROWS that never existed in the
  snapshot from event records alone. An event says a task was created; it does
  not carry the full row. Such tasks are reported as ``orphan_events`` for an
  operator rather than half-invented -- inventing a plausible-looking row is
  exactly the failure mode this card is about.

Which lines are replayed: those written after the line of the snapshot's newest
event, whatever the wall clock said. The event and its line have the same random
``line_id``, and ``mono`` orders two lines. Where one of the two has no ``mono`` (an
older build wrote it), a line counts as later by its place in the file or by its time.
When that event has no line at all (raw SQL wrote it, or the journal was off), the newest
event that has one takes its place, and ``mono`` says whether a line came after the second
of the event without a line. Three cases are left to the time alone, later than the snapshot's
newest second: none of the newest 10,000 events has a line, the clock was set back between
the two events, or the line is from a later boot than the event that has one.

Replay is idempotent: re-running against the same snapshot and journal produces
the same DB. A comment is present when its id is taken and (task_id, author,
body, created_at) match, or when they match under another id and the snapshot's
events say that an earlier recovery renumbered it; a line without an id is matched on
those four alone. An event is present when its ``line_id`` is.
"""

from __future__ import annotations

import logging
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_db, kanban_journal, kanban_records_close, kanban_records_decisions

__all__ = ["replay_into", "ReplayResult"]

logger = logging.getLogger(__name__)


class ReplayResult:
    """What a replay did, in numbers an operator can check."""

    def __init__(self) -> None:
        self.entries_read = 0
        self.comments_restored = 0
        self.comment_record_failures = 0
        self.comments_already_present = 0
        self.links_not_restored: list = []
        self.events_restored = 0
        self.override_record_failures = 0
        self.orphan_events = 0
        self.orphan_task_ids: set = set()
        self.grant_ids_dropped = 0
        self.grants_revoked = 0
        self.grants_closed = 0
        self.closes_restored = 0
        self.closes_dropped = 0
        self.snapshot_ts: float = 0.0

    def as_dict(self) -> dict:
        return {
            "entries_read": self.entries_read,
            "comments_restored": self.comments_restored,
            "comment_record_failures": self.comment_record_failures,
            "comments_already_present": self.comments_already_present,
            "links_not_restored": self.links_not_restored,
            "events_restored": self.events_restored,
            "override_record_failures": self.override_record_failures,
            "orphan_events": self.orphan_events,
            "orphan_task_ids": sorted(self.orphan_task_ids),
            "grant_ids_dropped": self.grant_ids_dropped,
            "grants_revoked": self.grants_revoked,
            "grants_closed": self.grants_closed,
            "closes_restored": self.closes_restored,
            "closes_dropped": self.closes_dropped,
            "snapshot_ts": self.snapshot_ts,
        }

    def __str__(self) -> str:
        return (
            "replayed " + str(self.entries_read) + " journal entries: "
            + str(self.comments_restored) + " comments restored ("
            + str(self.comments_already_present) + " already present), "
            + str(self.comment_record_failures) + " comment record failures, "
            + str(self.events_restored) + " events restored, "
            + str(self.override_record_failures) + " override record failures, "
            + str(self.orphan_events) + " orphan events across "
            + str(len(self.orphan_task_ids)) + " unknown task(s), "
            + str(self.closes_restored) + " close conditions restored ("
            + str(self.closes_dropped) + " dropped)"
            + "".join(f"\nPR link not restored, post it again on {task_id}: {line}"
                      for task_id, line in self.links_not_restored)
        )


def _links_left_out(own_links: bool, task_id: Optional[str], body: str) -> list:
    return [] if own_links else [(task_id, line.strip()) for line in body.splitlines()
                                 if re.search(r"\b(?:lands-after|stacked-on):", line, re.I)]


def _snapshot_watermark(conn: sqlite3.Connection) -> float:
    """The newest timestamp the snapshot already contains.

    Journal records at or before this are already in the DB; replaying them
    would duplicate. Taken as the max over comments and events rather than the
    snapshot file's mtime, which can drift from its contents.
    """
    newest = 0.0
    for sql in (
        "SELECT MAX(created_at) FROM task_comments",
        "SELECT MAX(created_at) FROM task_events",
        "SELECT MAX(created_at) FROM tasks",
    ):
        try:
            row = conn.execute(sql).fetchone()
        except sqlite3.Error:
            continue
        if row and row[0]:
            try:
                newest = max(newest, float(row[0]))
            except (TypeError, ValueError):
                continue
    return newest


def _event_payload(kind: str, payload: dict) -> dict:
    # Even with stamping off, later backfill must recognize copied evidence.
    return {**payload, "replayed": True} if kind == "commented" else payload


def replay_into(
    board: Optional[str],
    snapshot: Path,
    into: Path,
    *,
    since: Optional[float] = None,
) -> ReplayResult:
    """Copy *snapshot* to *into*, then replay *board*'s journal on top.

    The snapshot is never modified: recovery must be re-runnable, and a replay
    that mutated its own input would be a one-shot.
    """
    snapshot = Path(snapshot)
    into = Path(into)
    if not snapshot.exists():
        raise FileNotFoundError("snapshot does not exist: " + str(snapshot))
    into.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(snapshot), str(into))

    result = ReplayResult()
    conn = sqlite3.connect(str(into))
    conn.row_factory = sqlite3.Row
    # The copied checkpoint triggers call this, and no witness speaks of a copy (as in kanban_comment_archive.make_whole).
    conn.create_function("hermes_linear_checkpoint_dirty", 2, lambda *_: 1)
    try:
        watermark = _snapshot_watermark(conn) if since is None else float(since)
        result.snapshot_ts = watermark

        comment_cols = {r[1] for r in conn.execute("PRAGMA table_info(task_comments)")}
        has_grant_col = "grant_id" in comment_cols
        has_actors = {"actor_id", "actor_kind", "actor_proof", "via_child"} <= comment_cols

        has_grants_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sign_grants'"
        ).fetchone() is not None
        has_grant_closed_col = has_grants_table and any(
            r[1] == "closed_at" for r in conn.execute("PRAGMA table_info(sign_grants)").fetchall()
        )

        known = {
            str(r[0]) for r in conn.execute("SELECT id FROM tasks").fetchall()
        }

        closes = kanban_records_close.Replay(conn, kanban_journal.read_entries(board))
        for record in kanban_journal.read_entries(board):
            result.entries_read += 1
            ts = kanban_journal.stamp(record)
            if not closes.after_snapshot(record, ts > watermark, since):
                continue
            kind = str(record.get("kind") or "")
            task_id = record.get("task_id")
            payload = record.get("payload") or {}
            if not isinstance(payload, dict):
                payload = {}

            if task_id and task_id not in known:
                # An event for a task the snapshot never had. Reported, not
                # invented: an event does not carry enough to reconstruct the
                # row, and a plausible-looking fabricated task is worse than a
                # named gap.
                result.orphan_events += 1
                result.orphan_task_ids.add(str(task_id))
                continue

            if kind == "comment_body":
                created = payload.get("created_at") or int(ts)
                author = payload.get("author") or "unknown"
                body = payload.get("body") or ""
                if not body:
                    continue
                grant_id = payload.get("grant_id")
                # A granted comment is journaled under its grant-marked author
                # (``[grant:<id>] by (subagent)``) and replay keeps it, so a restore
                # never turns it into a plain operator comment, column or no column
                # (Apollo r8 ruling). A line carrying a grant_id under an unmarked
                # author is marked the same way here.
                if grant_id:
                    from hermes_cli import kanban_sign_grants as ksg

                    if ksg.parse_granted_author(author) is None:
                        author = ksg.granted_author(author, grant_id)
                # grant_id is part of the row's identity: a granted record and an
                # identical ungranted operator record are two comments, and
                # collapsing them would lose the durable one (Prism 3ee6a1868ab2).
                dupe_sql = ("SELECT id FROM task_comments WHERE task_id = ? AND author = ? "
                            "AND body = ? AND created_at = ?")
                dupe_args = [task_id, author, body, created]
                if has_grant_col:
                    dupe_sql += " AND grant_id IS ?"
                    dupe_args.append(grant_id)
                # An equal comment under another id is a second post, as long as this id is free.
                comment_id, event_id = closes.comment_id(payload), closes.post_event(task_id, payload)
                if closes.has_comment(task_id, payload, conn.execute(dupe_sql, dupe_args)):
                    result.comments_already_present += 1
                    continue
                if has_grant_col and grant_id and (ksg.parse_granted_author(author) or (None, None))[1] == grant_id:
                    # The same comment restored earlier into a pre-migration board: its author marker
                    # carries this grant id but its grant_id column is NULL. Backfill it instead of
                    # inserting a second copy (Prism 39c9e9e4455a). Only that restored row qualifies: it
                    # carries this record's run_id and session_ref too, so an ordinary comment whose author
                    # merely carries the marker is never collapsed into the granted one (Prism af6b6e94038c).
                    backfilled = conn.execute(
                        "UPDATE task_comments SET grant_id = ? WHERE id = (SELECT id FROM task_comments "
                        "WHERE task_id = ? AND author = ? AND body = ? AND created_at = ? AND grant_id IS NULL "
                        "AND run_id IS ? AND session_ref IS ? ORDER BY id LIMIT 1)",
                        (grant_id, task_id, author, body, created, record.get("run_id"),
                         payload.get("session_ref")),
                    ).rowcount
                    if backfilled:
                        result.comments_already_present += 1
                        continue
                # grant_id survives the restore into a migrated board; into a
                # pre-migration board the marked author still carries the grant id.
                cols = ["id", "task_id", "author", "body", "run_id", "session_ref", "created_at"]
                vals = [comment_id, task_id, author, body, record.get("run_id"),
                        payload.get("session_ref"), created]
                if has_grant_col:
                    cols.append("grant_id")
                    vals.append(grant_id)
                elif grant_id:
                    result.grant_ids_dropped += 1
                    logger.warning(
                        "journal replay: %s comment by %s at %s lost grant_id %s "
                        "(snapshot predates task_comments.grant_id)",
                        task_id, author, created, grant_id,
                    )
                cur = conn.execute(
                    "INSERT INTO task_comments (" + ", ".join(cols) + ") VALUES ("
                    + ", ".join("?" * len(cols)) + ")",
                    vals,
                )
                if has_actors:  # a snapshot can predate the actor columns
                    from hermes_cli.kanban_actors import stamp_comment

                    stamp_comment(conn, cur.lastrowid, author=author, proof="none")
                closes.restored_comment(cur.lastrowid, payload, event_id)   # before the records: they look the event up
                own_links = board in (None, "", kanban_db.DEFAULT_BOARD)
                result.links_not_restored += _links_left_out(own_links, task_id, body)
                # Derived records must never cost recovery the original comment.
                conn.execute("SAVEPOINT comment_records")
                try:
                    from hermes_cli.kanban_records_rebuild import restored

                    restored(conn, cur.lastrowid, actor_proof=payload.get("actor_proof"), links=own_links,
                             indent=payload.get("indent") or "", machine=payload.get("operator_kind") == "machine",
                             verdict_proof=payload.get("verdict_proof"))
                except Exception as exc:
                    conn.execute("ROLLBACK TO comment_records")
                    result.comment_record_failures += 1
                    logger.warning("journal replay: %s comment %s records rolled back: %r",
                                   task_id, cur.lastrowid, exc)
                finally:
                    conn.execute("RELEASE comment_records")
                result.comments_restored += 1
                continue

            if kind == "sign_grant_revoked":
                # A grant live in the snapshot and revoked after it must come back revoked, never
                # live (Prism a35d26840b79). A grant the snapshot lacks stays absent.
                # Only a pre-grant snapshot (no table, no grant to revive) skips it; any other failure
                # propagates, so a revocation that did not land never reads as a clean restore
                # (Prism da22ed097c63).
                if task_id and payload.get("grant_id") and has_grants_table:
                    revoked_at = payload.get("revoked_at")
                    result.grants_revoked += conn.execute(
                        "UPDATE sign_grants SET revoked_at = ? WHERE grant_id = ? AND task_id = ? "
                        "AND revoked_at IS NULL",
                        (int(ts if revoked_at is None else revoked_at), payload["grant_id"], task_id),
                    ).rowcount
                continue

            if kind == "sign_grant_closed":
                # A grant closed after the snapshot comes back closed (t_4548202f): no new write, its rows stand
                # until expiry. A revoked grant stays revoked; a pre-column snapshot skips it (the grant then
                # lapses at its expiry, still bounded).
                if task_id and payload.get("grant_id") and has_grant_closed_col:
                    closed_at = payload.get("closed_at")
                    result.grants_closed += conn.execute(
                        "UPDATE sign_grants SET closed_at = ? WHERE grant_id = ? AND task_id = ? "
                        "AND closed_at IS NULL AND revoked_at IS NULL",
                        (int(ts if closed_at is None else closed_at), payload["grant_id"], task_id),
                    ).rowcount
                continue

            if closes.took(kind, task_id, payload, record):
                continue

            # Every other kind is a lifecycle event: replay it so the audit
            # trail is continuous across the restore seam.
            if not kind or not task_id:
                continue
            import json as _json

            payload = _event_payload(kind, payload)
            pl = _json.dumps(payload, ensure_ascii=False) if payload else None
            run_id = record.get("run_id")
            if kind in ("placement", "allocation") and run_id is not None and "unreadable_payload" not in payload:
                # One placement row per run, as ``_write_placement`` keeps it (t_4b313c15, Prism 12234d70b060):
                # a full record replaces an ``unrecorded`` placeholder in place, any other prior record stands,
                # and a run with no row gets one. A (task, kind, second) dedup would keep the placeholder or
                # append a second row.
                prior = conn.execute(
                    "SELECT id, json_extract(payload, '$.reason') FROM task_events WHERE run_id = ? AND task_id = ? "
                    "AND kind IN ('placement', 'allocation') ORDER BY id DESC LIMIT 1",
                    (int(run_id), task_id),
                ).fetchone()
                if prior is not None:
                    if prior[1] == "unrecorded" and payload.get("reason") != "unrecorded":
                        conn.execute("UPDATE task_events SET payload = ? WHERE id = ?", (pl, prior[0]))
                        result.events_restored += 1
                    continue
            elif closes.had_event(record, kind, int(ts)):
                continue
            cur = conn.execute(
                "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (task_id, run_id, kind, pl, int(ts)),
            )
            closes.keep_line(record, cur.lastrowid)
            result.events_restored += 1
            if kind == "operator_override" and not kanban_records_decisions.restore_override(conn, task_id, pl, int(ts)):
                result.override_record_failures += 1

        result.closes_restored, result.closes_dropped = closes.finish()
        conn.commit()
    finally:
        conn.close()
    return result
