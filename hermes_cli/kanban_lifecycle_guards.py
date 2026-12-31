"""Persistent entry guards for lifecycle states with mandatory exit data."""
from __future__ import annotations

import re
import sqlite3
import weakref
from typing import Optional


def body_event(body: str | None) -> str | None:
    match = re.search(r"(?m)^unblock_when:[ \t]*event:([A-Za-z0-9_.:-]+)[ \t]*$", body or "")
    return match[1] if match else None


def has_event_gate(body: str | None, conn=None, task_id=None) -> bool:
    from hermes_cli import kanban_db_waits as waits

    legacy = body_event(body) is not None
    if conn is None or task_id is None:
        return legacy
    return waits.answer('event', task_id, lambda: legacy,
                        lambda: legacy or waits.event_gate(conn, task_id) is not None, hold=False)


def install(conn: sqlite3.Connection) -> None:
    installed = dict(conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'"))
    changed = {name: sql for name, sql in _trigger_definitions().items()
               if installed.get(name) != sql}
    if not changed:
        return
    # DDL must not commit the caller's transaction or leave a partial upgrade.
    conn.execute("SAVEPOINT lifecycle_guards_install")
    try:
        for name, sql in changed.items():
            conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
            conn.execute(sql)
    except BaseException:
        conn.execute("ROLLBACK TO lifecycle_guards_install")
        conn.execute("RELEASE lifecycle_guards_install")
        raise
    conn.execute("RELEASE lifecycle_guards_install")


def install_session(conn: sqlite3.Connection) -> None:
    """Per connection, unless ``records.reviews`` is off as it opens: the raw moves of a card into and out of review
    reach its review cycle (ontology D1 A2). In: the hand-off that ``tasks_review_handoff*`` made up, with no
    implementer. TEMP triggers, because in the file they would break every writer without the function. They name no
    record table, and no exception leaves the function in ``shadow``, so a cycle that cannot be written does not fail
    the status write."""
    from hermes_cli import record_switch

    # The persistent guard must work for raw SQLite writers too. Refresh its
    # SQL on a mode change without requiring a schema migration or a UDF.
    guard = conn.execute("SELECT sql FROM sqlite_master WHERE name='tasks_scheduled_wake_update'").fetchone()
    if guard and ('task_waits' in guard[0]) != (record_switch.mode('waits') == 'on'):
        install(conn)
    if record_switch.mode("reviews") == "off":
        return
    from hermes_cli.kanban_records import failed, left_review
    from hermes_cli.kanban_records_reviews import record_entry, record_exit

    own = weakref.ref(conn)   # the connection owns the function: no cycle that keeps it open

    def moved(task_id: str, event_id: Optional[int], reviewer: Optional[str], at: Optional[int]) -> None:
        mode = "shadow"
        try:
            mode, caller = record_switch.mode("reviews"), own()
            if mode == "off" or caller is None:
                return
            if event_id is None or at is None:
                if not left_review(task_id):
                    record_exit(caller, task_id)
            else:
                record_entry(caller, task_id, event_id, reviewer, at)
        except BaseException as exc:   # SQLite would fail the board's statement for any of them
            if mode == "on":
                raise
            failed("reviews", exc)

    conn.create_function("kanban_review_moved", 4, moved)
    conn.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS kanban_review_cycle_entry
        AFTER INSERT ON main.task_events
        WHEN CASE WHEN NEW.kind = 'review_requested' AND json_valid(NEW.payload)
                  THEN json_extract(NEW.payload, '$.source') = 'lifecycle_entry_repair' ELSE 0 END
        BEGIN
            SELECT kanban_review_moved(NEW.task_id, NEW.id, json_extract(NEW.payload, '$.reviewer'), NEW.created_at);
        END
    """)
    conn.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS kanban_review_cycle_exit
        AFTER UPDATE OF status ON main.tasks
        WHEN OLD.status IS NOT NEW.status AND NEW.status IN ('done', 'archived', 'blocked', 'ready')
        BEGIN
            SELECT kanban_review_moved(NEW.id, NULL, NULL, NULL);
        END
    """)


