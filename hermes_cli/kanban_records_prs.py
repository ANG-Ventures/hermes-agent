"""``card_prs``: which PRs belong to a card (ontology D1, slice A1; switch ``records.prs``).

Rows are written at four moments: a PR opens on a card's branch (``records pr-opened``), a hand-back, an approval that
names a PR nobody recorded, and a correction by hand (``records pr-link``). A PR only mentioned in prose gets no row.

One card per board ``implements`` a PR. A second card that claims it gets ``works_on`` and a ``card_pr_conflict``
event. ``source`` says where a row came from; the table has no ``proof`` column, so the two facts that need an
operator (taking a PR from another card, declaring its base) are checked when they are written, and a correction's
``card_pr_linked`` event keeps its proof.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterable, Iterator, Optional

from hermes_cli import kanban_records as rec

IMPLEMENTS, WORKS_ON = "implements", "works_on"
_APPROVE = ("approve", "approved")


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


class AmbiguousOwner(RuntimeError):
    """Two boards each hold an ``implements`` row for one PR. ``cards`` are those rows."""

    def __init__(self, cards: list):
        self.cards = cards
        super().__init__("more than one implementing card: " + ", ".join(f"{c.task_id} ({c.board})" for c in cards))


def _key(repo: str, number: int) -> tuple[str, int]:
    """A PR as the table stores it: GitHub repository names fold case, rows are lower case."""
    return repo.strip().lower(), int(number)


# --- read: every board, or RecordsUnreadable -----------------------------------------------------

def prs_for_card(task_id: str, *, open_only: bool = True,
                 conn: Optional[sqlite3.Connection] = None) -> list[CardPr]:
    """Search every board unless the caller supplies its own transaction or snapshot."""
    tail = "WHERE task_id = ?" + (" AND ended_at IS NULL" if open_only else "") + " ORDER BY id"
    return _read_links(conn, tail, (task_id,))


def _read_links(conn, tail, params):
    if conn is None:
        return rec.read_everywhere(CardPr, "card_prs", tail, params)
    from hermes_cli.kanban_db_board_registry import board_for_conn

    with rec._reading(str(params)):
        board = board_for_conn(conn) or "snapshot"
        cur = conn.execute(f"SELECT * FROM card_prs {tail}", params)
        names = [col[0] for col in cur.description]
        return [rec.typed(CardPr, names, row, board=board) for row in cur]


def cards_for_pr(repo: str, number: int, *, open_only: bool = True,
                 conn: Optional[sqlite3.Connection] = None) -> list[CardPr]:
    tail = "WHERE repo = ? AND number = ?" + (" AND ended_at IS NULL" if open_only else "") + " ORDER BY id"
    return _read_links(conn, tail, _key(repo, number))


def implementer_card(repo: str, number: int) -> Optional[CardPr]:
    cards = [c for c in cards_for_pr(repo, number) if c.role == IMPLEMENTS]
    if len(cards) > 1:
        raise AmbiguousOwner(cards)
    return cards[0] if cards else None


# --- write: inside the caller's transaction ------------------------------------------------------

def _open_row(conn: sqlite3.Connection, task_id: str, repo: str, number: int) -> tuple[Optional[str], Optional[str]]:
    """``(role, source)`` of the card's open row for the PR, or two Nones."""
    row = conn.execute("SELECT role, source FROM card_prs WHERE task_id = ? AND repo = ? AND number = ? "
                       "AND ended_at IS NULL", (task_id, repo, number)).fetchone()
    return tuple(row) if row else (None, None)


def _implementer(conn: sqlite3.Connection, repo: str, number: int) -> Optional[str]:
    row = conn.execute("SELECT task_id FROM card_prs WHERE repo = ? AND number = ? AND role = 'implements' "
                       "AND ended_at IS NULL", (repo, number)).fetchone()
    return row[0] if row else None


