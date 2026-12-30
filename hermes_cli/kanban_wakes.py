"""One row per wake a conversation is owed: ``owed_wakes`` (ontology D3; ``records.owed_wakes``).

Unique on card, cause event and recipient: a second path that sees the same event finds the row. Every state change
is a compare-and-set on ``gen``; False means another path moved it first.
A failed read raises ``sqlite3.Error``: the caller keeps its cursor and the wake.
"""
from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Optional

_log = logging.getLogger(__name__)

OPEN_STATES = ("owed", "deferred", "claimed")
SETTLED_STATES = ("delivered", "handled", "dropped", "dead")


@dataclass(frozen=True)
class OwedWake:
    id: str
    task_id: str
    cause_event_id: int
    recipient: str
    trigger: str
    state: str
    reason: Optional[str]
    not_before: Optional[int]
    attempts: int
    holder: Optional[str]
    holder_boot_id: Optional[str]
    claim_expires: Optional[int]
    delegation_id: Optional[str]
    outcome: Optional[str]
    detail: Optional[str]
    gen: int
    created_at: int
    updated_at: int


def _json(detail: Any) -> Optional[str]:
    return None if detail is None else json.dumps(detail, ensure_ascii=False)


def owe(conn: sqlite3.Connection, *, task_id: str, cause_event_id: int, recipient: str, trigger: str,
        detail: Any = None) -> tuple[str, bool]:
    """``(id, created)``; ``created`` False: another path already owes it."""
    now = int(time.time())
    created = conn.execute(
        "INSERT INTO owed_wakes (id, task_id, cause_event_id, recipient, trigger, state, detail, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, 'owed', ?, ?, ?) "
        "ON CONFLICT (task_id, cause_event_id, recipient) DO NOTHING",
        ("ow_" + secrets.token_hex(6), task_id, cause_event_id, recipient, trigger, _json(detail), now, now),
    ).rowcount == 1
    row = conn.execute("SELECT id FROM owed_wakes WHERE task_id = ? AND cause_event_id = ? AND recipient = ?",
                       (task_id, cause_event_id, recipient)).fetchone()
    return row[0], created


def _cas(conn: sqlite3.Connection, wake_id: str, expected_gen: int, sets: str, args: tuple, where: str,
         where_args: tuple = ()) -> bool:
    return conn.execute(f"UPDATE owed_wakes SET {sets}, gen = gen + 1, updated_at = ? WHERE id = ? AND gen = ? "
                        f"AND {where}", (*args, int(time.time()), wake_id, expected_gen, *where_args)).rowcount == 1


def claim(conn: sqlite3.Connection, wake_id: str, *, holder: str, boot_id: str, expected_gen: int,
          lease_s: int) -> bool:
    """Take an owed wake, a deferred one that is due, or a claim whose lease ran out. Each claim is one attempt."""
    now = int(time.time())
    return _cas(conn, wake_id, expected_gen,
                "state = 'claimed', holder = ?, holder_boot_id = ?, claim_expires = ?, attempts = attempts + 1",
                (holder, boot_id, now + int(lease_s)),
                "(state = 'owed' OR (state = 'deferred' AND COALESCE(not_before, 0) <= ?) "
                "OR (state = 'claimed' AND claim_expires <= ?))", (now, now))


def defer(conn: sqlite3.Connection, wake_id: str, *, expected_gen: int, not_before: int, reason: str) -> bool:
    return _cas(conn, wake_id, expected_gen, "state = 'deferred', not_before = ?, reason = ?, holder = NULL, "
                "holder_boot_id = NULL, claim_expires = NULL", (int(not_before), reason),
                "state IN ('owed','deferred','claimed')")


def settle(conn: sqlite3.Connection, wake_id: str, *, expected_gen: int, state: str, outcome: str,
           detail: Any = None) -> bool:
    """A delivered wake may still become ``handled``, ``dropped`` or ``dead``; those three are final."""
    if state not in SETTLED_STATES:
        raise ValueError(f"a wake settles as one of {', '.join(SETTLED_STATES)} (got {state!r})")
    return _cas(conn, wake_id, expected_gen, "state = ?, outcome = ?, detail = COALESCE(?, detail), "
                "claim_expires = NULL", (state, outcome, _json(detail)),
                "state NOT IN ('handled','dropped','dead')")


