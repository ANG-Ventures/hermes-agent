"""Card decisions (D1 A3). Record what was said; readers decide whose proof suffices."""
from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass, replace

from hermes_cli import kanban_records as rec


# Every value of decisions.proof. Live writers give the first six (``session``: an override, :func:`record_override`);
# a rebuild and an archive import give the others.
DECISION_PROOFS = frozenset({"operator", "grant", "worker_run", "machine", "unverified", "session", "rebuilt", "imported"})


@dataclass(frozen=True)
class Decision:
    id: int
    task_id: str
    kind: str
    subject: str
    value: str
    target: str | None
    reason: str | None
    repo: str | None
    number: int | None
    head_sha: str | None
    by_actor: str
    proof: str
    source_msg: str | None
    answers_wait_id: int | None
    comment_id: int | None
    grant_id: str | None
    run_id: int | None
    created_at: int
    board: str | None


def decisions(*, repo: str | None = None, number: int | None = None, task_id: str | None = None,
              kind: str | None = None, subject: str | None = None, conn: sqlite3.Connection | None = None) -> list[Decision]:
    """History including withdrawals, newest first across boards unless given an open board."""
    filters = dict(repo=repo.lower() if repo else repo, number=number, task_id=task_id, kind=kind, subject=subject)
    given = {k: v for k, v in filters.items() if v is not None}
    where = "WHERE " + " AND ".join(f"{k} = ?" for k in given) if given else ""
    args = tuple(given.values())
    if conn is None:
        rows = rec.read_everywhere(Decision, "decisions", where, args)
    else:
        from hermes_cli.kanban_db_board_registry import board_for_conn

        with rec._reading("decisions"):
            board = board_for_conn(conn)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone():
                raise rec.RecordsAbsent("no table decisions")
            cur = conn.execute(f"SELECT * FROM decisions {where}", args)
            columns = [c[0] for c in cur.description]
            rows = [rec.typed(Decision, columns, row, board=board) for row in cur]
    # Shadow callbacks can commit out of order. Within one second use the source comment, then line order.
    return sorted(rows, key=lambda d: (d.created_at, d.comment_id or d.id, d.id), reverse=True)


def decision(task_id: str, kind: str, subject: str, *, proofs: Collection[str],
             conn: sqlite3.Connection | None = None) -> Decision | None:
    """The newest decision whose proof is one of ``proofs``, None when that one is a withdrawal. A row with another proof
    neither answers nor withdraws: a worker's or a machine's line cannot replace an operator's. No default: the reader
    names what it accepts, as labels of ``DECISION_PROOFS``.

    ``round_cap``: a row is NOT yet an override. Also check that its ``reason`` is the bare line ``OPERATOR OVERRIDE:
    round cap``: a line with more words after it makes a row too ("... round cap and budget"). Such a row can hide an
    older bare one; a reader that must see that one goes through :func:`decisions`.
    """
    if isinstance(proofs, str):
        raise TypeError(f"proofs takes a collection of labels, not the string {proofs!r}")
    accepted = frozenset(proofs)
    if unknown := accepted - DECISION_PROOFS:
        raise ValueError(f"no such proof: {sorted(map(repr, unknown))}; known: {sorted(DECISION_PROOFS)}")
    rows = [d for d in decisions(task_id=task_id, kind=kind, subject=subject, conn=conn) if d.proof in accepted]
    return rows[0] if rows and rows[0].value != "reopened" else None


# --- operator overrides: the Discord message each one cites, by session ---------------------------------------------

def override_citation(payload: str | None) -> tuple[int | None, set]:
    """``(message id, sessions)`` of an ``operator_override`` event. No id: it cited none, or cannot be read."""
    from hermes_cli.kanban_db import _json_dict, ruling_msg_id

    said = _json_dict(payload)
    by = said.get("by_sessions")
    return ruling_msg_id(str(said.get("reason") or "")), {s for s in by if isinstance(s, str)} if isinstance(by, list) else set()


