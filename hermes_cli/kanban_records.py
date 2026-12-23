"""Typed card records: the read functions (ontology D1) and the one kernel hook fan-out for D1 and D2.

Readers call the functions below, never the tables. Each opens every board read-only, or reads the one board of
``conn`` when a caller already holds it (the kernel, inside its own transaction). Which backend a board has does not
matter here: a Linear-backed board keeps its rows in the same local file, written by the same hooks, because the
inbound poll and the rebuild apply comments and text through ``add_comment`` / ``edit_task`` / ``create_task``.

The kernel calls :func:`on_event`, :func:`on_comment` and :func:`on_body` inside the transaction of the write that
caused them. With every switch ``off`` (shipped) they write nothing. ``shadow`` runs a writer in a savepoint: its
failure is logged and rolled back, the board write stands. ``on`` lets the failure fail the board write.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from importlib import import_module
from typing import Callable, Iterator, Optional

from hermes_cli import record_switch
from hermes_cli.kanban_records_schema import RecordsAbsent, RecordsUnreadable, query, read

_log = logging.getLogger(__name__)
mode = record_switch.mode


# --- rows ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class CardPr:
    id: int
    task_id: str
    repo: str
    number: int
    role: str
    source: str
    base_ref: Optional[str]
    run_id: Optional[int]
    created_at: int
    ended_at: Optional[int]
    end_reason: Optional[str]
    board: str


@dataclass(frozen=True)
class ReviewCycle:
    id: int
    task_id: str
    implementer: Optional[str]
    reviewer: Optional[str]
    opened_at: int
    open_event: Optional[int]
    closed_at: Optional[int]
    close_event: Optional[int]
    outcome: Optional[str]
    board: str


@dataclass(frozen=True)
class Verdict:
    id: int
    task_id: str
    cycle_id: Optional[int]
    repo: Optional[str]
    number: Optional[int]
    head_sha: Optional[str]
    base_sha: Optional[str]
    verdict: str
    kind: str
    by_actor: str
    proof: str
    read_event: Optional[int]
    override_why: Optional[str]
    record: str
    comment_id: Optional[int]
    event_id: Optional[int]
    grant_id: Optional[str]
    run_id: Optional[int]
    created_at: int
    board: str


@dataclass(frozen=True)
class Decision:
    id: int
    task_id: str
    kind: str
    subject: str
    value: str
    target: Optional[str]
    reason: Optional[str]
    repo: Optional[str]
    number: Optional[int]
    head_sha: Optional[str]
    by_actor: str
    proof: str
    source_msg: Optional[str]
    answers_wait_id: Optional[int]
    comment_id: Optional[int]
    grant_id: Optional[str]
    run_id: Optional[int]
    created_at: int
    board: str


@dataclass(frozen=True)
class CloseCondition:
    task_id: str
    kind: str
    detail: Optional[str]
    state: str
    evidence: Optional[str]
    set_by: str
    proof: str
    set_at: int
    settled_by: Optional[str]
    settled_at: Optional[int]
    comment_id: Optional[int]
    board: str


@dataclass(frozen=True)
class Hold:
    id: int
    repo: Optional[str]
    number: Optional[int]
    task_id: Optional[str]
    blocks: str
    cause: str
    reason: str
    set_by: str
    set_proof: str
    set_at: int
    reads: Optional[str]
    lifted_at: Optional[int]
    lifted_by: Optional[str]
    lifted_head: Optional[str]
    lift_reason: Optional[str]
    board: str


@dataclass(frozen=True)
class Change:
    repo: str
    number: int
    head_sha: str
    base_ref: str
    merge_base: str
    change_id: str
    patch_id: Optional[str]
    proof: str
    from_head: Optional[str]
    computed_at: int
    board: str


@dataclass(frozen=True)
class PrLink:
    id: int
    repo: str
    number: int
    kind: str
    to_repo: str
    to_number: int
    to_head: Optional[str]
    set_by: str
    proof: str
    created_at: int
    ended_at: Optional[int]
    board: str


class AmbiguousOwner(RuntimeError):
    """Two boards each hold an ``implements`` row for one PR. ``cards`` are those rows."""

    def __init__(self, cards: list):
        self.cards = cards
        super().__init__("more than one implementing card: " + ", ".join(f"{c.task_id} ({c.board})" for c in cards))


# --- boards -------------------------------------------------------------------------------------

@contextlib.contextmanager
def _open_board_readonly(path) -> Iterator[sqlite3.Connection]:
    from hermes_cli import kanban_db as kb

    try:
        conn = kb.connect_readonly(path)
    except Exception as exc:
        raise RecordsUnreadable(f"kanban records: {path}: {type(exc).__name__}: {exc}") from exc
    try:
        yield conn
    finally:
        conn.close()


def _layout() -> list:
    """``(slug, path)`` of every board, plus a ``HERMES_KANBAN_DB`` pin no board owns. A board directory without a
    ``kanban.db`` holds no card (``board_of_task``'s rule); a missing default board is unreadable."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_board_registry import board_db_layout

    boards = board_db_layout()
    pin = kb.raw_db_pin()
    if pin and kb.pinned_board() == kb.PINNED_SLUG:
        boards.append((kb.PINNED_SLUG, kb.Path(pin).expanduser()))
    return [(s, p) for s, p in boards if s == kb.DEFAULT_BOARD or p.exists()]


def _everywhere(cls, table: str, tail: str, args: tuple, conn: Optional[sqlite3.Connection]) -> list:
    if conn is not None:
        return read(conn, cls, table, tail, args, board=_slug(conn))
    out: list = []
    for slug, path in _layout():
        with _open_board_readonly(path) as c:
            try:
                out += read(c, cls, table, tail, args, board=slug)
            except RecordsAbsent:
                if query(c, "SELECT 1 FROM tasks LIMIT 1"):
                    raise
                # a board with no card has no record either: an abandoned directory must not hold every merge
    return out


def _default(cls, table: str, tail: str, args: tuple) -> list:
    """Rows about a PR alone live on the default board."""
    from hermes_cli import kanban_db as kb

    with _open_board_readonly(kb.kanban_home() / "kanban.db") as c:
        return read(c, cls, table, tail, args, board=kb.DEFAULT_BOARD)


def _repo(name: str) -> str:
    """The stored form of a repository name: GitHub names fold case, rows are lower case."""
    return str(name).strip().lower()


def _slug(conn: sqlite3.Connection) -> str:
    from hermes_cli import kanban_db as kb

    return kb.board_for_conn(conn) or ""


# --- read functions -----------------------------------------------------------------------------
# A list is complete: every board was read. Anything else raises RecordsUnreadable (RecordsAbsent: no table yet).

def prs_for_card(task_id: str, *, open_only: bool = True, conn=None) -> list[CardPr]:
    tail = "WHERE task_id = ?" + (" AND ended_at IS NULL" if open_only else "") + " ORDER BY id"
    return _everywhere(CardPr, "card_prs", tail, (task_id,), conn)


def cards_for_pr(repo: str, number: int, *, open_only: bool = True, conn=None) -> list[CardPr]:
    tail = "WHERE repo = ? AND number = ?" + (" AND ended_at IS NULL" if open_only else "") + " ORDER BY id"
    return _everywhere(CardPr, "card_prs", tail, (_repo(repo), int(number)), conn)


def implementer_card(repo: str, number: int, *, conn=None) -> Optional[CardPr]:
    cards = [c for c in cards_for_pr(repo, number, conn=conn) if c.role == "implements"]
    if len(cards) > 1:
        raise AmbiguousOwner(cards)
    return cards[0] if cards else None


def open_cycle(task_id: str, *, conn=None) -> Optional[ReviewCycle]:
    rows = _everywhere(ReviewCycle, "review_cycles", "WHERE task_id = ? AND closed_at IS NULL", (task_id,), conn)
    return rows[0] if rows else None


def last_cycle(task_id: str, *, conn=None) -> Optional[ReviewCycle]:
    rows = _everywhere(ReviewCycle, "review_cycles", "WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,), conn)
    return rows[0] if rows else None


def verdicts(repo: str, number: int, *, task_ids=(), conn=None) -> list[Verdict]:
    """Newest first: the PR's own rows, and the card-wide rows (no PR named) of ``task_ids``."""
    ids = tuple(task_ids)
    tail = (f"WHERE (repo = ? AND number = ?) OR (repo IS NULL AND number IS NULL "
            f"AND task_id IN ({', '.join('?' * len(ids))}))")
    rows = _everywhere(Verdict, "pr_verdicts", tail, (_repo(repo), int(number), *ids), conn)
    return sorted(rows, key=lambda v: (v.created_at, v.id), reverse=True)


def active_holds(repo: str, number: int, head: str, *, approval_kind: str) -> list[Hold]:
    """Holds on this PR, or on a card that has it, that stop an approval of ``approval_kind`` at ``head``. A
    ``derived`` hold passes only an operator's or the owner's own approval. A lift counts for its head alone."""
    cards = tuple({c.task_id for c in cards_for_pr(repo, number)})
    rows = _default(Hold, "pr_holds", f"WHERE (repo = ? AND number = ?) OR task_id IN ({', '.join('?' * len(cards))}) "
                    "ORDER BY id", (_repo(repo), int(number), *cards))
    return [h for h in rows
            if (h.blocks != "derived" or approval_kind not in ("operator", "owner"))
            and (h.lifted_at is None or h.lifted_head not in (None, head))]


def decision(task_id: str, kind: str, subject: str, *, conn=None) -> Optional[Decision]:
    """The newest decision; ``None`` when there is none or the newest is ``reopened``."""
    rows = _everywhere(Decision, "decisions", "WHERE task_id = ? AND kind = ? AND subject = ? ORDER BY id DESC LIMIT 1",
                       (task_id, kind, subject), conn)
    return rows[0] if rows and rows[0].value != "reopened" else None


def decisions(*, repo: Optional[str] = None, number: Optional[int] = None, task_id: Optional[str] = None,
              kind: Optional[str] = None, conn=None) -> list[Decision]:
    """Every matching row, oldest first, ``reopened`` rows included."""
    given = {"repo": _repo(repo) if repo else None, "number": number, "task_id": task_id, "kind": kind}
    given = {k: v for k, v in given.items() if v is not None}
    where = f"WHERE {' AND '.join(f'{k} = ?' for k in given)}" if given else ""
    rows = _everywhere(Decision, "decisions", where, tuple(given.values()), conn)
    return sorted(rows, key=lambda d: (d.created_at, d.id))


def change_of(repo: str, number: int, head: str) -> Optional[Change]:
    """``None`` = this head was not judged: treat it as a new change."""
    rows = _default(Change, "pr_changes", "WHERE repo = ? AND number = ? AND head_sha = ?",
                    (_repo(repo), int(number), head))
    return rows[0] if rows else None


def close_condition(task_id: str, *, conn=None) -> Optional[CloseCondition]:
    rows = _everywhere(CloseCondition, "close_conditions", "WHERE task_id = ?", (task_id,), conn)
    return rows[0] if rows else None


def links(repo: str, number: int, *, kind: Optional[str] = None) -> list[PrLink]:
    """The PR's open links."""
    return _default(PrLink, "pr_links", "WHERE repo = ? AND number = ? AND ended_at IS NULL"
                    + (" AND kind = ?" if kind else "") + " ORDER BY id",
                    (_repo(repo), int(number), *((kind,) if kind else ())))


# --- kernel hooks -------------------------------------------------------------------------------

# (switches, module). Order: D1, then D2, so a D2 writer can read the PR and review rows of the same write.
_WRITERS = (
    (("prs",), "kanban_records_prs"),
    (("reviews",), "kanban_records_reviews"),
    (("decisions",), "kanban_records_decisions"),
    (("holds", "changes", "links"), "kanban_records_pr_state"),
    (("close",), "kanban_records_close"),
    (("waits",), "kanban_db_waits"),
    (("attrs",), "kanban_db_attrs"),
    (("landing",), "kanban_card_state"),
)
_COMMENT_WRITERS = _WRITERS[:5] + ((("actors",), "kanban_actors"),)


def _run(conn: sqlite3.Connection, writers, call: Callable) -> None:
    modes = record_switch.modes()
    for switches, module in writers:
        have = {modes[s] for s in switches}
        if have == {"off"}:
            continue
        _guarded(conn, module, "on" in have, lambda: call(import_module(f"hermes_cli.{module}")))


def _guarded(conn: sqlite3.Connection, what: str, strict: bool, fn: Callable[[], None]) -> None:
    if strict:
        fn()
        return
    conn.execute("SAVEPOINT kanban_record_writer")
    try:
        fn()
    except Exception:
        _log.exception("kanban records: %s failed in shadow; its rows are rolled back, the board write stands", what)
        conn.execute("ROLLBACK TO kanban_record_writer")
    conn.execute("RELEASE kanban_record_writer")


def on_event(conn: sqlite3.Connection, task_id: str, kind: str, payload: Optional[dict], *,
             event_id: int, run_id: Optional[int]) -> None:
    """After every ``task_events`` row the kernel writes: status changes, handback, review, assignment."""
    from hermes_cli.kanban_lifecycle_guards import sync_wait_triggers

    waits = record_switch.mode("waits")
    _guarded(conn, "wait triggers", waits == "on", lambda: sync_wait_triggers(conn, waits != "off"))
    _run(conn, _WRITERS, lambda m: m.on_event(conn, task_id, kind, payload, event_id=event_id, run_id=run_id))


def on_comment(conn: sqlite3.Connection, task_id: str, comment_id: int) -> None:
    """After every ``task_comments`` row the kernel writes, a comment imported from Linear included."""
    _run(conn, _COMMENT_WRITERS, lambda m: m.on_comment(conn, task_id, comment_id))


def on_body(conn: sqlite3.Connection, task_id: str, body: Optional[str]) -> None:
    """After a card's body is created or edited."""
    _run(conn, ((("attrs",), "kanban_db_attrs"),), lambda m: m.sync_body(conn, task_id, body))


# --- hermes kanban records ... ------------------------------------------------------------------

def setup_parser(p: argparse.ArgumentParser) -> None:
    sub = p.add_subparsers(dest="records_verb", required=True)
    for name, text in (("modes", "Print every records switch"),
                       ("check", "List boards that hold cards but lack the record tables (exit 1 when any)")):
        sub.add_parser(name, help=text).set_defaults(records_run=globals()[f"_cmd_{name}"])
    for _switches, module in _WRITERS[:5]:   # each D1 module adds its own verbs
        import_module(f"hermes_cli.{module}").setup_parser(sub)


def cmd_records(args: argparse.Namespace) -> int:
    return args.records_run(args)


def _cmd_modes(_args) -> int:
    print(json.dumps(dict(record_switch.modes()), indent=1))
    return 0


def _cmd_check(_args) -> int:
    from hermes_cli.kanban_records_schema import CARD_TABLES

    bad = {}
    for slug, path in _layout():
        try:
            with _open_board_readonly(path) as c:
                have = {r[0] for r in query(c, "SELECT name FROM sqlite_master WHERE type = 'table'")}
                missing = sorted(set(CARD_TABLES) - have)
                if missing and query(c, "SELECT 1 FROM tasks LIMIT 1"):
                    bad[slug] = missing
        except RecordsUnreadable as exc:
            bad[slug] = str(exc)
    print(json.dumps(bad, indent=1))
    return 1 if bad else 0
