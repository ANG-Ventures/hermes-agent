"""Linear backend: the operator's release of ONE text the secret redactor refuses by mistake (t_a8b33652).

The runtime redactor changes card text that only looks like a credential (a placeholder, a hash, an example key); such
a text is refused ``egress:secret_pattern:<field>`` and holds its card. :func:`triage` lists those texts of the
migration set without printing any of them; :func:`release` records the operator's decision that one of them is a
false match.

* **Bound to the exact text.** A release is one row per (kind, key, field) with the sha256 of the text as it is sent.
  :func:`released` compares it at every send; the first flush that sees another text deletes the row (:func:`settle`),
  so the old text coming back is refused again. There is no board-wide switch, pattern list or config key.
* **Never a known secret.** ``agent.redact.known_secret_refusal`` must find no value of any secret store in the text,
  at the release and again at every send, and fails closed when a store cannot be read. A text a process refused while
  it knew one of its values is also written down by hash (:data:`KNOWN_TABLE`): no release of it is ever recorded or
  honoured, also in a process that does not know the value, or after the value left the store.
* **Kept.** Both tables stay live across ``linear-unenrol``, a re-enrol and a rebuild, like ``kanban_linear_out_secret``.

Named limits: an edit and its exact undo with no flush in between are not seen (the text is byte for byte the approved
one). A value that left the op cache before any process refused a text holding it is not known to anyone. The title
and body of a card taken in from a person's Linear issue cannot be released: their Linear side is judged on its own.
"""
from __future__ import annotations

import re
import sqlite3
import time
from typing import Any, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap

TABLE = "kanban_linear_out_secret_release"
KNOWN_TABLE = "kanban_linear_out_secret_known"
SCHEMA = (f"CREATE TABLE IF NOT EXISTS {TABLE} (kind TEXT NOT NULL, key TEXT NOT NULL, field TEXT NOT NULL,"
          " hash TEXT NOT NULL, operator TEXT NOT NULL, reason TEXT NOT NULL, released_at INTEGER NOT NULL,"
          " PRIMARY KEY (kind, key, field))")
KNOWN_SCHEMA = f"CREATE TABLE IF NOT EXISTS {KNOWN_TABLE} (hash TEXT PRIMARY KEY)"
MIN_REASON = 20
RELEASED, REFUSED = "released", "refused"
_FIELD = re.compile(r"(title|body)|(comment|author):([1-9][0-9]{0,17})")


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def _known(conn: sqlite3.Connection, digest: str) -> bool:
    return _has(conn, KNOWN_TABLE) and conn.execute(
        f"SELECT 1 FROM {KNOWN_TABLE} WHERE hash = ?", (digest,)).fetchone() is not None


def _mark_known(conn: sqlite3.Connection, digest: str) -> None:
    if not _known(conn, digest):
        with kb.write_txn(conn):
            conn.execute(KNOWN_SCHEMA)
            conn.execute(f"INSERT OR IGNORE INTO {KNOWN_TABLE} (hash) VALUES (?)", (digest,))


def note_refused(conn: sqlite3.Connection, text: Optional[str]) -> None:
    """A text just refused: when this process knows a value in it, no process may ever release it."""
    from agent.redact import holds_known_secret
    from hermes_cli.kanban_linear_out import text_hash
    if text and holds_known_secret(text):
        _mark_known(conn, text_hash(text))