def _link(conn: sqlite3.Connection, task_id: str, ref, *, role: str, source: str,
          run_id: Optional[int] = None) -> tuple[str, Optional[str]]:
    """Give the card an open row for the PR; safe to repeat. Returns ``(role it has now, the other card that already
    implements the PR)``. A row is raised from ``works_on`` to ``implements``, never lowered; one set by ``pr-link``
    changes only by ``pr-link``."""
    repo, number = _key(ref.repo, ref.number)
    have, set_by = _open_row(conn, task_id, repo, number)
    holder = _implementer(conn, repo, number) if role == IMPLEMENTS else None
    if holder == task_id:
        holder = None
    if holder:
        role = WORKS_ON
    if have is None:
        conn.execute("INSERT INTO card_prs (task_id, repo, number, role, source, run_id, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)", (task_id, repo, number, role, source, run_id, int(time.time())))
    elif have == WORKS_ON and role == IMPLEMENTS and (source == "verb" or set_by != "verb"):
        # ``created_at``: a line read again asks since when the card implements the PR.
        conn.execute("UPDATE card_prs SET role = ?, source = ?, run_id = ?, created_at = ? "
                     "WHERE task_id = ? AND repo = ? AND number = ? AND ended_at IS NULL",
                     (role, source, run_id, int(time.time()), task_id, repo, number))
    else:
        role = have
    if holder:
        _conflict(conn, task_id, f"{repo}#{number}", holder, source, run_id)
    return role, holder


def _conflict(conn, task_id: str, pr: str, holder: str, source: str, run_id: Optional[int]) -> None:
    """Once per card, PR and holder: a card hands the same PR back many times."""
    from hermes_cli import kanban_db as kb

    if conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'card_pr_conflict' AND json_valid(payload) "
                    "AND json_extract(payload, '$.pr') = ? AND json_extract(payload, '$.held_by') = ?",
                    (task_id, pr, holder)).fetchone():
        return
    kb._append_event(conn, task_id, "card_pr_conflict", {"pr": pr, "held_by": holder, "source": source}, run_id=run_id)


def _take_from_a_later_card(conn: sqlite3.Connection, task_id: str, ref, since: tuple[int, int]) -> None:
    """A shadow row is written after the board's commit, and another card may have got its row for the PR in between. The
    card that handed the PR back first implements it, as with the switch on: a later one works on it. ``since``: the
    board's newest event and the time inside the hand-back's own transaction. A correction by hand stands, and so does a
    row that is not surely later."""
    repo, number = _key(ref.repo, ref.number)
    row = conn.execute("SELECT id, task_id, source, run_id, created_at FROM card_prs WHERE repo = ? AND number = ? "
                       "AND role = 'implements' AND ended_at IS NULL", (repo, number)).fetchone()
    if row is None or row[1] == task_id or _open_row(conn, task_id, repo, number)[1] == "verb":
        return
    later = row[2] == "opened" and row[4] > since[1]
    if row[2] == "handback":
        # ``+kind``: by the index on kind SQLite reads every event of the board of that kind.
        # A row with no run (a card completed outside one) is of the newest hand-back.
        event = conn.execute(f"SELECT {'max' if row[3] is None else 'min'}(id) FROM task_events WHERE task_id = ? AND "
                             "COALESCE(?, run_id) IS run_id AND +kind IN ('completed', 'review_requested')",
                             (row[1], row[3])).fetchone()[0]
        later = event is not None and event > since[0] and row[4] >= since[1]
    if later:
        conn.execute("UPDATE card_prs SET role = ? WHERE id = ?", (WORKS_ON, row[0]))
        _conflict(conn, row[1], f"{repo}#{number}", task_id, row[2], row[3])


def _link_declared(conn: sqlite3.Connection, task_id: str) -> None:
    from hermes_cli.kanban_records_pr_state import link_declared   # it imports this module

    link_declared(conn, task_id)


