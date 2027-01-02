"""One row per wake a conversation is owed: ``owed_wakes`` (ontology D3; ``records.owed_wakes``).

Unique on card, cause event and recipient: a second path that sees the same event finds the row. Every state change
is a compare-and-set on ``gen``; False means another path moved it first.
A failed read raises ``sqlite3.Error``: the caller keeps its cursor and the wake.

Last, the grant and the one answer of the helper that reads a wake on a pool host, as rows of its card
(``hermes_cli.kanban_helper_record`` is their one caller, and says what they mean).
"""
from __future__ import annotations

import hmac
import json
import logging
import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

_log = logging.getLogger(__name__)

OPEN_STATES = ("owed", "deferred", "claimed")
SETTLED_STATES = ("delivered", "handled", "dropped", "dead")
#: Outcome of a delivered wake of the notifier that went to the card's home instead of the subscriber: the claim is an
#: owner's, the turn is the notifier's.
MOVED = "moved_to_home"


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


def reopen_unstarted(conn: sqlite3.Connection, *, task_id: str, recipient: Optional[str],
                     event_ids: Iterable[int]) -> None:
    """A helper took the recipient's own row and never started: the wake is owed still. Its claim stays in ``detail``,
    so no second helper starts. Only for events that the caller is about to deliver."""
    conn.executemany("UPDATE owed_wakes SET state='owed', gen=gen+1, holder=NULL, holder_boot_id=NULL, outcome=NULL, "
                     "updated_at=? WHERE task_id=? AND cause_event_id=? AND recipient=? AND state='handled' "
                     "AND holder='boomerang' AND outcome='dispatch_failed'",
                     [(int(time.time()), task_id, event_id, recipient) for event_id in event_ids])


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
    """``rows``: the deferred payloads of *profile*. ``unread``: the boards that could not be asked; they cost the
    others nothing, and the caller asks again."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as db
    from hermes_cli.kanban_board_ref import swept

    rows, unread = [], []
    for ref in swept(kb.sweep_boards()):
        try:
            if not ref.db_path.exists():
                continue
            with db.connect_closing(board=ref, readonly=True) as conn:
                if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='owed_wakes'").fetchone():
                    continue
                details = conn.execute("SELECT id, detail FROM owed_wakes WHERE state IN ('deferred','claimed') "
                                       "AND detail IS NOT NULL").fetchall()
        except (OSError, sqlite3.Error, ValueError) as exc:
            _log.warning("kanban wakes: deferred wakes of board %s not read: %s", ref.slug, exc)
            unread.append(str(ref.slug))
            continue
        for wid, detail in details:
            try:
                data = json.loads(detail)
            except ValueError as exc:
                _log.warning("kanban wakes: payload of %s on board %s cannot be read: %s", wid, ref.slug, exc)
                continue
            if isinstance(data, dict) and data.get("gateway_profile") == profile and "pending" in data:
                rows.append(data["pending"])
    return {"rows": rows, "unread": unread}


def _board_gone(board):
    """The board was archived or deleted. A board that only cannot be read is not gone."""
    from hermes_cli import kanban_db as kb

    if not board or board == kb.DEFAULT_BOARD:
        return False
    home = kb.board_dir(board)
    if not home.exists():
        return home.parent.exists()
    return kb.board_archived(board, kb.read_board_metadata(board))


def _board_slug(board):
    """The name the board has now, or None when it is gone. A renamed board answers to its old names too."""
    from hermes_cli import kanban_db as kb

    return None if _board_gone(board) else kb.resolve_board_alias(board or kb.DEFAULT_BOARD)


def local_owner_checkpoint(profile, snapshot, *, seed=False):
    """A scanner's profile-wide cursor belongs here, never on a remote board."""
    from hermes_cli import kanban_coordinator as coordinator, kanban_db as kb, kanban_db_connect as db

    if coordinator.away() is not None:
        return False, None
    with kb.pin_first_board_resolution(), db.connect_closing(board="default") as conn, kb.write_txn(conn):
        return True, _checkpoint(conn, profile, "owner", snapshot, seed=seed)


def _card(conn, task_id):
    from hermes_cli import kanban_db_notify

    row = conn.execute("SELECT session_id, body, title, status, assignee, home_conversation_id "
                       "FROM tasks WHERE id = ?", (task_id,)).fetchone()
    if row is None:
        return None
    home = kanban_db_notify.inherited_home(conn, task_id) if kanban_db_notify.homes_mode() == "on" else {}
    return {**dict(row), "subs": kanban_db_notify.list_notify_subs(conn, task_id), **home}