def open_for(conn: sqlite3.Connection, *, recipient: Optional[str] = None,
             task_id: Optional[str] = None) -> list[OwedWake]:
    """Oldest first."""
    given = {k: v for k, v in (("recipient", recipient), ("task_id", task_id)) if v is not None}
    sql = "SELECT * FROM owed_wakes WHERE state IN ('owed','deferred','claimed')"
    sql += "".join(f" AND {k} = ?" for k in given) + " ORDER BY created_at, rowid"
    return [OwedWake(**dict(row)) for row in conn.execute(sql, tuple(given.values()))]


def attempts(conn: sqlite3.Connection, *, task_id: str, trigger: str) -> int:
    return int(conn.execute("SELECT COALESCE(SUM(attempts), 0) FROM owed_wakes WHERE task_id = ? AND trigger = ?",
                     (task_id, trigger)).fetchone()[0])


def _pending_rows(profile):
    from hermes_cli import kanban_db as kb, kanban_db_connect as db

    result = []
    for meta in kb.enumerating_each(kb.sweep_boards()):
        if not kb.kanban_db_path(meta["slug"]).exists():
            continue
        with db.connect_closing(board=meta["slug"], readonly=True) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='owed_wakes'").fetchone():
                continue
            for detail, in conn.execute(
                "SELECT detail FROM owed_wakes WHERE state IN ('deferred','claimed') AND detail IS NOT NULL"
            ):
                data = json.loads(detail)
                if isinstance(data, dict) and data.get("gateway_profile") == profile and "pending" in data:
                    result.append(data["pending"])
    return result