def _trigger_definitions() -> dict[str, str]:
    from hermes_cli import record_switch
    definitions = {}
    typed = """AND NOT EXISTS (SELECT 1 FROM task_waits WHERE task_id=NEW.id
                    AND scope='park' AND kind='event' AND state='open'{})""" if record_switch.mode('waits') == 'on' else ''
    # A card enters scheduled on the wait schedule_task opened for this very park (its event binds the wait in the
    # same transaction). Any other open wait belongs to a park that this write ends.
    entered = " AND (OLD.status='scheduled' OR (opened_event_id IS NULL AND opened_by='schedule_task'))"
    # Existing legacy rows remain readable/repairable. Only entering scheduled,
    # or clearing an existing wake, is rejected; unrelated edits stay possible.
    for operation in ("INSERT", "UPDATE OF status, next_eligible_at, body"):
        name = "insert" if operation == "INSERT" else "update"
        definitions[f"tasks_scheduled_wake_{name}"] = f"""
            CREATE TRIGGER tasks_scheduled_wake_{name}
            BEFORE {operation} ON tasks
            WHEN NEW.status = 'scheduled' AND NEW.next_eligible_at IS NULL {typed.format(entered if name == 'update' else '')}
              AND NOT EXISTS (
                WITH RECURSIVE lines(line, rest) AS (
                    SELECT '', COALESCE(NEW.body, '') || char(10)
                    UNION ALL SELECT substr(rest, 1, instr(rest, char(10))-1),
                                     substr(rest, instr(rest, char(10))+1)
                    FROM lines WHERE rest != ''
                )
                SELECT 1 FROM lines WHERE line LIKE 'unblock_when:%'
                AND trim(substr(line, 14)) LIKE 'event:%'
                AND length(trim(substr(line, 14))) > 6
                AND substr(trim(substr(line, 14)), 7) NOT GLOB '*[^A-Za-z0-9_.:-]*'
              )
            BEGIN
                SELECT RAISE(ABORT, 'scheduled needs a wake time');
            END
        """.strip()
    definitions["tasks_review_handoff_insert"] = """
        CREATE TRIGGER tasks_review_handoff_insert
        AFTER INSERT ON tasks
        WHEN NEW.status = 'review'
        BEGIN
            INSERT INTO task_events(task_id, kind, payload, created_at)
            VALUES(NEW.id, 'review_requested', json_object(
                'implementer', COALESCE(NEW.assignee, 'human:operator'),
                'reviewer', NEW.assignee, 'source', 'lifecycle_entry_repair',
                'review_exit_id', (SELECT COALESCE(max(id), 0) FROM task_status_audit
                    WHERE task_id=NEW.id AND old_status='review' AND new_status!='review')),
                CAST(strftime('%s','now') AS INTEGER));
        END
    """.strip()
    # A REVIEW run handing the card back to review (unbound-claim release, TTL reclaim) continues the same
    # episode: its review->running claim is not an exit, and that run's profile is the reviewer, never the
    # implementer, so no repair handoff is written for it (t_c2a562c9; regression from #177). The run's role says so
    # too: with ``records.reviews`` on, a run whose ``claimed`` event is gone still retries as a review. With the
    # hand-off event gone as well, the name comes from the runs that were no review (t_4dbe4616). A hand-off that
    # names nobody still is the review's own: the retry must not make a name up. Only a hand-off of this round counts
    # (t_2b287fad): it was written after the last exit from review before the round, and the round began with the last
    # entry that no review run made.
    review_claims = """SELECT c.run_id FROM task_events c WHERE c.task_id=NEW.id AND c.run_id IS NOT NULL
                         AND c.kind='claimed' AND json_valid(c.payload)
                         AND json_extract(c.payload, '$.source_status')='review'"""
    def review_run(run: str) -> str:
        return (f"({run} IN ({review_claims}) OR EXISTS (SELECT 1 FROM task_runs r WHERE r.id={run} "
                "AND r.task_id=NEW.id AND r.role='review'))")

    definitions["tasks_review_handoff"] = f"""
        CREATE TRIGGER tasks_review_handoff
        AFTER UPDATE OF status ON tasks
        WHEN NEW.status = 'review' AND OLD.status != 'review'
          AND NOT EXISTS (
            SELECT 1 FROM task_events WHERE task_id=NEW.id
            AND kind='review_requested'
            AND json_valid(payload)
            AND (length(json_extract(payload, '$.implementer')) > 0
                 AND COALESCE(json_extract(payload, '$.review_exit_id'), 0) =
                (SELECT COALESCE(max(id), 0) FROM task_status_audit
                 WHERE task_id=NEW.id AND old_status='review' AND new_status!='review')
              OR {review_run('OLD.current_run_id')}
                 AND COALESCE(json_extract(payload, '$.review_exit_id'), 0) >=
                (SELECT COALESCE(max(id), 0) FROM task_status_audit
                 WHERE task_id=NEW.id AND old_status='review' AND new_status!='review' AND id <
                    (SELECT max(a.id) FROM task_status_audit a WHERE a.task_id=NEW.id AND a.new_status='review'
                     AND a.old_status!='review' AND {review_run('a.old_run_id')} IS NOT 1)))
          )
        BEGIN
            INSERT INTO task_events(task_id, kind, payload, created_at)
            VALUES(NEW.id, 'review_requested', json_object(
                'implementer', COALESCE(
                    (SELECT profile FROM task_runs WHERE task_id=NEW.id AND length(profile)>0
                     AND role IS NOT 'review'
                     AND id NOT IN ({review_claims})
                     AND (id=OLD.current_run_id OR outcome IN ('completed','review_requested'))
                     ORDER BY id IS OLD.current_run_id DESC, id DESC LIMIT 1),
                    CASE WHEN OLD.current_run_id IS NULL
                          AND OLD.assignee != 'human' AND OLD.assignee NOT LIKE 'human:%'
                         THEN OLD.assignee END, 'human:operator'),
                'reviewer', NEW.assignee, 'source', 'lifecycle_entry_repair',
                'review_exit_id', (SELECT COALESCE(max(id), 0) FROM task_status_audit
                    WHERE task_id=NEW.id AND old_status='review' AND new_status!='review')),
                CAST(strftime('%s','now') AS INTEGER));
        END
    """.strip()
    for operation in ("INSERT", "UPDATE OF status, assignee"):
        name = "insert" if operation == "INSERT" else "update"
        definitions[f"tasks_human_ready_{name}"] = f"""
            CREATE TRIGGER tasks_human_ready_{name}
            AFTER {operation} ON tasks
            WHEN NEW.status = 'ready'
              AND (NEW.assignee = 'human' OR NEW.assignee LIKE 'human:%')
            BEGIN
                UPDATE tasks SET status='todo' WHERE id=NEW.id;
                INSERT INTO task_events(task_id,kind,payload,created_at)
                SELECT NEW.id, 'needs_operator',
                    json_object('assignee',NEW.assignee,'source','lifecycle_entry_repair'),
                    CAST(strftime('%s','now') AS INTEGER)
                WHERE NOT EXISTS (SELECT 1 FROM task_events
                    WHERE task_id=NEW.id AND kind='needs_operator');
            END
        """.strip()
    return definitions