def _delivered(conn, task_id):
    """The ids of the card's events that a delivered wake carried, to any chat."""
    return [row[0] for row in conn.execute(
        "SELECT DISTINCT cause_event_id FROM owed_wakes WHERE task_id = ? AND state = 'delivered'", (task_id,))]


_CARD_READS = {"card": _card, "delivered": _delivered}


def gateway_op(action, board=None, **args):
    """Run the same transaction on the authoritative board for local and away gateways."""
    from hermes_cli import kanban_coordinator as coordinator, kanban_db as kb, kanban_db_connect as db

    pointer = coordinator.away()
    if pointer is not None:
        return coordinator.at_home("gateway-wakes", pointer, board=board, action=action, **args)
    if action == 'boom_home':
        with db.connect_closing(board=board, readonly=True) as conn:
            return _boom_recipient(conn, args['task_id'], args)
    if action == "boom_read":
        if _board_gone(board):
            return None  # transient read errors must propagate
        with db.connect_closing(board=board, readonly=True) as conn:
            found = _boom_read(conn, **args)
        if found is None or args.get("closed") is not None or args.get("events") is not None:
            return found
        return [*found, kb.resolve_board_alias(board or kb.DEFAULT_BOARD)]   # its name now: a renamed board has two
    if action in ("gone", "slug"):
        slug = _board_slug(board)
        return slug is None if action == "gone" else slug
    if action == "pending":
        return _pending_rows(args["profile"])
    if action in _CARD_READS:
        with db.connect_closing(board=board, readonly=True) as conn:
            return _CARD_READS[action](conn, args["task_id"])
    with kb.pin_first_board_resolution(), db.connect_closing(board=board or None) as conn, kb.write_txn(conn):
        if action == "boom_write":
            return _boom_write(conn, **args)
        if action == "identity":
            return _import_identity(conn, args["row"])
        if action == "import":
            return _import_pending(conn, **args)
        if action == "defer":
            return _save_pending(conn, **args)
        if action == "owner":
            if (checkpoint := args.pop("checkpoint", None)) and kb.board_for_conn(conn) == kb.DEFAULT_BOARD:
                try:
                    _checkpoint(conn, checkpoint[0], "owner", checkpoint[1])
                except sqlite3.Error:
                    _log.warning("owner checkpoint unavailable during claim", exc_info=True)
            for event_id, kind in args["events"]:
                owe(conn, task_id=args["task_id"], cause_event_id=event_id,
                    recipient=args["recipient"], trigger=kind)
            reopen_unstarted(conn, task_id=args["task_id"], recipient=args["recipient"],
                             event_ids=[event_id for event_id, _ in args["events"]])
        if action in ("owner", "take"):
            return _take(conn, action, **args)
        if action == "release":
            for wid, gen, _ in args["refs"]:
                _cas(conn, wid, gen, "state='owed', holder=NULL, holder_boot_id=NULL, claim_expires=NULL, "
                     "attempts=attempts-?", (int(args.get("unattempted", False)),), "state='claimed'")
            return
        if action == "finish":
            for wid, gen, _ in args["refs"]:
                settle(conn, wid, expected_gen=gen, state=args["state"],
                       outcome=args.get("outcome", args["state"]))
            return
        raise ValueError(action)


def _same_deferral(row, generation):
    pending = json.loads(row.detail or "{}").get("pending", {})
    return any(wid == row.id and gen == generation for wid, gen, _ in pending.get("wake_refs", ()))