def gateway_op(action, board=None, **args):
    """Run the same transaction on the authoritative board for local and away gateways."""
    from hermes_cli import kanban_coordinator as coordinator, kanban_db as kb, kanban_db_connect as db
    from gateway import kanban_wake_defer as pending

    pointer = coordinator.away()
    if pointer is not None:
        return coordinator.at_home("gateway-wakes", pointer, board=board, action=action, **args)
    if action == 'boom_home':
        with db.connect_closing(board=board, readonly=True) as conn:
            return _boom_recipient(conn, args['task_id'], args)
    if action == "boom_read":
        if board and board != kb.DEFAULT_BOARD and kb.board_archived(board, kb.read_board_metadata(board)):
            return None  # explicit tombstone only; transient read errors must propagate
        with db.connect_closing(board=board, readonly=True) as conn:
            return _boom_read(conn, **args)
    if action == "scan":
        from gateway import kanban_owner_wake as owner
        state = owner.WakeState(owner.state_path(), snapshot=args["snapshot"])
        state.row_failures = args["failures"]
        owner.scan(state, args["now"], owner.default_pr_health() if args["health"] else None)
        return dict(json.loads(state._serialize()), row_failures=state.row_failures)
    if action == "pending":
        return _pending_rows(args["profile"])
    if action == "card":
        from hermes_cli import kanban_db_notify
        with db.connect_closing(board=board, readonly=True) as conn:
            task_id = args["task_id"]
            row = conn.execute("SELECT session_id, body, title, status, assignee, home_conversation_id "
                               "FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return None
            home = kanban_db_notify.inherited_home(conn, task_id) if kanban_db_notify.homes_mode() == "on" else {}
            return {**dict(row), "subs": kanban_db_notify.list_notify_subs(conn, task_id), **home}
    with kb.pin_first_board_resolution(), db.connect_closing(board=board or None) as conn, kb.write_txn(conn):
        if action == "boom_write":
            return _boom_write(conn, **args)
        if action == "evaluate":
            return pending.evaluate(conn, args["row"])
        if action == "identity":
            return _import_identity(conn, args["row"])
        if action == "import":
            return _import_pending(conn, **args)
        if action == "defer":
            return _save_pending(conn, **args)
        if action == "owner":
            for event_id, kind in args["events"]:
                owe(conn, task_id=args["task_id"], cause_event_id=event_id,
                    recipient=args["recipient"], trigger=kind)
        if action in ("owner", "take"):
            return _take(conn, action, **args)
        if action == "release":
            for wid, gen, _ in args["refs"]:
                _cas(conn, wid, gen, "state='owed', holder=NULL, holder_boot_id=NULL, claim_expires=NULL, "
                     "attempts=attempts-?", (int(args.get("unattempted", False)),), "state='claimed'")
            return
        if action == "finish":
            for wid, gen, _ in args["refs"]:
                settle(conn, wid, expected_gen=gen, state=args["state"], outcome=args["state"])
            return
        raise ValueError(action)


def _same_deferral(row, generation):
    pending = json.loads(row.detail or "{}").get("pending", {})
    return any(wid == row.id and gen == generation for wid, gen, _ in pending.get("wake_refs", ()))


def _take(conn, action, *, task_id, boot_id, recipient=None, events=(), refs=()):
    # Never split a coalesced payload between two deliveries. A live lease holds the batch.
    ids = {i for i, _ in events}
    wanted = {wid: gen for wid, gen, _ in refs}
    rows = [r for r in open_for(conn, task_id=task_id, recipient=recipient)
            if r.holder != "boomerang"
            if (r.id in wanted if action == "take" else
                r.cause_event_id in ids and (r.state != "deferred" or r.reason == "owner-only"))]
    if action == "take":
        for row in rows:
            # An expired claim can succeed the mirrored deferral, but not a different payload.
            if row.state == "deferred" and row.gen == wanted[row.id]:
                continue
            if row.state == "claimed" and _same_deferral(row, wanted[row.id]):
                continue
            return {}
    now = int(time.time())
    if any((r.state == "claimed" and (r.claim_expires is None or r.claim_expires > now)) or
           (r.state == "deferred" and (r.not_before or 0) > now) for r in rows):
        return None
    held = {}
    for row in rows:
        if not claim(conn, row.id, holder="owner_wake" if action == "owner" else "notifier",
                     boot_id=boot_id, expected_gen=row.gen, lease_s=300):
            raise RuntimeError("wake claim changed")  # roll back the batch
        held[str(row.cause_event_id)] = [row.id, row.gen + 1, row.attempts + 1]
    return held


def _save_pending(conn, *, row, profile, refs):
    # first_seen is the first eligible gate check, not the ceiling: a clear gate fires immediately.
    for wid, gen, _ in refs:
        if not defer(conn, wid, expected_gen=gen, not_before=int(row["first_seen"]), reason=row["reason"]):
            raise RuntimeError("wake generation changed before defer")
    detail = _json({"gateway_profile": profile, "pending": row})
    for wid, gen, _ in row["wake_refs"]:
        conn.execute("UPDATE owed_wakes SET detail=? WHERE id=? AND gen=? AND state='deferred'", (detail, wid, gen))


def _import_identity(conn, row):
    task = row["task_id"]
    found = conn.execute("SELECT conversation_id FROM kanban_notify_subs WHERE task_id=? AND platform=? "
                         "AND chat_id=? AND thread_id=?", (task, row["platform"], row["chat_id"], row["thread_id"])).fetchone()
    home = conn.execute("SELECT home_conversation_id FROM tasks WHERE id=?", (task,)).fetchone()
    return (found and found[0], home and home[0])


def import_pending(row, profile):
    # The conversation store belongs to the gateway, not the board coordinator.
    from hermes_cli import conversations, kanban_db_notify

    row = row.copy()  # publish only after commit
    sub = row["sub"] = dict(row["sub"])
    found, home = gateway_op("identity", row["board"], row=row)
    cid = sub.get("conversation_id") or found
    if not cid and row.get("session_key"):
        cid = conversations.of_key(row["session_key"], profile=row.get("sub_profile") or profile)
    if not cid:
        cid = kanban_db_notify._sub_conversation(sub, conversations.live(), home)
    if not cid:
        return row  # no unambiguous recipient: retain the legacy route rather than lose the turn
    chat = conversations.get(cid)
    if chat and chat.state == "live":
        cid = chat.conversation_id
        row["session_key"] = sub["_wake_key"] = chat.session_key
    sub["conversation_id"] = cid
    return gateway_op("import", row["board"], row=row, profile=profile)


def _import_pending(conn, *, row, profile):
    task = row["task_id"]
    cid = row["sub"]["conversation_id"]
    row.pop("has_legacy_wake", None)
    marks = ",".join("?" for _ in row["kinds"])
    event = conn.execute(f"SELECT id, kind FROM task_events WHERE task_id=? AND id<=? AND kind IN ({marks}) "
                         "ORDER BY id DESC LIMIT 1", (task, row["cursor"], *row["kinds"])).fetchone()
    cause, kind = event or (row["cursor"], row["kinds"][0])
    wid, _ = owe(conn, task_id=task, cause_event_id=cause, trigger=kind, recipient=cid)
    gen, state, attempts = conn.execute("SELECT gen,state,attempts FROM owed_wakes WHERE id=?", (wid,)).fetchone()
    row["wake_refs"] = [[wid, gen + int(state == "owed"), attempts]]
    if state == "owed":
        _save_pending(conn, row=row, profile=profile, refs=[[wid, gen, attempts]])
    return row


def _boom_read(conn, *, profile, event=None, events=None):
    if events is not None:   # the comparison of shadow: one detail or None for each event asked for
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='boomerang_shadow'").fetchone():
            return [None] * len(events)
        rows = [conn.execute('SELECT detail FROM boomerang_shadow WHERE profile=? AND task=? AND event=?',
                             (profile, *key)).fetchone() for key in events]
        return [json.loads(row[0]) if row else None for row in rows]
    # Read only the hot set on a tick. Closed claims are fetched by event, never by archive scan.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='boomerang_imports'").fetchone():
        return None
    marker = conn.execute("SELECT boards FROM boomerang_imports WHERE profile=?", (profile,)).fetchone()
    if not marker:
        return None
    # A closed claim can be recorded beside a delivery that somebody else settled: by event, the holder is not asked.
    where = ("json_extract(detail,'$.handbacks') IS NOT NULL AND task_id=? AND cause_event_id=?" if event else
             "holder='boomerang' AND state IN ('claimed','deferred','delivered','dead')")
    rows = conn.execute("SELECT id,gen,attempts,detail FROM owed_wakes WHERE "
                        + where + " AND json_extract(detail,'$.gateway_profile')=?", (*(event or ()), profile))
    return [json.loads(marker[0] or '[]') if marker else [], [[wid, gen, n, json.loads(detail)] for wid, gen, n, detail in rows]]


def _boom_recipient(conn, task, entry):
    home = conn.execute("SELECT home_conversation_id FROM tasks WHERE id=?", (task,)).fetchone()
    if home and home[0]:
        return home[0]
    route = entry.get('route') or {}
    sub = conn.execute("SELECT conversation_id FROM kanban_notify_subs WHERE task_id=? AND platform=? "
                       "AND chat_id=? AND thread_id=?", (task, route.get('platform'), route.get('chat_id'),
                                                        route.get('thread_id') or '')).fetchone()
    return sub and sub[0]


def _boom_write(conn, *, profile, boot, changes, importing=False, boards=None, shadow=False):
    if shadow:
        # A comparison must never acquire a lease or fence a notifier/owner claim.
        conn.execute('CREATE TABLE IF NOT EXISTS boomerang_shadow (profile TEXT, task TEXT, event INTEGER, '
                     'detail TEXT, PRIMARY KEY(profile, task, event))')
        conn.executemany('INSERT OR REPLACE INTO boomerang_shadow VALUES (?,?,?,?)',
                         [(profile, task, event, _json(detail)) for task, event, _, detail in changes])
        return
    # Per board, the marker and the last imported delegation commit together. A partially
    # completed multi-board import resumes at the first unmarked board, before dispatch.
    conn.execute("CREATE TABLE IF NOT EXISTS boomerang_imports (profile TEXT PRIMARY KEY, boards TEXT, counts TEXT)")
    if importing and conn.execute("SELECT 1 FROM boomerang_imports WHERE profile=?", (profile,)).fetchone():
        return
    counts = dict(open=0, handbacks=0, dead_letters=0)
    for task, event, ref, detail in changes:
        claim_data = detail.get('claim') or {}
        pending, dead = detail['handbacks'], detail['dead_letters']
        sample = claim_data or next(iter(pending.values() or dead.values()), {})
        phase = claim_data.get('state', 'terminal')
        status = ('deferred' if phase == 'deferred' else 'claimed' if phase != 'terminal' else
                  'delivered' if pending else 'dead' if dead else 'handled')
        counts['open'] += phase != 'terminal'
        counts['handbacks'] += len(pending)
        counts['dead_letters'] += len(dead)
        if ref:
            wid, gen = ref
        else:
            held = detail.pop('held', None)
            if held:
                wid, gen, _ = held
                if not conn.execute("SELECT 1 FROM owed_wakes WHERE id=? AND gen=? AND task_id=? AND "
                                    "cause_event_id=? AND holder_boot_id=? AND state='claimed' "
                                    "AND holder IN ('owner_wake','notifier')", (wid, gen, task, event, boot)).fetchone():
                    raise RuntimeError('wake handoff lost')
            else:
                cid = _boom_recipient(conn, task, sample)
                if not cid and pending:
                    cid = _boom_recipient(conn, task, next(iter(pending.values())))
                if not cid:
                    # An operator's card has no conversation, and its subscription ends with it. The claim is owned
                    # by its card and event all the same; the gateway finds the chat by the route at delivery.
                    cid = 'unlisted:' + profile
                wid, _ = owe(conn, task_id=task, cause_event_id=event, recipient=cid,
                             trigger=sample.get('kind') or 'boomerang')
                gen, state, holder, owner, old = conn.execute(
                    'SELECT gen,state,holder,holder_boot_id,detail FROM owed_wakes WHERE id=?', (wid,)).fetchone()
                if importing and status == 'handled' and state in SETTLED_STATES:
                    # History cannot reopen or replace a settled delivery. Its outcome is kept for who asks by event.
                    conn.execute("UPDATE owed_wakes SET detail=? WHERE id=? AND detail IS NULL",
                                 (_json({**detail, 'gateway_profile': profile}), wid))
                    continue
                mine = holder != 'boomerang' or json.loads(old or '{}').get('gateway_profile') == profile
                # Until the import the files own what they hold: a receipt that shadow, or an earlier claim of the
                # notifier or the owner's scan, left for the same event does not end a helper that still runs.
                if not (state == 'owed' or (state == 'claimed' and owner == boot and holder in ('owner_wake','notifier'))
                        or (importing and mine)):
                    if not importing:
                        raise RuntimeError(f'boomerang wake already owned: {wid}')
                    _log.warning('kanban boomerang-wake: %s/%s is owned by another gateway (%s), not imported',
                                 task, event, wid)
                    continue
        detail['gateway_profile'] = profile
        # A notifier/owner handoff is still attempt one. Only a fresh child increments it.
        attempt = detail.pop('attempts')
        due = int(sample['claimed_at']) if status == 'deferred' else None
        # Only reconcile may recover a helper, including while it waits for load.
        # A normal lease timeout would allow another watcher to deliver over it.
        if not _cas(conn, wid, gen,
                    "holder='boomerang', holder_boot_id=?, state=?, attempts=max(attempts,?), "
                    "claim_expires=?, not_before=?, delegation_id=?, outcome=?, detail=?",
                    (boot, status, attempt, 9223372036854775807 if status == 'claimed' else None,
                     due, sample.get('delegation_id'), sample.get('outcome'), _json(detail)), '1'):
            raise RuntimeError('stale boomerang generation')
    conn.execute("INSERT INTO boomerang_imports VALUES (?,?,?) ON CONFLICT(profile) DO UPDATE "
                 "SET boards=excluded.boards WHERE excluded.boards IS NOT NULL",
                 (profile, _json(boards), _json(counts)))