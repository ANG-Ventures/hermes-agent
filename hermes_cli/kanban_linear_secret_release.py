"""Linear backend: the operator's release of ONE text the secret redactor refuses by mistake (t_a8b33652).

The runtime redactor changes card text that only looks like a credential (a placeholder, a hash, an example key); such
a text is refused ``egress:secret_pattern:<field>`` and holds its card. :func:`triage` lists those texts of the
migration set without printing any of them; :func:`release` records the operator's decision that one of them is a
false match.

* **Bound to the exact text.** A release is one row per (kind, key, field) with the sha256 of the text as it is sent.
  :func:`released` compares it at every send; the first flush that sees another text deletes the row (:func:`settle`),
  so the old text coming back is refused again. There is no board-wide switch, pattern list or config key.
* **Never a known secret.** :func:`verdict` is the one answer for every text about to leave, the same in every process
  of the host: a text holding a known secret value (``agent.redact.known_secret_classes``: what the vault's own policy
  calls a secret, not a value merely served to a session) never leaves, released or not, and none leaves while the
  secret stores cannot be read. A text refused for such a value is also written down by hash (:data:`KNOWN_TABLE`): it
  stays refused in a process that does not know the value, and after the value left the store.
* **Kept.** Both tables stay live across ``linear-unenrol``, a re-enrol and a rebuild, like ``kanban_linear_out_secret``.
* **One basis per batch.** The stores are read once per flush batch (:func:`one_store_reading`), not per text and not per
  run: a value stored while a long run is under way is known to the batch after it.

Named limits: an edit and its exact undo with no flush in between are not seen (the text is byte for byte the approved
one). A value that left the op cache before any process refused a text holding it is not known to anyone, and a row of
``kanban_linear_out_secret`` written before R1 for a credential only its own process had registered does not say so.
The title and body of a card taken in from a person's Linear issue cannot be released: their Linear side is judged on
its own.
"""
from __future__ import annotations

import re
import sqlite3
import time
from typing import Any, Callable, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap

TABLE = "kanban_linear_out_secret_release"
KNOWN_TABLE = "kanban_linear_out_secret_known"
SCHEMA = (f"CREATE TABLE IF NOT EXISTS {TABLE} (kind TEXT NOT NULL, key TEXT NOT NULL, field TEXT NOT NULL,"
          " hash TEXT NOT NULL, operator TEXT NOT NULL, reason TEXT NOT NULL, released_at INTEGER NOT NULL,"
          " PRIMARY KEY (kind, key, field))")
KNOWN_SCHEMA = f"CREATE TABLE IF NOT EXISTS {KNOWN_TABLE} (hash TEXT PRIMARY KEY)"
MIN_REASON = 20
RELEASED, REFUSED = "released", "refused"
PATTERN, UNREADABLE = "secret_pattern", "secret_store_unreadable"   # the two codes of :func:`verdict`
_FIELD = re.compile(r"(title|body)|(comment|author):([1-9][0-9]{0,18})")   # a comment id is an SQLite integer


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is not None


def known(conn: Optional[sqlite3.Connection], digest: str) -> bool:
    """A text of this hash was refused for a known secret value in it: barred for good."""
    return conn is not None and _has(conn, KNOWN_TABLE) and conn.execute(
        f"SELECT 1 FROM {KNOWN_TABLE} WHERE hash = ?", (digest,)).fetchone() is not None


def _mark_known(conn: sqlite3.Connection, digest: str) -> None:
    if not known(conn, digest):
        with kb.write_txn(conn):
            conn.execute(KNOWN_SCHEMA)
            conn.execute(f"INSERT OR IGNORE INTO {KNOWN_TABLE} (hash) VALUES (?)", (digest,))


def one_store_reading():
    """A block whose texts are all judged on one reading of the secret stores: one batch of a flush, one checkpoint."""
    from agent.redact import one_store_reading as block
    return block()


