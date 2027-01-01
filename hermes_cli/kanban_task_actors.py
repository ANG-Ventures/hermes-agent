"""Who created a card and who it is assigned to, as actor ids beside the labels (D2 K2, ``records.actors``).

Run python -m hermes_cli.kanban_task_actors [--apply] on the selected board to fill the open cards.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing, nullcontext
import json
import sqlite3
from typing import Optional

from hermes_cli import kanban_actors as actors, kanban_records as records, record_switch
from hermes_cli.kanban_constants import FROM_FIRST_CREATED_EVENT

STAMPED_KINDS = frozenset({"created", "assigned", "specified", "decomposed", "review_requested",
                           "changes_requested", "sendback", "reopened"})


def event_writer(kind: str) -> tuple[Optional[str], Optional[str]]:
    """``(actor_profile, actor_session_id)`` of an event row, ``kanban_db._event_actor`` corrected by the home.

    A process that serves several profiles has the environment of the one it was launched as, so inside a served turn
    every event names the served profile. A ``created`` event with no identity at all names the profile whose home the
    process runs in, unless that is the root. Never the caller-supplied created_by label. With the switch off: as is."""
    from hermes_cli import kanban_db as kb
    from hermes_constants import get_hermes_home_override

    profile, session_id = kb._event_actor()
    served = get_hermes_home_override() is not None
    if kb._EVENT_ACTOR.get() is None and (served or (kind == "created" and profile is None)) and (
            record_switch.mode("actors") != "off"):
        from hermes_cli.profiles import current_profile_name

        name = current_profile_name()
        if served or name not in ("default", "custom"):
            profile = name
    return profile, session_id


def record_attachment_read(conn: sqlite3.Connection, task_id: str, attachment_id: int, *, by: str) -> None:
    """One ``attachment_read`` event: who was handed the bytes, never what they are or where they lie (t_4948f32a).
    A delegate child may read, so it may also leave this row: fixed payload, no card state."""
    from hermes_cli import kanban_db as kb

    _, session_id = event_writer("attachment_read")
    lift = kb.delegated_child_write(conn) if kb._is_delegated_child() else nullcontext()
    with lift, kb.write_txn(conn, journals=True):
        kb._append_event(conn, task_id, "attachment_read",
                         {"attachment_id": attachment_id, "by": by, "session": session_id})


def _actor_id(label) -> Optional[str]:
    return actors.resolve(label).id or None


def stamp(conn: sqlite3.Connection, task_id: str, kind: str, profile: Optional[str]) -> None:
    # These transitions include implicit assignments (review, send-back,
    # dispatcher default and triage). Read the resulting label, not intent.
    mode = record_switch.mode("actors")
    if mode == "off":
        return
    try:
        row = conn.execute("SELECT assignee FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return
        assignee = _actor_id(row[0])
        if kind == "created":
            conn.execute("UPDATE tasks SET assignee_actor=?, creator_actor=? WHERE id=?",
                         (assignee, _actor_id(profile), task_id))
        else:
            conn.execute("UPDATE tasks SET assignee_actor=? WHERE id=?", (assignee, task_id))
    except Exception as exc:
        if mode == "on" or not conn.in_transaction:
            raise
        records.failed("actors", exc)


def backfill(conn: sqlite3.Connection, *, apply: bool = False) -> dict[str, int]:
    """Count the open cards whose actor ids are missing or old, or repair them; safe to repeat.

    An old ``created`` event names the profile its process was launched as, which in a process that serves several
    is not always the creator. The proof that it is: that profile's own session store holds the event's session. With
    no such proof the creator stays NULL (``creator unproven/<profile>``): once written it is never repaired.
    Everything is read before the write lock; a card that changed since is skipped."""
    from hermes_cli import kanban_db as kb

    if apply and record_switch.mode("actors") == "off":
        raise ValueError("enable records.actors before applying")
    # Pin one validated registry for the whole pass. resolve() falls back
    # on read errors; that would silently replace custom aliases with labels.
    registry = actors.current_registry()

    def actor_id(label):
        bare, _ = actors._split(label)
        actor = registry.by_label.get(bare)
        return actor.id if actor else bare or None

    counts, owners, updates = Counter(cards=0), {}, []
    for tid, label, old, creator, profile, session_id in conn.execute(
            "SELECT t.id, t.assignee, t.assignee_actor, t.creator_actor, e.actor_profile, e.actor_session_id "
            f"FROM tasks t LEFT JOIN task_events e ON e.id = (SELECT id {FROM_FIRST_CREATED_EVENT.format('t.id')}) "
            "WHERE t.status NOT IN ('done','archived')").fetchall():
        found = creator
        if creator is None and profile:
            if session_id not in owners:
                owners[session_id] = kb.session_owner_profile(session_id)
            if owners[session_id] == profile:
                found = actor_id(profile)
                counts[f"creator/{found}"] += 1
            else:
                counts[f"creator unproven/{profile}"] += 1
        # A mode-off reassignment can leave a non-null, stale assignee.
        if (actor_id(label), found) != (old, creator):
            counts["cards"] += 1
            updates.append((actor_id(label), found, tid, label, old, creator))
    if apply:
        with kb.write_txn(conn):
            conn.executemany("UPDATE tasks SET assignee_actor=?, creator_actor=? WHERE id=? AND assignee IS ? "
                             "AND assignee_actor IS ? AND creator_actor IS ?", updates)
    return dict(counts)


if __name__ == "__main__":
    from hermes_cli import kanban_db as kb

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="write the missing ids (default: dry run)")
    args = parser.parse_args()
    with kb.connect_closing() if args.apply else closing(kb.connect_readonly()) as conn:
        print("apply" if args.apply else "dry run", json.dumps(backfill(conn, apply=args.apply), sort_keys=True))
