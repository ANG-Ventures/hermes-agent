"""Where a card's comments go once its Linear issue has all it takes: numbered parts (t_aa79af1e).

Linear refuses the 2,001st comment on an issue. On a board with ``comment_parts: true`` the comments past our cap go to
continuation issues, sub-issues of the card's own: part 2, part 3 and so on; part 1 is the card's issue itself. This module
is the board's own side: which part a comment is in, and whether another part may be made. No request; the requests are
``kanban_linear_part_wire``.

The rows decide, not the switch. A comment's part is written in the transaction that reserves its Linear id and stays; the
switch, and the team setting that closes a parent with its last sub-issue, only decide whether a NEW part may be made
(:func:`refresh` keeps that answer in :data:`GATE`, so that every reader of the board agrees on what is pending). The
tables are made the first time a card needs a part: a board that never does has none of them.
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any, Callable, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap

PARTS, PLACED, GATE = "kanban_linear_out_parts", "kanban_linear_out_comment_part", "kanban_linear_out_part_gate"
TABLES = (PARTS, PLACED, GATE)
_SCHEMA = (
    # One row per part, part 1 too once there is a second. ``remote_id``: '' for part 1 (it has the card's). ``full``:
    # Linear took no more there. ``made``: a comment in it was read back. ``pointer``: the id of the comment in it that
    # links to the next part, '' for none, NULL while that is open.
    f"CREATE TABLE IF NOT EXISTS {PARTS} (card TEXT NOT NULL, part INTEGER NOT NULL, remote_id TEXT NOT NULL,"
    " full INTEGER NOT NULL DEFAULT 0, made INTEGER NOT NULL DEFAULT 0, pointer TEXT, PRIMARY KEY (card, part))",
    # The comments that are not in part 1.
    f"CREATE TABLE IF NOT EXISTS {PLACED} (comment TEXT PRIMARY KEY, card TEXT NOT NULL, part INTEGER NOT NULL)",
    f"CREATE INDEX IF NOT EXISTS {PLACED}_card ON {PLACED} (card, part)",
    # Why no new part may be made; '' when one may.
    f"CREATE TABLE IF NOT EXISTS {GATE} (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), closed TEXT NOT NULL)",
)
LINEAR_LIMIT = 2000   # comments on one issue (t_721ce4c3)
OFF = "comment_parts is off"
UNASKED = "no card needed one when this sync began; the next one makes it"
POINTER_ROOM = 10   # free places a full part must still have for the comment that links to the next one


def exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (GATE,)).fetchone() is not None


def home(card: str, part: int) -> str:
    """The name of a part's record below the board's namespace; part 1 is the card's own."""
    return card if part == 1 else f"{card}/part-{part}"


def part_of(conn: sqlite3.Connection, key: str) -> int:
    """The part comment ``key`` is in, or, with no Linear id yet, 1."""
    row = conn.execute(f"SELECT part FROM {PLACED} WHERE comment = ?", (key,)).fetchone() if exists(conn) else None
    return int(row[0]) if row else 1


def remote_id(conn: sqlite3.Connection, card: str, part: int) -> str:
    return str(conn.execute(f"SELECT remote_id FROM {PARTS} WHERE card = ? AND part = ?", (card, part)).fetchone()[0])


def card_of_issue(conn: sqlite3.Connection, issue_id: str) -> Optional[tuple[str, int]]:
    """``(card, part)`` of the part whose issue is ``issue_id``; None for every other issue."""
    if not exists(conn):
        return None
    row = conn.execute(f"SELECT card, part FROM {PARTS} WHERE remote_id = ?",
                       (str(uuid.UUID(issue_id, version=5)),)).fetchone()
    return (str(row[0]), int(row[1])) if row else None


def closed(conn: sqlite3.Connection) -> str:
    """Why no new part may be made now, '' when one may."""
    row = conn.execute(f"SELECT closed FROM {GATE}").fetchone() if exists(conn) else None
    return str(row[0]) if row else OFF