def record_override(conn: sqlite3.Connection, task_id: str, payload: str | None, now: int, *,
                    by_actor: str | None = None, proof: str = "session") -> None:
    """What makes it the home's ruling is the session it came from, so ``subject`` is the session. Safe to repeat.
    A live override that cites what a rebuild wrote takes the row over: an undo of the rebuild must leave it.
    ``by_actor``: the event's writer. A rebuild and a replay have only the name that the payload gives."""
    def rows() -> None:
        from hermes_cli.kanban_db import _json_dict

        cited, by = override_citation(payload)
        who = str(by_actor or _json_dict(payload).get("by_profile") or "unknown")
        for session in sorted(by) if cited is not None else ():
            if proof != "rebuilt":
                conn.execute("UPDATE decisions SET by_actor = ?, proof = ?, created_at = ? WHERE task_id = ? AND "
                             "kind = 'override' AND subject = ? AND source_msg = ? AND proof = 'rebuilt'",
                             (who, proof, now, task_id, session, str(cited)))
            conn.execute("INSERT INTO decisions (task_id, kind, subject, value, by_actor, proof, source_msg, created_at) "
                         "SELECT ?, 'override', ?, 'cited', ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM decisions WHERE "
                         "task_id = ? AND kind = 'override' AND subject = ? AND source_msg = ?)",
                         (task_id, session, who, proof, str(cited), now, task_id, session, str(cited)))
    rec.write(conn, "decisions", rows)


def restore_override(conn: sqlite3.Connection, task_id: str, payload: str | None, at: int) -> bool:
    """The row of an override that a journal replay restored, as the live write made it: only that one writes such a line.
    False when it failed: a derived row must never cost a recovery the event."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone():
        return True   # a snapshot from before the records
    conn.execute("SAVEPOINT override_record")
    try:
        with rec.replay_as("session", copy=True):   # in this transaction, whatever the switches say
            record_override(conn, task_id, payload, at)
    except Exception as exc:  # health: allow BLE001 -- logged, and the caller counts it
        conn.execute("ROLLBACK TO override_record")
        rec.failed("decisions", exc, "journal replay")
        return False
    finally:
        conn.execute("RELEASE override_record")
    return True


def newest_override(conn: sqlite3.Connection, task_id: str, sessions: set) -> int | None:
    return max((int(d.source_msg) for d in decisions(task_id=task_id, kind="override", conn=conn)
                if d.subject in sessions and d.source_msg), default=None)


_EDITED = "Edited in Linear: "
_SEND_BACK = re.compile(r"^ {0,3}changes requested \(")
_OVERRIDE = re.compile(r"OPERATOR (?:CUT RULING|OVERRIDE)\b(?!\s*:\s*(?i:round cap))")
_WAIVER = re.compile(r"(?:fixes-main-red|ungraded-run|never-run-list-add):\s*(\S+)")
_DISCORD = re.compile(r"\b(?:discord(?:\.com/channels/\d+/\d+/|\s+(?:msg|message(?: id)?)?)|msg)[: #]*(\d{17,20})\b", re.I)


@dataclass(frozen=True)
class Comment:
    author: str
    proof: str
    run_id: int | None
    grant_id: str | None
    lines: list[tuple[str, str, str, str]]
    edit: str | None
    home_citation: int | None = None


def _unwrap(line: str) -> str:
    # Operator reasons may contain parentheses, even a nested "):". Stop at the outer delimiter.
    if start := _SEND_BACK.match(line):
        depth = 1
        for i in range(start.end(), len(line)):
            if line[i] == "(":
                depth += 1
            elif line[i] == ")":
                depth -= 1
                if not depth:
                    if line.startswith("):", i):
                        return line[i + 2:].removeprefix(" ")
                    break
    return line


def _parse(line: str) -> tuple[str, str, str] | None:
    if re.match(r"OPERATOR OVERRIDE: round cap\b", line):
        return "round_cap", "card", "lifted"
    if _OVERRIDE.match(line):
        return "ruling", "card", "answered"
    if match := _WAIVER.match(line):
        return "waiver", match[1], "waived"
    return None


def _opening(body: str) -> list[tuple[str, str, str, str]]:
    """The markers that count only at the start of the whole comment, as their write gates and text readers judge
    them. On a later line they are a quote."""
    from hermes_cli.kanban_db import MODEL_FORCE_COMMENT_PREFIX, MODEL_FORCE_PAIR_PREFIX, _is_ruling_answer
    from hermes_cli.model_policy import FLAGSHIP_OVERRIDE_COMMENT_PREFIX

    line, *below = (text.strip() for text in body.strip().split("\n"))
    if line.casefold().startswith(FLAGSHIP_OVERRIDE_COMMENT_PREFIX):
        return [("model_route", "flagship", "allowed", line)]
    if line.startswith(MODEL_FORCE_COMMENT_PREFIX):
        rest = line[len(MODEL_FORCE_COMMENT_PREFIX):].strip()
        # The first word, unless the kernel's last line says that the id goes on: after a hand-written pair comes prose.
        last = below[-1] if below else ""
        pair = last.removeprefix(MODEL_FORCE_PAIR_PREFIX).strip()
        if not (last.startswith(MODEL_FORCE_PAIR_PREFIX) and rest.startswith(pair + " ")):
            pair = rest.split(" ", 1)[0]
        return [("model_route", pair, "allowed", line)] if pair else []
    return [("ruling", "card", "answered", line)] if _is_ruling_answer(line) else []


def _edit_opening(text: str) -> list[tuple[str, str, str, str]]:
    # No write gate judged an edit as a flagship override, so it cannot carry one.
    return [found for found in _opening(text) if found[1] != "flagship"]


def opens_its_comment(conn: sqlite3.Connection, row: Decision) -> bool:
    """Does the row's marker open its source comment? An older build also recorded the ones quoted on a later line."""
    source = conn.execute("SELECT body FROM task_comments WHERE id=?", (row.comment_id,)).fetchone()
    if source is None:
        return False
    found = _opening(source[0])
    if source[0].startswith(_EDITED):
        found = _edit_opening(source[0][len(_EDITED):])
    return any((kind, line) == (row.kind, row.reason) and (kind != "model_route" or subject == row.subject)
               for kind, subject, _, line in found)