def _take(conn, action, *, task_id, boot_id, recipient=None, events=(), refs=(), protected=(), red=()):
    # The notifier took the protected ones for an echo and admitted no turn: they are the owner's still. Its wake for a
    # red one did not say that the PR cannot land; the owner's own turn, once delivered, does.
    for event_id, settled in [*((i, "state='dropped'") for i in protected),
                              *((i, f"state='delivered' AND (holder='notifier' OR outcome='{MOVED}')") for i in red)]:
        conn.execute("UPDATE owed_wakes SET state='owed', gen=gen+1, holder=NULL, holder_boot_id=NULL, "
                     "claim_expires=NULL, outcome=NULL WHERE task_id=? AND cause_event_id=? AND recipient=? "
                     f"AND {settled}", (task_id, event_id, recipient))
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
    # "owner-only": the owner side may claim it meanwhile (:func:`_take`), and then it is not this payload's any more.
    reason = "owner-only" if row.get("owner_may_claim") else row["reason"]
    for wid, gen, _ in refs:
        if not defer(conn, wid, expected_gen=gen, not_before=int(row["first_seen"]), reason=reason):
            raise RuntimeError("wake generation changed before defer")
    for wid, gen, _ in row.get("replaced_refs", ()):    # a later event of the card took this wake's place
        settle(conn, wid, expected_gen=gen, state="dropped", outcome="replaced")
    for wid, gen, _ in row["wake_refs"]:    # beside the claim of a helper that never started: no second one starts
        conn.execute("UPDATE owed_wakes SET detail=json_set(COALESCE(detail, '{}'), '$.gateway_profile', ?, '$.pending', "
                     "json(?)) WHERE id=? AND gen=? AND state='deferred'", (profile, _json(row), wid, gen))


def _import_identity(conn, row):
    task = row["task_id"]
    found = conn.execute("SELECT conversation_id FROM kanban_notify_subs WHERE task_id=? AND platform=? "
                         "AND chat_id=? AND thread_id=?", (task, row["platform"], row["chat_id"], row["thread_id"])).fetchone()
    home = conn.execute("SELECT home_conversation_id FROM tasks WHERE id=?", (task,)).fetchone()
    return (found and found[0], home and home[0])


#: What a payload of an older gateway may leave out of its subscription.
_NO_ADDRESS = dict.fromkeys(("thread_id", "user_id", "user_id_alt", "notifier_profile", "scope_id"))


def legacy_key(row):
    """The session key of a payload's part that came without a record. Empty when a file from before that key was kept
    has only the stored chat's: the subscription's address is what is left."""
    return row.get("legacy_session_key", "" if "_wake_key" in row["sub"] else row.get("session_key")) or ""


def other_file(row) -> Optional[Path]:
    """The file :func:`gateway_op` would open now, when it is another than the one the payload was deferred under. A
    payload without a pin is not checked, nor one whose board is on another computer: no pin of this one decides its
    file."""
    from hermes_cli import kanban_coordinator, kanban_db as kb

    pin = row.get("db_pin")
    if not pin or kanban_coordinator.away() is not None:
        return None
    with kb.pin_first_board_resolution():
        opened = kb.kanban_db_path(board=row["board"] or None).expanduser().resolve(strict=False)
    return None if kb._pin_file_agrees(opened, Path(pin)) else opened


def _refuse_other_board(row):
    from hermes_cli import kanban_db as kb

    if (opened := other_file(row)) is not None:
        raise kb.KanbanPinDivergenceError(f"deferred on {row['db_pin']}, and board {row['board']!r} now opens {opened}")


def import_pending(row, profile):
    # The conversation store belongs to the gateway, not the board coordinator.
    from hermes_cli import conversations, kanban_db_notify

    _refuse_other_board(row)    # before both calls below: each opens the board by the pin of now
    row = row.copy()  # publish only after commit
    sub = row["sub"] = dict(row["sub"])
    row["legacy_session_key"] = legacy_key(row)     # the import ends has_legacy_wake, not the need for a route
    found, home = gateway_op("identity", row["board"], row=row)
    cid = sub.get("conversation_id") or found
    if not cid:
        # The payload was deferred for an address. ``session_key`` is the card creator's: it can only tell the
        # members of that chat apart, never name another chat.
        address = {**_NO_ADDRESS, "platform": row.get("platform"), "chat_id": row.get("chat_id"), **sub}
        cid = kanban_db_notify._sub_conversation(address, conversations.live(), home)
        key = row.get("session_key")
        named = conversations.of_key(key, profile=row.get("sub_profile") or profile) if key and not cid else None
        chat = conversations.get(named) if named else None
        if chat:
            cid = kanban_db_notify._sub_conversation(address, [chat], None)
    if not cid:
        return row  # no unambiguous recipient: retain the legacy route rather than lose the turn
    chat = conversations.get(cid)
    if chat and chat.state == "live":
        cid = chat.conversation_id
        row["session_key"] = sub["_wake_key"] = chat.session_key
    sub["conversation_id"] = cid
    return gateway_op("import", row["board"], row=row, profile=profile)