def _last(conn: sqlite3.Connection, card: str) -> tuple[int, bool, bool]:
    """``(part, full, made)`` of the card's last part."""
    row = conn.execute(f"SELECT part, full, made FROM {PARTS} WHERE card = ? ORDER BY part DESC LIMIT 1",
                       (card,)).fetchone() if exists(conn) else None
    return (int(row[0]), bool(row[1]), bool(row[2])) if row else (1, False, True)


def last_part(conn: sqlite3.Connection, card: str) -> int:
    return _last(conn, card)[0]


def is_made(conn: sqlite3.Connection, card: str, part: int) -> bool:
    """This enrolment saw a comment of ours in that part: it is not made again, whatever a read says now."""
    row = conn.execute(f"SELECT made FROM {PARTS} WHERE card = ? AND part = ?", (card, part)).fetchone()
    return bool(row and row[0])


def mapped(conn: sqlite3.Connection, card: str, part: int) -> int:
    """How many comments of ``card`` have a Linear id in ``part``, in Linear already or not."""
    if not exists(conn):
        return cap.linear_mapped_comments(conn, card)
    if part > 1:
        return conn.execute(f"SELECT COUNT(*) FROM {PLACED} WHERE card = ? AND part = ?", (card, part)).fetchone()[0]
    return cap.linear_mapped_comments(conn, card, f" AND key NOT IN (SELECT comment FROM {PLACED})")


def excess(conn: sqlite3.Connection, card: str, part: int, most: int) -> int:
    """How many comments that have an id in ``part`` but are not in Linear may not be put there."""
    if exists(conn):
        row = conn.execute(f"SELECT full, made FROM {PARTS} WHERE card = ? AND part = ?", (card, part)).fetchone()
        if row and (row[0] or (not row[1] and closed(conn))):   # Linear takes no more, or it is not there and may not be
            return mapped(conn, card, part)
    return mapped(conn, card, part) - most


def place(conn: sqlite3.Connection, card: str, most: int) -> Optional[int]:
    """The part the card's next comment goes to; None: it stays on the board."""
    part, full, made = _last(conn, card)
    gate = closed(conn)
    if not made and gate:
        return None
    if not full and mapped(conn, card, part) < most:
        return part
    return None if gate else part + 1


def past_cap(conn: sqlite3.Connection, most: int, card: Optional[str] = None) -> dict[str, set[str]]:
    """``kanban_db_capture.linear_comments_past_cap`` less the cards whose next comment has a part to go to."""
    if not exists(conn):
        return cap.linear_comments_past_cap(conn, most, card)
    ended = {r[0] for r in conn.execute(f"SELECT card FROM {PARTS} WHERE full = 1 OR made = 0")}
    past = cap.linear_comments_past_cap(conn, most, card, ended if card is None else ended & {card})
    return {tid: keys for tid, keys in past.items() if place(conn, tid, most) is None}


def _needed(conn: sqlite3.Connection, most: int) -> bool:
    """Does an included card have more comments to send than its last part has places for?"""
    cards = cap.linear_cards_over(conn, most)
    if exists(conn):
        cards |= {r[0] for r in conn.execute(f"SELECT card FROM {PARTS}")}
    for card in cards:
        if not cap.linear_card_included(conn, card):
            continue
        part, full, made = _last(conn, card)
        held = mapped(conn, card, part)
        if not made and held:
            return True
        if len(cap.linear_unmapped_comments(conn, card)[1]) > (0 if full or not made else max(0, most - held)):
            return True
    return False


def _set_gate(conn: sqlite3.Connection, why: str) -> None:
    from hermes_cli.kanban_linear_checkpoint import guard_parts
    with kb.write_txn(conn):
        for sql in _SCHEMA:
            conn.execute(sql)
        guard_parts(conn)
        conn.execute(f"INSERT INTO {GATE} (singleton, closed) VALUES (1, ?) "
                     "ON CONFLICT (singleton) DO UPDATE SET closed = excluded.closed", (why,))