def record_handback(conn: sqlite3.Connection, task_id: str, metadata: Optional[dict], *, run_id: Optional[int],
                    survivor_pr=None, superseded: Iterable[str] = ()) -> None:
    """The hand-back's own PRs, by the one rule that fills ``own_prs``. ``superseded``: PRs the hand-back replaced."""
    if not metadata and not survivor_pr:
        return
    since = rec.prepare("prs", lambda: (   # board tables only: no record table is read in the board's transaction
        conn.execute("SELECT COALESCE(max(id), 0) FROM task_events").fetchone()[0], int(time.time())))

    def rows() -> None:
        from hermes_cli.kanban_open_pr import extract_pr_refs, own_pr_slugs

        for ref in extract_pr_refs(*superseded):
            conn.execute("UPDATE card_prs SET ended_at = ?, end_reason = 'superseded' "
                         "WHERE task_id = ? AND repo = ? AND number = ? AND ended_at IS NULL",
                         (int(time.time()), task_id, *_key(ref.repo, ref.number)))
        for ref in extract_pr_refs(*own_pr_slugs(metadata, survivor_pr=survivor_pr)):
            if since:
                _take_from_a_later_card(conn, task_id, ref, since)
            _link(conn, task_id, ref, role=IMPLEMENTS, source="handback", run_id=run_id)
    rec.write(conn, "prs", rows)
    _link_declared(conn, task_id)


def _named(metadata: Optional[dict]) -> set:
    from hermes_cli.kanban_open_pr import extract_pr_refs, recorded_pr_refs

    return {_key(ref.repo, ref.number) for ref in extract_pr_refs(*recorded_pr_refs(metadata))}


def named_by_card(conn: sqlite3.Connection, task_id: str) -> set:
    """Every PR that a run of the card still names."""
    from hermes_cli import kanban_db as kb

    return {key for run in kb.list_runs(conn, task_id) for key in _named(run.metadata)}


def links_of_run(conn: sqlite3.Connection, task_id: str, key: tuple[str, int], run_id: int) -> list:
    """The card's links to a PR that stand on the run's hand-back alone: when it does not name the PR, they are a mistake."""
    return conn.execute("SELECT * FROM card_prs WHERE task_id = ? AND repo = ? AND number = ? "
                        "AND source IN ('handback', 'rebuilt') AND (run_id IS NULL OR run_id = ?) "
                        "AND (ended_at IS NULL OR end_reason = 'merged')", (task_id, *key, run_id)).fetchall()


def heir(conn: sqlite3.Connection, task_id: str, key: tuple[str, int]) -> Optional[sqlite3.Row]:
    """The link that implements a PR nobody implements now that ``task_id`` never had it. Only a claim that lost to
    another card's is a hand-back or an opened PR with the role works_on."""
    return None if _implementer(conn, *key) else conn.execute(
        "SELECT * FROM card_prs WHERE repo = ? AND number = ? AND role = 'works_on' AND ended_at IS NULL "
        "AND task_id != ? AND source IN ('handback', 'opened') ORDER BY id LIMIT 1", (*key, task_id)).fetchone()


def record_edited(conn: sqlite3.Connection, task_id: str, was: Optional[dict], metadata: Optional[dict], *,
                  run_id: int) -> None:
    """An operator replaced the metadata ``was`` of the finished run. A PR that only it named was never the card's: its
    row ends as a mistake, and the card that had claimed the PR after this one implements it. A row that a correction by
    hand, the PR's own branch or another run stands behind stays."""
    if metadata is None:   # the author rows can know more than what is left of the metadata
        return
    given: list[str] = []

    def rows() -> None:
        for key in _named(was) - named_by_card(conn, task_id):
            for link in links_of_run(conn, task_id, key, run_id):
                conn.execute("UPDATE card_prs SET ended_at = ?, end_reason = 'mistake' WHERE id = ?", (int(time.time()), link["id"]))
            if later := heir(conn, task_id, key):
                conn.execute("UPDATE card_prs SET role = 'implements', created_at = ? WHERE id = ?", (int(time.time()), later["id"]))
                given.append(later["task_id"])

    rec.write(conn, "prs", rows)
    for card in given:
        _link_declared(conn, card)
    record_handback(conn, task_id, metadata, run_id=run_id)
    record_authors(conn, run_id)