def _pending_ref(wake):
    """The reference under which a payload already waits on this row, or None."""
    refs = json.loads(wake["detail"] or "{}").get("pending", {}).get("wake_refs", ())
    return next((ref for ref in refs if ref[0] == wake["id"]), None)


def _import_pending(conn, *, row, profile):
    """Give a payload that has none a receipt, or a mixed one a receipt for its unrecorded part. The payload does not
    say which events it carries. Its newest event may have been delivered since and an earlier one not, so the receipt
    is for the newest event that nobody settled; only when all are settled is there nothing left to deliver."""
    task, cid = row["task_id"], row["sub"]["conversation_id"]
    row.pop("has_legacy_wake", None)
    refs = list(row.get("wake_refs") or ())
    marks = ",".join("?" for _ in row["kinds"])
    events = conn.execute(f"SELECT id, kind FROM task_events WHERE task_id=? AND id<=? AND kind IN ({marks}) "
                          "ORDER BY id DESC", (task, row["cursor"], *row["kinds"])).fetchall()
    settled = None
    for cause, kind in events or [(row["cursor"], row["kinds"][0])]:
        wake = conn.execute("SELECT id, gen, state, attempts, detail FROM owed_wakes WHERE task_id=? AND "
                            "cause_event_id=? AND recipient=?", (task, cause, cid)).fetchone()
        if wake and wake["id"] in {ref[0] for ref in refs}:
            continue
        if wake is None or wake["state"] == "owed":
            wid, created = owe(conn, task_id=task, cause_event_id=cause, trigger=kind, recipient=cid)
            gen, attempts = conn.execute("SELECT gen, attempts FROM owed_wakes WHERE id=?", (wid,)).fetchone()
            row["wake_refs"] = refs + [[wid, gen + 1, attempts]]
            _save_pending(conn, row=row, profile=profile, refs=[[wid, gen, attempts]])
            return {**row, "_import_added": created}
        if wake["state"] in ("deferred", "claimed") and (ref := _pending_ref(wake)):
            row["wake_refs"] = refs + [ref]
            return row
        settled = settled or [wake["id"], wake["gen"], wake["attempts"]]
    row["wake_refs"] = refs or [settled]
    return row


_BOOM_HOT = "holder='boomerang' AND state IN ('claimed','deferred','delivered','dead')"


def _checkpoint(conn, profile, name, snapshot=None, *, seed=False):
    if snapshot is not None:
        conn.execute("CREATE TABLE IF NOT EXISTS wake_checkpoints (profile TEXT, name TEXT, snapshot TEXT, "
                     "PRIMARY KEY(profile, name))")
        conflict = "NOTHING" if seed else "UPDATE SET snapshot=excluded.snapshot"
        saved = conn.execute(f"INSERT INTO wake_checkpoints VALUES (?,?,?) ON CONFLICT DO {conflict}",
                             (profile, name, _json(snapshot)))
        if saved.rowcount:
            return None
    elif not conn.execute("SELECT 1 FROM sqlite_master WHERE name='wake_checkpoints'").fetchone():
        return None
    row = conn.execute("SELECT snapshot FROM wake_checkpoints WHERE profile=? AND name=?", (profile, name)).fetchone()
    return json.loads(row[0]) if row else None


def _boom_read(conn, *, profile, closed=None, events=None):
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

    def rows(where, *args):
        return [[wid, gen, n, json.loads(detail)] for wid, gen, n, detail in conn.execute(
            "SELECT id,gen,attempts,json_remove(detail,'$.pending') FROM owed_wakes WHERE " + where
            + " AND json_extract(detail,'$.gateway_profile')=?", (*args, profile))]

    if closed is not None:   # the rows of each of these events
        # A closed claim can be recorded beside a delivery that somebody else settled: the holder is not asked.
        return [rows("json_extract(detail,'$.handbacks') IS NOT NULL AND task_id=? AND cause_event_id=?", *key)
                for key in closed]
    return [json.loads(marker[0] or '[]'), rows(_BOOM_HOT), _checkpoint(conn, profile, "budgets"),
            _retired(conn, profile)]