def verdict(text: str, released: Optional[Callable[[], bool]] = None) -> str:
    """THE secret decision for one text about to leave: '' it may, else :data:`PATTERN` (a known secret value, or a
    pattern match the operator has not ``released``; no release covers a redactor that fails) or :data:`UNREADABLE`.
    No session of the asking process counts."""
    from agent.redact import REDACTOR_FAILED, egress_rules, known_secret_classes
    classes = known_secret_classes(text)
    if classes is None:
        return UNREADABLE
    rules = () if classes else egress_rules(text)
    return PATTERN if classes or rules == REDACTOR_FAILED or (rules and not (released and released())) else ""


def note_refused(conn: sqlite3.Connection, text: Optional[str], sent: Optional[str] = None) -> None:
    """A text just refused: when it holds a known secret value in the form that leaves (``sent``, default ``text``), no
    process may ever release or send it, in either form."""
    from agent.redact import known_secret_classes
    from hermes_cli.kanban_linear_out import text_hash
    if text and known_secret_classes(sent or text):
        for form in {text, sent or text}:
            _mark_known(conn, text_hash(form))


def released(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> bool:
    """THE one question the send path asks: did the operator release exactly this text, and is it still free of every
    known secret value. Read only."""
    from agent.redact import known_secret_classes
    from hermes_cli.kanban_linear_out import text_hash
    if conn is None or not isinstance(text, str) or not _has(conn, TABLE):
        return False
    row = conn.execute(f"SELECT hash FROM {TABLE} WHERE kind = ? AND key = ? AND field = ?", (kind, key, field)).fetchone()
    digest = text_hash(text)
    return row is not None and row[0] == digest and not known(conn, digest) and known_secret_classes(text) == ()


def remembered_secret(conn: sqlite3.Connection, kind: str, key: str, field: str, digest: str) -> bool:
    """E1, read only: a secret_pattern refusal of exactly this text is written down (an author label by its value)."""
    return _has(conn, "kanban_linear_out_secret") and conn.execute(
        "SELECT 1 FROM kanban_linear_out_secret WHERE kind = ? AND field = ? AND hash = ? AND (key = ? OR field = 'author')",
        (kind, field, digest, key)).fetchone() is not None


def _secret_remembered(conn: sqlite3.Connection, rev: Any, texts: dict, sent: Any = None) -> str:
    """E1: the secret_pattern refusal of a text of ``rev`` about to be sent that was refused before ('' when none). A
    row is judged again by :func:`verdict` (R1, t_a8b33652), which does not depend on the
    process: it goes when its field now holds a different text or the unchanged text may leave, else it stays. A text
    recorded as holding a known secret value stays refused whatever the stores hold now, and one the operator released
    is not held. ``sent()``: ``texts`` in the form a send carries (default: as they are)."""
    from hermes_cli import kanban_linear_out as lo
    passed = settle(conn, rev.kind, rev.key, texts)
    hashes = {f: lo.text_hash(t) for f, t in texts.items() if t}
    hit, stale = [f for f, digest in hashes.items() if known(conn, digest)], []
    # Author labels recur across comments: their rows are kept, and looked up, by value.
    rows = conn.execute("SELECT key, field, hash FROM kanban_linear_out_secret WHERE kind = ? AND "
                        "((key = ? AND field != 'author') OR (field = 'author' AND hash = ?))",
                        (rev.kind, rev.key, hashes.get("author"))).fetchall() if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kanban_linear_out_secret'").fetchone() else []
    judged = sent() if rows and sent else texts
    for key, field, digest in rows:
        if hashes.get(field) != digest or (field not in hit and field not in passed and not verdict(judged[field])):
            stale.append((rev.kind, key, field))
        elif field not in hit and field not in passed:
            note_refused(conn, texts[field], judged[field])
            hit.append(field)
    if stale:
        with kb.write_txn(conn):
            conn.executemany("DELETE FROM kanban_linear_out_secret WHERE kind = ? AND key = ? AND field = ?", stale)
    return f"{rev.kind} {rev.key}: {lo.SECRET_PATTERN_EGRESS}{hit[0]}" if hit else ""


def _secret_remember(conn: sqlite3.Connection, rev: Any, texts: dict, refused: str, sent: Any = None) -> str:
    """E1: a secret_pattern refusal of one of ``texts`` is written down (see ``kanban_linear_out.SECRET_SCHEMA``); ``refused`` back.
    ``sent``: as in :func:`_secret_remembered`."""
    from hermes_cli import kanban_linear_out as lo
    field = refused.rpartition(lo.SECRET_PATTERN_EGRESS)[2] if lo.SECRET_PATTERN_EGRESS in refused else None
    if field in texts:
        with kb.write_txn(conn):
            conn.execute(lo.SECRET_SCHEMA)   # a board enrolled before E1 gets the table on its first refusal
            digest = lo.text_hash(texts[field])
            conn.execute("INSERT OR REPLACE INTO kanban_linear_out_secret (kind, key, field, hash) VALUES (?, ?, ?, ?)",
                         (rev.kind, digest if field == "author" else rev.key, field, digest))
        note_refused(conn, texts[field], sent()[field] if sent else None)
    return refused


def settle(conn: sqlite3.Connection, kind: str, key: str, texts: dict) -> set:
    """The fields of ``texts`` (the key's current ones) a release covers now. A release whose text changed is deleted;
    one whose text turned out to hold a known value is barred for good."""
    from agent.redact import known_secret_classes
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
        elif known_secret_classes(texts[field] or ""):
            _mark_known(conn, digest)
        elif released(conn, kind, key, field, texts[field]):
            good.add(field)
    return good


def _native(conn: sqlite3.Connection, card: str) -> bool:
    """The card came from a person's Linear issue: its title and body are bound to the intake receipt."""
    return _has(conn, "linear_intake_receipts") and conn.execute(
        "SELECT 1 FROM linear_intake_receipts WHERE task_id = ? AND purged_at IS NULL", (card,)).fetchone() is not None


def native_bound(conn: sqlite3.Connection, card: str) -> bool:
    """:func:`_native`, and that person's issue is the one the card is sent to."""
    return _native(conn, card) and conn.execute(
        "SELECT 1 FROM linear_intake_receipts r JOIN kanban_linear_out_sent s ON s.kind = 'card' AND s.key = r.task_id "
        "AND s.remote_id = r.issue_id WHERE r.task_id = ? AND r.purged_at IS NULL", (card,)).fetchone() is not None


def _as_sent(conn: sqlite3.Connection, card: str, title: Any, body: Any) -> tuple:
    """``(title, body)`` in the form sync judges: of a card taken in from Linear, the receipt's own text."""
    from hermes_cli.kanban_linear_transport import LocalWire
    row = conn.execute("SELECT workspace_id, team_id FROM linear_intake_receipts WHERE task_id = ? AND purged_at IS NULL",
                       (card,)).fetchone() if _native(conn, card) and _has(conn, "kanban_linear_out_sent") else None
    return LocalWire(conn, *row)._wire(card, title, body) if row else (title, body)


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
    for its exact current text. Raises ``LinearOutRefused`` with a fixed code; nothing is written then, but for the hash
    of a text found to hold a known secret value."""
    from agent.redact import REDACTOR_FAILED, egress_rules, known_secret_classes
    from hermes_cli import kanban_linear_mask as km, kanban_linear_out as lo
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
    if not match or int(match[3] or 0) >= 2 ** 63:
        raise refuse("linear_release_field", "--field is title, body, comment:<id> or author:<id>")
    kind, key, name = ("card", card, match[1]) if match[1] else ("comment", match[3], match[2])
    with lo.board_sync_lock(conn):
        text = _text(conn, card, kind, key, name)
        if text is None:
            raise refuse("linear_no_text", f"{where}: no such text on this board")
        if kind == "card" and _native(conn, card):
            raise refuse("linear_native_text", f"{where}: the card came from a person's Linear issue")
        digest, rules, classes = lo.text_hash(text), egress_rules(text), known_secret_classes(text)
        if classes or known(conn, digest):
            _mark_known(conn, digest)
            raise refuse("linear_known_secret", f"{where} holds a value a secret store knows; it is never releasable, "
                                                "edit the text")
        if classes is None or rules == REDACTOR_FAILED:
            raise refuse("linear_secret_store_unreadable", f"{where}: the secret stores or the redactor cannot be read "
                                                           "here, so the text cannot be shown to hold no real secret")
        masked = km.sent_form(conn, kind, key, name, text) != text
        if not (rules or masked or km.carried(conn, kind, key, name, text)):
            raise refuse("linear_not_refused", f"{where}: no secret pattern matches this text")
        if kind == "comment" and masked:
            raise refuse("linear_text_masked", f"{where} goes to Linear in its masked form, and a comment there is never "
                                               "changed")
        with kb.write_txn(conn):
            if kind == "card":
                km.unmask(conn, card, name, text)
            conn.execute(SCHEMA)
            conn.execute(f"INSERT OR REPLACE INTO {TABLE} (kind, key, field, hash, operator, reason, released_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (kind, key, name, digest, operator, reason.strip(), int(time.time())))
    return {"card": card, "field": field, "rules": list(rules), "length": len(text)}


def triage(copy: sqlite3.Connection, *, keep_sent: bool = False) -> list[dict]:
    """Every text of the migration set that egress refuses, or would but for its release:
    ``{card, field, rules, known, length, state, releasable}``, never any part of the text. ``state``: released, refused, or
    masked (:mod:`hermes_cli.kanban_linear_mask`: Linear gets it up to a mark). ``known``: the classes of
    the known secret values in it (``recorded``: refused for one that is gone from the stores). ``copy`` is a disposable
    clone of the board (``kanban_db_connect.linear_dry_run_copy``): a board not enrolled gets a fresh enrollment's cohort in it
    (``keep_sent``: of a ``reenrol_continues`` board), with the moved comments that one writes back; refused as it would be
    when the archive lacks one."""
    from agent.redact import REDACTOR_FAILED, egress_rules, known_secret_classes
    from hermes_cli import kanban_comment_archive as ca, kanban_linear_mask as km, kanban_linear_out as lo
    with kb.write_txn(copy):
        if lo._owner_row(copy) is None:
            for sql in (s for s in lo._SCHEMA if "kanban_linear_out_excluded" in s or "kanban_linear_out_confirmed" in s):
                copy.execute(sql)
            keep_sent = keep_sent and _has(copy, "kanban_linear_out_sent")
            try:
                if keep_sent:
                    ca.enrol_restore(copy, None)
                cap.seed_linear_exclusions(copy, keep_sent=keep_sent)
            except ca.CommentsNotMoved as exc:
                raise lo.LinearOutRefused("linear_comments_not_restored", str(exc)) from exc
        if not _has(copy, "kanban_capture_retained"):
            copy.execute(next(s for s in cap._SCHEMA if "kanban_capture_retained" in s))
        source, excluded = cap.checkpoint_projection(copy), lo.excluded_cards(copy)
    came_in = {r[0] for r in copy.execute("SELECT local_id FROM linear_in_comments WHERE external = 1")} \
        if _has(copy, "linear_in_comments") else set()
    texts = []   # (card, --field, kind, key, field, text)
    for card, title, body in source.cards:
        if card not in excluded:
            title, body = _as_sent(copy, card, title, body)
            for name, text in lo._text_values({"title": title, "body": body}).items():
                texts.append((card, name, "card", card, name, text))
    for cid, card, body, author, _created in source.comments:
        if card not in excluded and cid not in came_in:
            texts += [(card, f"comment:{cid}", "comment", str(cid), "comment", body),
                      (card, f"author:{cid}", "comment", str(cid), "author", author)]
    out = []
    for card, label, kind, key, field, text in texts:
        rules, classes = egress_rules(text or ""), known_secret_classes(text or "")
        if classes is None:
            raise lo.LinearOutRefused("linear_secret_store_unreadable", "the secret stores cannot be read here, and "
                                                                        "every text is refused until they can")
        classes = list(classes) or (["recorded"] if known(copy, lo.text_hash(text)) else [])
        masked = not classes and km.sent_form(copy, kind, key, field, text) != text
        if rules or classes or masked or km.carried(copy, kind, key, field, text):
            judged = rules != REDACTOR_FAILED   # else no release is made or honoured
            out.append({"card": card, "field": label, "rules": list(rules), "known": classes, "length": len(text),
                        "state": km.MASKED if masked else
                                 RELEASED if judged and released(copy, kind, key, field, text) else REFUSED,
                        "releasable": judged and not classes and not (
                            _native(copy, card) if kind == "card" else masked)})
    return sorted(out, key=lambda t: (t["card"], t["field"]))