def refresh(conn: sqlite3.Connection, transport: Any, most: int) -> None:
    """Bring :data:`GATE` up to date before anything decides what is pending. The team is only asked in a run in which a
    card needs a part, and the gate is only open in such a run. Caller has no open transaction."""
    on = bool(getattr(transport, "comment_parts", False))
    if not on and not exists(conn):
        return
    why = OFF if not on else transport.part_refusal() if _needed(conn, most) else UNASKED
    if why == UNASKED and not exists(conn):
        return
    if not exists(conn) or closed(conn) != why:
        _set_gate(conn, why)


def reserve(conn: sqlite3.Connection, card: str, key: str, most: int, derive: Callable[[str], str]) -> None:
    """Write down the part of a comment that is about to get its Linear id, in that same transaction (the caller's).
    ``derive``: the remote id for a part's name."""
    part = place(conn, card, most) or 1
    if part == 1:
        return
    conn.execute(f"INSERT OR IGNORE INTO {PARTS} (card, part, remote_id, made) VALUES (?, 1, '', 1)", (card,))
    if conn.execute(f"SELECT 1 FROM {PARTS} WHERE card = ? AND part = ?", (card, part)).fetchone() is None:
        conn.execute(f"INSERT INTO {PARTS} (card, part, remote_id) VALUES (?, ?, ?)", (card, part, derive(home(card, part))))
    conn.execute(f"INSERT INTO {PLACED} (comment, card, part) VALUES (?, ?, ?)", (key, card, part))


def released(conn: sqlite3.Connection, key: str) -> None:
    """The id reserved for comment ``key`` was given back (same transaction): so is its place."""
    if exists(conn):
        conn.execute(f"DELETE FROM {PLACED} WHERE comment = ?", (key,))


def confirmed(conn: sqlite3.Connection, key: str) -> None:
    """Comment ``key`` was read back (same transaction): its part is in Linear."""
    if exists(conn):
        conn.execute(f"UPDATE {PARTS} SET made = 1 WHERE made = 0 AND EXISTS (SELECT 1 FROM {PLACED} c WHERE "
                     f"c.comment = ? AND c.card = {PARTS}.card AND c.part = {PARTS}.part)", (key,))


def mark_full(conn: sqlite3.Connection, transport: Any, card: str, part: int, most: int) -> bool:
    """Linear takes no more comments on the issue of ``part``: written down. True when there may be a next part. A part
    that never took a comment is not marked: the next one would not take it either."""
    if part > 1 and not is_made(conn, card, part):
        return False
    if not exists(conn):
        if not getattr(transport, "comment_parts", False):
            return False
        _set_gate(conn, UNASKED)
    with kb.write_txn(conn):
        conn.execute(f"INSERT INTO {PARTS} (card, part, remote_id, full, made) VALUES (?, ?, '', 1, 1) "
                     "ON CONFLICT (card, part) DO UPDATE SET full = 1 WHERE full = 0", (card, part))
    refresh(conn, transport, most)
    return not closed(conn)


def limited_comment(conn: sqlite3.Connection, transport: Any, card: str, key: str, limit: str, mine: list) -> None:
    """A limit of its issue refused comment ``key``: the card (its tally ``mine``) creates no more in this run. Refused
    for good, the id reserved for it is given back, so on a card with its full count in Linear it stays local like
    every later one, unless there may be another part: then it goes there."""
    from hermes_cli.kanban_linear_out import COMMENTS_FULL, comment_cap
    if limit == COMMENTS_FULL:
        part = part_of(conn, key)
        if give_back(conn, key) and mark_full(conn, transport, card, part, comment_cap(conn)):
            mine[7].append(("comment", key))
            return
    mine[3].add(key)
    mine[5], mine[6] = 0, mine[6] if mine[6] == COMMENTS_FULL else limit