def _retired(conn, profile):
    """The undelivered reports of deleted cards."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='retired_reports'").fetchone():
        return []
    return [json.loads(row[0]) for row in conn.execute(
        "SELECT detail FROM retired_reports WHERE json_extract(detail,'$.gateway_profile')=?", (profile,))]


def _boom_hot(conn, profile):
    """``(card, event)`` -> ``[id, gen]`` of what the rows still hold open for the helpers of *profile*."""
    return {(task, event): [wid, gen] for task, event, wid, gen in conn.execute(
        "SELECT task_id, cause_event_id, id, gen FROM owed_wakes WHERE " + _BOOM_HOT
        + " AND json_extract(detail,'$.gateway_profile')=?", (profile,))}


def _has_dead_letter(conn, wake_id):
    return conn.execute("SELECT 1 FROM owed_wakes, json_each(owed_wakes.detail, '$.dead_letters') "
                        "WHERE owed_wakes.id=? LIMIT 1", (wake_id,)).fetchone() is not None


def _boom_recipient(conn, task, entry):
    home = conn.execute("SELECT home_conversation_id FROM tasks WHERE id=?", (task,)).fetchone()
    if home and home[0]:
        return home[0]
    route = entry.get('route') or {}
    sub = conn.execute("SELECT conversation_id FROM kanban_notify_subs WHERE task_id=? AND platform=? "
                       "AND chat_id=? AND thread_id=?", (task, route.get('platform'), route.get('chat_id'),
                                                        route.get('thread_id') or '')).fetchone()
    return sub and sub[0]


def _boom_write(conn, *, profile, boot, changes, importing=False, again=False, boards=None, shadow=False, budgets=None):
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
    # "named": the files were written with the switch off, but perhaps anew after a loss. They take over the events and
    # counters they name, also on a marked board. A home with older code reads it as True and keeps a marked board.
    named = importing == "named"
    if importing and not (again or named) and conn.execute("SELECT 1 FROM boomerang_imports WHERE profile=?",
                                                           (profile,)).fetchone():
        if budgets is not None:   # older code marked the board after its claims alone
            _checkpoint(conn, profile, "budgets", budgets, seed=True)
        return
    if budgets is not None:
        if named:
            held = _checkpoint(conn, profile, "budgets") or {}
            budgets = {name: {**held.get(name, {}), **budgets.get(name, {})} for name in {*held, *budgets}}
        _checkpoint(conn, profile, "budgets", budgets)
    counts = dict(open=0, handbacks=0, dead_letters=0)
    left = _boom_hot(conn, profile) if again or named else {}
    # The files may still have the report of a deleted card as one to send: it stays retired.
    retired = {tuple(report["claim_key"].split("|")[1:]) for item in _retired(conn, profile)
               for part in ("handbacks", "dead_letters") for report in item[part].values()} if importing else ()
    for task, event, ref, detail in changes:
        if (task, str(event)) in retired:
            continue
        claim_data = detail.get('claim') or {}
        pending, dead = detail['handbacks'], detail['dead_letters']
        if named and not (pending or dead) and (task, event) in left and (
                claim_data.get('redispatched_as') or _has_dead_letter(conn, left[task, event][0])):
            # The files have only the helper before a restart, and the row is its successor's. Or they lost the text of
            # a dead letter with the mirror: nothing settles one, and the archive has its closed claim alone.
            continue
        ref = ref or left.pop((task, event), None)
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
                    # History cannot reopen or replace a settled delivery. Its outcome is kept for who asks by event;
                    # what the detail of a settled wake says of its deferral has no reader any more.
                    conn.execute("UPDATE owed_wakes SET detail=? WHERE id=? "
                                 "AND json_extract(detail,'$.handbacks') IS NULL",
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
    for wid, gen in left.values() if again else ():
        # It ended while the files were the authority, and they have pruned it since.
        detail = json.loads(conn.execute("SELECT detail FROM owed_wakes WHERE id=?", (wid,)).fetchone()[0])
        detail.update(handbacks={}, dead_letters={})
        if detail.get('claim'):
            detail['claim']['state'] = 'terminal'
        _cas(conn, wid, gen, "state='handled', claim_expires=NULL, not_before=NULL, detail=?", (_json(detail),), '1')
    conn.execute("INSERT INTO boomerang_imports VALUES (?,?,?) ON CONFLICT(profile) DO UPDATE "
                 "SET boards=excluded.boards WHERE excluded.boards IS NOT NULL",
                 (profile, _json(boards), _json(counts)))


def older_gateways():
    """``(running, older)``: the running gateways of this Hermes root on this computer, and those among them whose code
    is older than the wake rows' code of this checkout or cannot be named. Such a gateway can take a helper's deferred
    row and wake its chat a second time."""
    import subprocess

    from cron import lanes

    tree = lanes._runtime_tree()
    needed = subprocess.run(["git", "-C", str(tree), "log", "-1", "--format=%H", "--", "hermes_cli/kanban_wakes.py",
                             "gateway/kanban_wake_rows.py"], capture_output=True, text=True, encoding="utf-8",
                            check=True, timeout=lanes._GIT_TIMEOUT_S).stdout.strip()
    running = lanes.host_gateways()
    return running, [g for g in running if not lanes.code_contains_s1(g.code_sha, tree=tree, s1_sha=needed)]


def _grant_refusal(conn: sqlite3.Connection, task_id: str, event_id: int, grant_kind: str, kind: str,
                   digest: str) -> Optional[str]:
    """Why ``digest`` opens nothing for the wake on ``event_id`` now, or None. Only the newest grant of an event counts."""
    newest: dict[str, dict] = {}
    for row in conn.execute("SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN (?, ?) ORDER BY id",
                            (task_id, grant_kind, kind)):
        payload = json.loads(row["payload"] or "{}")
        if payload.get("claim_event_id") == event_id:
            newest[row["kind"]] = payload
    grant = newest.get(grant_kind)
    if grant is None or not hmac.compare_digest(str(grant["sha256"]), digest):
        return "no grant for this card and event"
    if kind in newest:
        return "its grant is spent: the event has its one answer"
    return "its grant's time is over" if time.time() > grant["expires_at"] else None


def mint_helper_grant(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, seconds: float, *,
                      board: Optional[str] = None) -> None:
    """Record the grant of the helper for the wake on ``event_id``. An event the card does not have, or one that has
    its answer (``kind``), gets none."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli.kanban_db_connect import connect_closing
    with connect_closing(board=board) as conn, _kb.write_txn(conn):
        if conn.execute("SELECT 1 FROM task_events WHERE id = ? AND task_id = ?", (event_id, task_id)).fetchone() is None:
            raise ValueError(f"event {event_id} is not one of {task_id}")
        for row in conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (task_id, kind)):
            if json.loads(row["payload"] or "{}").get("claim_event_id") == event_id:
                raise ValueError(f"event {event_id} has its helper's answer already")
        _kb._append_event(conn, task_id, grant_kind, {"claim_event_id": event_id, "sha256": digest,
                                                      "expires_at": time.time() + seconds})