def released(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> bool:
    """THE one question the send path asks: did the operator release exactly this text, and is it still free of every
    known secret value. Read only."""
    from agent.redact import known_secret_refusal
    from hermes_cli.kanban_linear_out import text_hash
    if conn is None or not isinstance(text, str) or not _has(conn, TABLE):
        return False
    row = conn.execute(f"SELECT hash FROM {TABLE} WHERE kind = ? AND key = ? AND field = ?", (kind, key, field)).fetchone()
    digest = text_hash(text)
    return row is not None and row[0] == digest and not _known(conn, digest) and not known_secret_refusal(text)


def settle(conn: sqlite3.Connection, kind: str, key: str, texts: dict) -> set:
    """The fields of ``texts`` (the key's current ones) a release covers now. A release whose text changed is deleted;
    one whose text turned out to hold a known value is barred for good."""
    from agent.redact import KNOWN_SECRET, known_secret_refusal
    from hermes_cli.kanban_linear_out import text_hash
    if not _has(conn, TABLE):
        return set()
    good = set()
    for field, digest in conn.execute(f"SELECT field, hash FROM {TABLE} WHERE kind = ? AND key = ?", (kind, key)).fetchall():
        if field not in texts:
            continue
        if text_hash(texts[field]) != digest:
            with kb.write_txn(conn):
                conn.execute(f"DELETE FROM {TABLE} WHERE kind = ? AND key = ? AND field = ? AND hash = ?",
                             (kind, key, field, digest))
        elif known_secret_refusal(texts[field] or "") == KNOWN_SECRET:
            _mark_known(conn, digest)
        elif released(conn, kind, key, field, texts[field]):
            good.add(field)
    return good


def _text(conn: sqlite3.Connection, card: str, kind: str, key: str, field: str) -> Optional[str]:
    """The current local text of the field exactly as a send carries it; None: no such text on ``card``."""
    from hermes_cli import kanban_linear_out as lo
    try:
        state = cap._state(conn, kind, key)
    except sqlite3.OperationalError:   # a board never enrolled has no table of retained comments
        return None
    if state is None or (kind == "comment" and state["task_id"] != card):
        return None
    if kind == "card":
        return lo._text_values({f: state.get(f) for f in lo.TEXT_FIELDS})[field]
    return state["body" if field == "comment" else "author"]


def release(conn: sqlite3.Connection, card: str, field: str, *, reason: str, operator: str) -> dict:
    """Record that ``field`` of ``card`` (``title`` | ``body`` | ``comment:<id>`` | ``author:<id>``) is a false match,
    for its exact current text. Raises ``LinearOutRefused`` with a fixed code; nothing is written then."""
    from agent.redact import KNOWN_SECRET, REDACTION_UNAVAILABLE, egress_rules, known_secret_refusal, redact_for_egress
    from hermes_cli import kanban_linear_out as lo
    where = f"{card} {field}"

    def refuse(code: str, why: str) -> lo.LinearOutRefused:
        return lo.LinearOutRefused(code, f"refused: {why}; nothing released")

    token = kb._operator_token_state()
    if token != "ok":
        raise refuse("linear_operator_only", f"only the operator releases a text ({kb.OPERATOR_TOKEN_ENV} "
                                             f"{token.replace('_', ' ')})")
    if len((reason or "").strip()) < MIN_REASON:
        raise refuse("linear_release_reason", f"--reason needs at least {MIN_REASON} characters saying why it is no secret")
    match = _FIELD.fullmatch(field or "")
    if not match:
        raise refuse("linear_release_field", "--field is title, body, comment:<id> or author:<id>")
    kind, key, name = ("card", card, match[1]) if match[1] else ("comment", match[3], match[2])
    with lo.board_sync_lock(conn):
        text = _text(conn, card, kind, key, name)
        if text is None:
            raise refuse("linear_no_text", f"{where}: no such text on this board")
        if kind == "card" and _has(conn, "linear_intake_receipts") and conn.execute(
                "SELECT 1 FROM linear_intake_receipts WHERE task_id = ? AND purged_at IS NULL", (card,)).fetchone():
            raise refuse("linear_native_text", f"{where}: the card came from a person's Linear issue")
        digest, rules, why = lo.text_hash(text), egress_rules(text), known_secret_refusal(text)
        # refused by a process that knew a value this one does not (E1): no pattern to call false here
        remembered = _has(conn, "kanban_linear_out_secret") and conn.execute(
            "SELECT 1 FROM kanban_linear_out_secret WHERE hash = ?", (digest,)).fetchone()
        if why == KNOWN_SECRET or _known(conn, digest) or (remembered and not rules):
            raise refuse("linear_known_secret", f"{where} holds a value a secret store knows; it is never releasable, "
                                                "edit the text")
        if why or redact_for_egress(text) == REDACTION_UNAVAILABLE:
            raise refuse("linear_secret_store_unreadable", f"{where}: the secret stores or the redactor cannot be read "
                                                           "here, so the text cannot be shown to hold no real secret")
        if not rules:
            raise refuse("linear_not_refused", f"{where}: the redactor does not change this text")
        with kb.write_txn(conn):
            conn.execute(SCHEMA)
            conn.execute(f"INSERT OR REPLACE INTO {TABLE} (kind, key, field, hash, operator, reason, released_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (kind, key, name, digest, operator, reason.strip(), int(time.time())))
    return {"card": card, "field": field, "rules": list(rules), "length": len(text)}


def triage(copy: sqlite3.Connection) -> list[dict]:
    """Every text of the migration set the redactor would change or a process already refused:
    ``{card, field, rules, length, state}``, never any part of the text. ``copy`` is a disposable clone of the board
    (``kanban_db_connect.linear_dry_run_copy``): a board not enrolled gets a fresh enrollment's cohort in it."""
    from agent.redact import egress_rules
    from hermes_cli import kanban_linear_out as lo
    with kb.write_txn(copy):
        if lo._owner_row(copy) is None:
            copy.execute("CREATE TABLE IF NOT EXISTS kanban_linear_out_excluded (card TEXT PRIMARY KEY)")
            cap.seed_linear_exclusions(copy)
        if not _has(copy, "kanban_capture_retained"):
            copy.execute(next(s for s in cap._SCHEMA if "kanban_capture_retained" in s))
        source, excluded = cap.checkpoint_projection(copy), lo.excluded_cards(copy)
    came_in = {r[0] for r in copy.execute("SELECT local_id FROM linear_in_comments WHERE external = 1")} \
        if _has(copy, "linear_in_comments") else set()
    refused = {r[0] for r in copy.execute("SELECT hash FROM kanban_linear_out_secret")} \
        if _has(copy, "kanban_linear_out_secret") else set()
    texts = []   # (card, --field, kind, key, field, text)
    for card, title, body in source.cards:
        if card not in excluded:
            for name, text in lo._text_values({"title": title, "body": body}).items():
                texts.append((card, name, "card", card, name, text))
    for cid, card, body, author, _created in source.comments:
        if card not in excluded and cid not in came_in:
            texts += [(card, f"comment:{cid}", "comment", str(cid), "comment", body),
                      (card, f"author:{cid}", "comment", str(cid), "author", author)]
    out = []
    for card, label, kind, key, field, text in texts:
        rules = list(egress_rules(text or "")) or (["refused_earlier"] if lo.text_hash(text) in refused else [])
        if rules:
            out.append({"card": card, "field": label, "rules": rules, "length": len(text),
                        "state": RELEASED if released(copy, kind, key, field, text) else REFUSED})
    return sorted(out, key=lambda t: (t["card"], t["field"]))