def _lines(body: str) -> list[tuple[str, str, str, str]]:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    prose = [_unwrap(line) for line in lines]
    found = {}
    for i, line in enumerate(prose):
        parsed = None if line.expandtabs(4).startswith("    ") else _parse(line.strip())
        # "changes requested (...): OPERATOR OVERRIDE: one more round" orders work. It is not a ruling that stops it.
        if parsed and not (parsed[0] == "ruling" and line != lines[i]):
            found[i] = (*parsed, line.strip())
    # Use CommonMark block boundaries, not the landing gate's stop-at-first-container rule. Only for a comment with a
    # marker in it: without the parser the write of such a comment is refused (in shadow: no row), and of no other.
    if found and any(marker in body for marker in ("```", "~~~", ">")):
        from markdown_it import MarkdownIt   # slow to import, and few comments get here

        # A wrapped bare fence can open a block, but inside one it is literal text,
        # never a closer. An info string makes that distinction for CommonMark.
        markdown = [line + " example" if line != raw and re.fullmatch(r" {0,3}(?:`{3,}|~{3,})[ \t]*", line)
                    else line for raw, line in zip(lines, prose)]
        for token in MarkdownIt().disable("inline").parse("\n".join(markdown)):
            if token.type in ("fence", "code_block", "blockquote_open") and token.map:
                for i in range(*token.map):
                    found.pop(i, None)
    return list(found.values())


def read_comment(author: str, body: str, *, run_id: int | None, grant_id: str | None) -> Comment | None:
    """Preserve indentation before storage strips it. Resolve caller proof before taking the board lock."""
    def read() -> Comment | None:
        found = _opening(body) + _lines(body)
        edit = body[len(_EDITED):] if body.startswith(_EDITED) else None
        if body.startswith("Withdrawn in Linear: comment "):
            edit = ""
        from hermes_cli.kanban_db import _HOME_RULING_COMMENT_RE, ruling_msg_id

        # Precedence and answering a block are independent. Only msg citations
        # on home markers participate; Discord-only references remain audit data.
        home = bool(_HOME_RULING_COMMENT_RE.search(body))
        citation = ruling_msg_id(body) if home else None
        if citation is not None:
            found.append(("ruling", "home", "cited", str(citation)))
        if not found and edit is None:
            return None
        # Human send-backs link to the review run too. Only independent operator proof can supersede that link.
        proof = rec.comment_proof(author, run_id=None, grant_id=grant_id)
        if run_id is not None and proof not in ("operator", "grant"):
            proof = "worker_run"
        return Comment(author, proof, run_id, grant_id, found, edit, citation)

    return rec.prepare("decisions", read)