def helper_grant_refusal(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, *,
                         board: Optional[str] = None) -> Optional[str]:
    """:func:`_grant_refusal` on a read of its own."""
    from hermes_cli.kanban_db_connect import connect_closing
    with connect_closing(board=board, readonly=True) as conn:
        return _grant_refusal(conn, task_id, event_id, grant_kind, kind, digest)


def write_helper_answer(task_id: str, event_id: int, grant_kind: str, kind: str, digest: str, record: dict, *,
                        board: Optional[str] = None) -> bool:
    """Append the one ``kind`` event that answers the wake on ``event_id``, which spends the grant ``digest`` names.
    False, and nothing written, when that grant opens nothing: the event has its answer, or it is another's."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli.kanban_db_connect import connect_closing
    with connect_closing(board=board) as conn, _kb.write_txn(conn):
        if _grant_refusal(conn, task_id, event_id, grant_kind, kind, digest):
            return False
        _kb._append_event(conn, task_id, kind, record)
    return True


if __name__ == "__main__":
    # Before ``records.owed_wakes`` leaves off: python -m hermes_cli.kanban_wakes
    import subprocess

    from cron.lanes import home_label
    from hermes_constants import get_default_hermes_root

    try:
        running, older = older_gateways()
    except (OSError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"not checked, keep records.owed_wakes as it is: {exc}") from exc
    for g in older:
        print(f"{home_label(g.home)} (pid {g.pid}) runs {g.code_sha or 'unknown code'}: restart it on this checkout first")
    print("keep records.owed_wakes as it is" if older else
          f"{len(running)} running gateway(s) under {get_default_hermes_root()} on this computer, "
          "each with the code of the wake rows")
    raise SystemExit(bool(older))