def head_found(conn: sqlite3.Connection, ref, head_ref: Optional[str], *, source: str, task_id: str):
    """Whose PR the branch that was just read says it is, recorded before any gate judges it. A branch nobody could read
    leaves no row. The answer is that of this branch, never of an older row: a dry run or the break-glass leaves none, and
    a close whose row is refused goes on without it. Only a killed run waits for its row, and is tried again."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_open_pr import HeadOwner, head_owner

    if not head_ref:
        return HeadOwner()
    key, owner = _key(ref.repo, ref.number), head_owner(head_ref)
    row = (head_ref, json.dumps(owner.cards), int(owner.operator))

    def rows() -> None:
        have = conn.execute("SELECT head_ref, cards, operator FROM pr_branches WHERE repo = ? AND number = ?", key).fetchone()
        if have is None or tuple(have) != row:
            conn.execute("INSERT OR REPLACE INTO pr_branches (repo, number, head_ref, cards, operator, source, found_for, "
                         "seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (*key, *row, source, task_id, int(time.time())))
    # Not the card's own write: the check of its home session waits for that one, which can be many seconds away.
    check, nested = kb._PENDING_HOME_CHECK.set(None), conn.in_transaction
    try:
        rec.write(conn, "prs", rows)
    except sqlite3.Error as exc:
        if source == "timeout" or nested and not conn.in_transaction:   # SQLite has dropped the caller's writes too
            raise
        rec.failed("prs", exc, f"the {source} of {task_id}")
    finally:
        kb._PENDING_HOME_CHECK.reset(check)
    return owner


# Of the dispatcher's sweep for dead workers, which comes before the runtime pass in a tick: it leaves a run alone that
# :func:`timeout_step` marked, until the run's claim expires.
NO_TIMEOUT_PENDING = ("NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id = tasks.id AND e.run_id = tasks.current_run_id "
                      "AND e.kind = 'timeout_pending' AND tasks.claim_expires > ?)")


@contextmanager
def timeout_step(conn: sqlite3.Connection, task_id: str, pass_name: str) -> Iterator[rec.Step]:
    """:func:`kanban_records.one_card` for a run killed at its limit. When a row is refused, the next tick's runtime pass
    tries again: the sweep for dead workers would close the run without the PR it had pushed."""
    from hermes_cli import kanban_db as kb

    with rec.one_card(conn, task_id, pass_name) as step:
        yield step
    if step.refused:
        with kb.write_txn(conn):
            run_id = kb._current_run_id(conn, task_id)
            if not conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'timeout_pending'",
                                (task_id, run_id)).fetchone():
                kb._append_event(conn, task_id, "timeout_pending", run_id=run_id)


def look_for_pushed(conn: sqlite3.Connection, task_id: str, lookup: Callable[..., Optional[dict]],
                    started_at: int) -> tuple[Optional[dict], Optional[rec.RecordsUnreadable], bool]:
    """``(hand-back, failed read, refused)``: the PR a killed run had pushed. ``refused``: the row of its branch could not
    be written. Any other failure is logged and means no hand-back."""
    from hermes_cli import kanban_db as kb

    found = None
    try:
        with timeout_step(conn, task_id, "pushed hand-back") as step:
            found = lookup(conn, task_id, started_at)
        return found, None, step.refused
    except rec.RecordsUnreadable as exc:
        return None, exc, False
    except Exception as exc:  # health: allow BLE001 -- the run ends all the same and is retried; it is logged
        kb._log.warning("timed-out handback lookup for %s raised (retrying): %s", task_id, exc)
        return None, None, False


def record_timeout(conn: sqlite3.Connection, task_id: str, handback: Optional[dict], run_id: Optional[int]) -> None:
    """A run was killed after it had pushed its PR: the card has it, also when nobody hands it back."""
    from hermes_cli.kanban_open_pr import extract_pr_refs

    if not handback:
        return

    def rows() -> None:
        for ref in extract_pr_refs(handback["pr"]):
            _link(conn, task_id, ref, role=IMPLEMENTS, source="branch", run_id=run_id)
    rec.write(conn, "prs", rows)
    _link_declared(conn, task_id)


def authors_of(metadata: Optional[dict]) -> dict[tuple[str, int], bool]:
    """``{PR: named as the run's own work}`` of a hand-back. A PR that is only survivor evidence has another author.
    A run routed before ``own_prs`` names its PR in ``auto_routed_open_prs`` only, beside PRs its prose mentioned: as
    ``recorded_pr_refs`` reads it, it may not sign for them, and none is called its own work."""
    from hermes_cli.kanban_open_pr import _iter_strings, authored_pr_refs, extract_pr_refs

    own = {_key(r.repo, r.number) for r in extract_pr_refs(*authored_pr_refs(metadata))}
    routed = _iter_strings(metadata.get("auto_routed_open_prs")) if metadata and "own_prs" not in metadata else ()
    return {key: key in own for key in sorted(own | {_key(r.repo, r.number) for r in extract_pr_refs(*routed, metadata=metadata)})}


def record_authors(conn: sqlite3.Connection, run_id: Optional[int]) -> None:
    """The PRs the run handed back, from its row as stored: call it after the write of the metadata."""
    if run_id is None:
        return

    def rows() -> None:
        from hermes_cli.kanban_db import _json_dict

        run = conn.execute("SELECT task_id, profile, metadata FROM task_runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            return
        conn.execute("DELETE FROM pr_authors WHERE run_id = ?", (run_id,))   # edited: the new hand-back is what counts
        write_authors(conn, run_id, run[0], run[1], _json_dict(run[2]), source="handback", at=int(time.time()))
    rec.write(conn, "prs", rows)


def write_authors(conn: sqlite3.Connection, run_id: int, task_id: str, profile: Optional[str], metadata: dict, *,
                  source: str, at: int) -> None:
    conn.executemany("INSERT OR IGNORE INTO pr_authors (run_id, repo, number, task_id, profile, own, source, created_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                     [(run_id, *key, task_id, profile, own, source, at) for key, own in authors_of(metadata).items()
                      if key[1] < 2**63])   # no PR has a number SQLite cannot hold: a typing error refuses no hand-back


def own_work(conn: sqlite3.Connection, task_id: str) -> list[str]:
    """The PRs the card's runs named as their own work, in the order of the runs."""
    with rec._reading(task_id):
        return [f"{r[0]}#{r[1]}" for r in conn.execute(
            "SELECT repo, number FROM pr_authors WHERE task_id = ? AND own ORDER BY run_id, repo, number", (task_id,))]


def authored(conn: sqlite3.Connection, profiles: list[str], task_id: Optional[str], prs: list[tuple[str, int]]) -> set:
    """``(card, repo, number)`` of every PR that a run of one of ``profiles`` handed back, on the card or among ``prs``. A
    run that has no row yet (the board is not rebuilt) is read from its metadata."""
    from hermes_cli.kanban_db import _json_dict

    asked: list[tuple[str, tuple]] = [("task_id = ?", (task_id,))] if task_id else []
    asked += [("repo = ? AND number = ?", key) for key in prs]
    no_row: list[tuple[str, tuple]] = [("task_id = ?", (task_id,))] if task_id else []
    no_row += [("metadata LIKE ?", (f"%{number}%",)) for _, number in prs]
    by = f"profile IN ({', '.join('?' * len(profiles))})"
    with rec._reading(task_id or str(prs)):
        out = {tuple(r) for which, params in asked for r in conn.execute(
            f"SELECT task_id, repo, number FROM pr_authors WHERE {which} AND {by}", (*params, *profiles))}
        for which, params in no_row:
            for card, said in conn.execute(
                    f"SELECT task_id, metadata FROM task_runs r WHERE {which} AND {by} AND metadata IS NOT NULL "
                    "AND NOT EXISTS (SELECT 1 FROM pr_authors WHERE run_id = r.id)", (*params, *profiles)):
                out |= {(card, *key) for key in authors_of(_json_dict(said)) if card == task_id or key in prs}
        return out


def record_comment(conn: sqlite3.Connection, task_id: str, body: str, *, run_id: Optional[int]) -> None:
    """An approval that names a fleet PR this board has no row for: the card works on it."""
    if "review_coverage:" not in body:
        return

    def rows() -> None:
        from hermes_cli.kanban_open_pr import extract_pr_refs, split_fleet

        named = [str(r["pr"]) for r in rec.coverage_records(body)
                 if r.get("pr") and str(r.get("verdict")).strip().lower() in _APPROVE]
        for ref in split_fleet(extract_pr_refs(*named))[0]:
            if not conn.execute("SELECT 1 FROM card_prs WHERE repo = ? AND number = ?",
                                _key(ref.repo, ref.number)).fetchone():
                _link(conn, task_id, ref, role=WORKS_ON, source="stamp", run_id=run_id)
    rec.write(conn, "prs", rows)


# --- hermes kanban records pr-opened | pr-link ---------------------------------------------------

def setup_parser(sub) -> None:
    p = sub.add_parser("pr-opened", help="A PR was opened: link it to the card its branch names. Safe to repeat")
    p.add_argument("repo", metavar="OWNER/REPO")
    p.add_argument("number", type=int)
    p.add_argument("--head-ref", required=True, help="The PR's branch; a card id at the start of its last segment")
    p.set_defaults(records_switch="prs", records_off_rc=0, records_prepare=_card_of_branch, records_run=_cmd_pr_opened)
    p = sub.add_parser("pr-link", help="Correct which card has a PR")
    p.add_argument("task_id", metavar="CARD")
    p.add_argument("pr", metavar="OWNER/REPO#N", help="Or the PR's URL")
    p.add_argument("--role", required=True, choices=(IMPLEMENTS, WORKS_ON),
                   help="An operator's 'implements' takes the PR from the card that has it")
    p.add_argument("--base", help="Operator only: the base branch the card declares for this PR")
    p.set_defaults(records_switch="prs", records_off_rc=1, records_run=_cmd_pr_link)


def _one_ref(text: str):
    from hermes_cli.kanban_open_pr import extract_pr_refs

    refs = extract_pr_refs(text)
    if len(refs) != 1:
        raise ValueError(f"{text!r} does not name one PR (owner/repo#N or its URL)")
    return refs[0]


def _card_of_branch(args: argparse.Namespace) -> Optional[tuple[int, str]]:
    from hermes_cli.kanban_db import _CARD_ID_OWNER_RE

    card = _CARD_ID_OWNER_RE.match(args.head_ref.rsplit("/", 1)[-1])
    if card is None:
        return 0, f"{args.head_ref}: no card id in the branch name, nothing written"
    args.task_id = card[0]
    return None


def _say(task_id: str, ref, role: str, holder: Optional[str]) -> int:
    print(f"{task_id} {role} {ref.repo}#{ref.number}" + (f" ({holder} implements it)" if holder else ""))
    return 0


def _cmd_pr_opened(args: argparse.Namespace) -> int:
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_superseded_open import superseded_prs

    ref = _one_ref(f"{args.repo}#{args.number}")
    pr = "{}#{}".format(*_key(ref.repo, ref.number))
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._require_task(conn, args.task_id)
        rows = conn.execute("SELECT end_reason FROM card_prs WHERE task_id = ? AND repo = ? AND number = ? "
                            "ORDER BY ended_at IS NOT NULL, id DESC", (args.task_id, *_key(ref.repo, ref.number)))
        # A late or repeated delivery: the card had this PR and no longer does. A park made before the PR had a row
        # is only in the card's events.
        ended = (rows.fetchone() or (None,))[0] or ("superseded" if pr in superseded_prs(conn, args.task_id) else None)
        if ended:
            print(f"{args.task_id}: {ref.repo}#{ref.number} already ended ({ended}), nothing written")
            return 0
        got = _link(conn, args.task_id, ref, role=IMPLEMENTS, source="opened")
        _link_declared(conn, args.task_id)
    return _say(args.task_id, ref, *got)


def _cmd_pr_link(args: argparse.Namespace) -> int:
    from hermes_cli import kanban_db as kb

    ref, base = _one_ref(args.pr), (args.base or "").strip()
    who, proof = rec.caller_proof()
    with kb.connect_closing() as conn, kb.write_txn(conn):
        kb._require_task(conn, args.task_id)
        run_id = rec.own_run(conn, args.task_id)
        got = _correct(conn, args.task_id, ref, args.role, base, who, proof, run_id)
        _link_declared(conn, args.task_id)
    return _say(args.task_id, ref, *got)


def _correct(conn: sqlite3.Connection, task_id: str, ref, role: str, base: str, who: str, proof: str,
             run_id: Optional[int]) -> tuple[str, Optional[str]]:
    from hermes_cli import kanban_db as kb

    (repo, number), operator = _key(ref.repo, ref.number), proof == "operator"
    if base and not operator:
        raise ValueError(f"records pr-link: only an operator declares a base (you are {who}, {proof})")
    have, taken = _open_row(conn, task_id, repo, number)[0], None
    if have not in (None, role) and not operator and run_id is None:
        raise ValueError(f"records pr-link: {task_id} already {have} this PR; only an operator or the card's own run "
                         f"changes that (you are {who}, {proof})")
    if operator and role == IMPLEMENTS:
        taken = _implementer(conn, repo, number)
        if taken == task_id:
            taken = None
        if taken:
            conn.execute("UPDATE card_prs SET ended_at = ?, end_reason = 'reassigned' WHERE task_id = ? AND repo = ? "
                         "AND number = ? AND ended_at IS NULL", (int(time.time()), taken, repo, number))
            _link_declared(conn, taken)   # its line can pass to a PR it already has
    if have == IMPLEMENTS and role == WORKS_ON:
        # The ended row stays: whoever implemented the PR once may not sign for it later.
        now = int(time.time())
        conn.execute("UPDATE card_prs SET ended_at = ?, end_reason = 'reassigned' WHERE task_id = ? AND repo = ? "
                     "AND number = ? AND ended_at IS NULL", (now, task_id, repo, number))
        conn.execute("INSERT INTO card_prs (task_id, repo, number, role, source, base_ref, run_id, created_at) "
                     "SELECT task_id, repo, number, ?, 'verb', base_ref, ?, ? FROM card_prs WHERE task_id = ? "
                     "AND repo = ? AND number = ? ORDER BY id DESC LIMIT 1",
                     (role, run_id, now, task_id, repo, number))
        got: tuple = (role, None)
    elif have and role == WORKS_ON:   # a row that says so already: from here on it is the correction's
        conn.execute("UPDATE card_prs SET role = ?, source = 'verb', run_id = ? WHERE task_id = ? AND repo = ? "
                     "AND number = ? AND ended_at IS NULL", (role, run_id, task_id, repo, number))
        got = (role, None)
    else:
        got = _link(conn, task_id, ref, role=role, source="verb", run_id=run_id)
    # A rebuilt row said again by hand is the correction's from here on, so undoing the rebuild leaves it.
    conn.execute("UPDATE card_prs SET source = 'verb' WHERE task_id = ? AND repo = ? AND number = ? "
                 "AND ended_at IS NULL AND source = 'rebuilt'", (task_id, repo, number))
    if base:
        conn.execute("UPDATE card_prs SET base_ref = ? WHERE task_id = ? AND repo = ? AND number = ? "
                     "AND ended_at IS NULL", (base, task_id, repo, number))
    kb._append_event(conn, task_id, "card_pr_linked", {
        "pr": f"{repo}#{number}", "role": got[0], "by": who, "proof": proof,
        **({"base_ref": base} if base else {}), **({"taken_from": taken} if taken else {})}, run_id=run_id)
    return got