def record_send_back(conn: sqlite3.Connection, task_id: str, author: str, body: str, run_id: int,
                     comment_id: int | None, now: int) -> None:
    """The rulings in the coverage comment of a send-back."""
    said = read_comment(author, body, run_id=run_id, grant_id=None)
    if said is not None and said.proof == "operator" and conn.execute(
            "SELECT actor_proof FROM task_comments WHERE id = ?", (comment_id,)).fetchone()[0] == "none":
        # The dashboard's process holds the proof, not the name it passes on: as the comment's stamp has it.
        said = replace(said, proof="unverified")
    record_comment(conn, task_id, said, comment_id, now)


def record_comment(conn: sqlite3.Connection, task_id: str, comment: Comment | None, comment_id: int | None, now: int) -> None:
    if comment is None:
        return

    def source_lines():
        # Only the importer's external map can identify a revision, not a pasted annotation.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='linear_in_comments'").fetchone():
            row = conn.execute("SELECT comment_id FROM linear_in_comments WHERE task_id=? AND local_id=? AND external=1",
                               (task_id, comment_id)).fetchone()
            if row and (match := re.fullmatch(r"([^:]+):[0-9]+:([0-9a-f]{32}|withdrawn)", row[0])):
                return ([] if match[2] == "withdrawn" else _edit_opening(comment.edit) + _lines(comment.edit)), match[1]
        return comment.lines, None

    source = rec.prepare("decisions", source_lines) if comment.edit is not None else (comment.lines, None)
    if source is None:
        return
    lines, remote = source
    if not lines and not remote:
        return

    def subject_at_write() -> str:
        from hermes_cli.kanban_db import _BLOCK_REASON_EVENTS

        if any(kind == "ruling" for kind, *_ in lines):
            until, bound = "", ()
            if rec._replay_proof.get():
                # A replayed comment answers the block of its own time, not today's. Its own event gives the order
                # within a second; a comment whose event names no comment has only its time.
                own = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id=? AND kind='commented' "
                                   "AND json_valid(payload) AND json_extract(payload,'$.comment_id')=?",
                                   (task_id, comment_id)).fetchone()[0]
                until, bound = (" AND id<?", (own,)) if own is not None else (" AND created_at<=?", (now,))
            block = conn.execute(f"SELECT MAX(id) FROM task_events WHERE task_id=? AND kind IN (?,?){until}",
                                 (task_id, *_BLOCK_REASON_EVENTS, *bound)).fetchone()[0]
            if block is not None:
                return str(block)
        return "card"

    block = rec.prepare("decisions", subject_at_write)
    if block is None:
        return

    def write() -> None:
        if remote:
            # The thread keeps the audit notes. Project only the current remote text,
            # including when an edit removes every marker or the comment was deleted.
            conn.execute("DELETE FROM decisions WHERE task_id=? AND comment_id IN ("
                         "SELECT local_id FROM linear_in_comments WHERE task_id=? AND external=1 AND local_id < ? "
                         "AND (comment_id=? OR instr(comment_id, ? || ':')=1))",
                         (task_id, task_id, comment_id, remote, remote))
        for kind, subject, value, reason in lines:
            # A line's own citation is its source; a home ruling without one takes the comment's.
            cited = [reason] if (kind, value) == ("ruling", "cited") else _DISCORD.findall(reason)
            if not cited and kind == "ruling" and comment.home_citation is not None:
                cited = [str(comment.home_citation)]
            source_msg = max(cited, key=int, default=None)
            conn.execute("INSERT INTO decisions (task_id, kind, subject, value, reason, by_actor, proof, source_msg, "
                         "comment_id, grant_id, run_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (task_id, kind, block if kind == "ruling" and subject == "card" else subject, value, reason, comment.author,
                          comment.proof, source_msg, comment_id, comment.grant_id, comment.run_id, now))

    def atomic() -> None:
        from hermes_cli.kanban_db_connect import write_txn

        # A1 gives shadow its own transaction after commit. Keep all lines of this comment in one savepoint.
        with write_txn(conn, allow_nested=True):
            write()

    rec.write(conn, "decisions", atomic)