def give_back(conn: sqlite3.Connection, key: str) -> bool:
    """The id reserved for comment ``key``, which is not in Linear, is free again; False when it was confirmed once."""
    with kb.write_txn(conn):
        free = conn.execute("DELETE FROM kanban_linear_out_sent WHERE kind = 'comment' AND key = ? AND NOT EXISTS (SELECT 1 "
                            "FROM kanban_linear_out_confirmed c WHERE c.kind = 'comment' AND c.key = ?)", (key, key)).rowcount > 0
        if free:
            released(conn, key)
        return free


def no_place(conn: sqlite3.Connection, transport: Any, card: str, key: str, over: dict, mine: list) -> bool:
    """Comment ``key`` is not in Linear and its issue has more ids than it may take (a rolled-back enrolment, an older
    cap): its id is given back. It is decided again after this batch: it goes to the next part, or stays local.
    ``over``: ``{(card, part): how many ids too many}`` in this batch."""
    from hermes_cli.kanban_linear_out import comment_cap
    at = (card, part_of(conn, key))
    first = at not in over
    if first:
        over[at] = excess(conn, *at, comment_cap(conn))
    if over[at] <= 0 or not give_back(conn, key):
        return False
    if first:   # when every comment had an id, nothing showed before this that the card needs a part
        refresh(conn, transport, comment_cap(conn))
    over[at] -= 1
    mine[7].append(("comment", key))
    return True


def unenrolled(conn: sqlite3.Connection) -> None:
    """The enrolment ends (the caller's transaction): what it saw of the parts in Linear is forgotten, where each comment
    belongs is not. The next one makes a part again that somebody deleted there, and finds one that is still there.
    A part Linear called full gets no pointer: it may have no place for one."""
    if exists(conn):
        conn.execute(f"UPDATE {PARTS} SET made = (part = 1), full = 0, pointer = CASE WHEN full = 1 THEN '' END")


def further(conn: sqlite3.Connection) -> dict[str, str]:
    """``{home: remote id}`` of every part after a card's first, in Linear or about to be."""
    return {home(c, p): rid for c, p, rid in conn.execute(f"SELECT card, part, remote_id FROM {PARTS} WHERE part > 1")} \
        if exists(conn) else {}


def cards_with_parts(conn: sqlite3.Connection) -> int:
    """How many cards have a second part, in Linear or about to be."""
    return conn.execute(f"SELECT COUNT(*) FROM {PARTS} WHERE part = 2").fetchone()[0] if exists(conn) else 0


def pointers_due(conn: sqlite3.Connection) -> list[tuple[str, int]]:
    """``(card, part)`` of every part of an included card with a next one in Linear and no answer yet whether it gets a
    pointer."""
    return [(str(c), int(p)) for c, p in conn.execute(
        f"SELECT a.card, a.part FROM {PARTS} a JOIN {PARTS} b ON b.card = a.card AND b.part = a.part + 1 AND b.made = 1 "
        "WHERE a.pointer IS NULL ORDER BY a.card, a.part").fetchall() if cap.linear_card_included(conn, c)] \
        if exists(conn) else []


def pointer_fits(conn: sqlite3.Connection, card: str, part: int) -> bool:
    """Has the issue of ``part`` :data:`POINTER_ROOM` places left of Linear's? Every comment a person wrote on
    the card counts as if it were there: the board does not know which part it is on."""
    if conn.execute(f"SELECT full FROM {PARTS} WHERE card = ? AND part = ?", (card, part)).fetchone()[0]:
        return False
    people = conn.execute("SELECT COUNT(*) FROM linear_in_comments WHERE task_id = ? AND external = 1", (card,)).fetchone()[0] \
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'linear_in_comments'").fetchone() else 0
    return LINEAR_LIMIT - mapped(conn, card, part) - people >= POINTER_ROOM


def set_pointer(conn: sqlite3.Connection, card: str, part: int, comment_id: str) -> None:
    with kb.write_txn(conn):
        conn.execute(f"UPDATE {PARTS} SET pointer = ? WHERE card = ? AND part = ?", (comment_id, card, part))
