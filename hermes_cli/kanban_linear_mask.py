"""Linear backend: the masked form of a title, body or comment that only a secret PATTERN refuses (t_1e895c38).

On a board with ``masked_texts: true`` such a text leaves with the matching word and the rest of its line replaced by a
numbered :data:`MARK`; the local text never changes. A text that holds a known secret value, or that any rule outside
:data:`RULES` refuses, is never masked and stays withheld whole.

* **One record per text.** :data:`TABLE` keeps, per (kind, key, field, sha256 of the full text), the exact form that is
  sent. Every send, read, comparison and checkpoint row takes the form from there (:func:`sent_form`,
  :func:`local_form`), so a changed rule cannot make our own text look like a person's edit.
* **Made at a refusal only** (:func:`make`), for a text Linear does not hold. One that is there in full stays compared
  in full.
* **A person's edit** of a masked title or body gets the hidden line ends back at the marks (:func:`imported`); a mark
  that is changed, missing or there twice holds the card.

Named limits. Withheld whole, as before: a text that already contains something that reads as a mark, one whose matching
value goes on in the next line (an open quote, a backslash), and one of a card taken in from a person's Linear issue. A
masked comment stays masked: comments in Linear are append-only. With the switch off again no new mask is made; the
recorded ones stay in use.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Optional

from hermes_cli import kanban_db as kb, kanban_linear_secret_release as sr

TABLE = "kanban_linear_out_masked"
# hidden: of a card's text, the replaced line ends, a JSON list in mark order. confirmed: read back from Linear.
SCHEMA = (f"CREATE TABLE IF NOT EXISTS {TABLE} (kind TEXT NOT NULL, key TEXT NOT NULL, field TEXT NOT NULL,"
          " hash TEXT NOT NULL, sent TEXT NOT NULL, hidden TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,"
          " PRIMARY KEY (kind, key, field, hash))")
RULES = frozenset({"assignment", "auth_header", "url_credential"})
MASKED = "masked"   # beside kanban_linear_secret_release.RELEASED and REFUSED
MARK = "(rest of line withheld {} of {} by the send filter)"
_MARK = re.compile(r"\(rest of line withheld ([0-9]+) of ([0-9]+) by the send filter\)")
# A value that goes on in the next line (an open quote, a backslash), where the line rules do not see the rest of it.
_OPEN = re.compile(r"""[=:]\s*(["'])(?:(?!\1).)*$|\S\\$""")
_HEAD = 6   # the redactor's own mask leaves up to this many characters of a value readable (agent.redact._mask_token)
CHANGED = "mask_mark_changed_in_linear"   # the hold reason of a person's edit that changed or removed a mark


def _judged(text: str) -> str:
    """What the pattern rules make of ``text``, as ``agent.redact.egress_rules`` asks them."""
    from agent import redact
    judging = redact._JUDGING.set(True)
    try:
        return redact.redact_for_egress(text)
    finally:
        redact._JUDGING.reset(judging)


def _cut(line: str, judged: str) -> int:
    """Where the matching word of ``line`` starts; 0 (the whole line) when that would leave a backtick open."""
    at = next((i for i, (a, b) in enumerate(zip(line, judged)) if a != b), min(len(line), len(judged)))
    at = max(0, at - _HEAD)
    while at and not line[at - 1].isspace():
        at -= 1
    return 0 if line[:at].count("`") % 2 else at


def _marked(lines: list, cuts: dict) -> list:
    number = {n: i for i, n in enumerate(sorted(cuts), 1)}
    return [line[:cuts[n]] + MARK.format(number[n], len(cuts)) if n in cuts else line for n, line in enumerate(lines)]


def mask(text: str) -> Optional[tuple]:
    """``(masked form, hidden line ends)``, or None: nothing matches, it may not be masked, or masking is not enough."""
    from agent.redact import egress_rules, known_secret_classes
    rules = egress_rules(text)
    if not rules or not RULES.issuperset(rules) or known_secret_classes(text) != () or _MARK.search(text):
        return None
    lines, cuts = text.split("\n"), {}
    for whole in (False, True):   # from the matching word on; then, where a rule still matches, the whole line
        now = _marked(lines, cuts)
        judged = _judged("\n".join(now)).split("\n")
        if len(judged) != len(lines):
            return None
        cuts.update({n: 0 if whole else _cut(a, b) for n, (a, b) in enumerate(zip(now, judged)) if a != b})
    sent = "\n".join(_marked(lines, cuts))
    if any(_OPEN.search(lines[n].rstrip("\r")) for n in cuts if n + 1 < len(lines)):
        return None
    if egress_rules(sent) or known_secret_classes(sent) != ():
        return None
    return sent, [lines[n][cuts[n]:] for n in sorted(cuts)]


def _restored(text: str, hidden: list) -> Optional[str]:
    """``text`` with each hidden line end back at its mark; None unless every mark is there exactly once."""
    marks = _MARK.findall(text)
    if sorted(marks) != sorted((str(n), str(len(hidden))) for n in range(1, len(hidden) + 1)):
        return None
    return _MARK.sub(lambda m: hidden[int(m[1]) - 1], text)


def _records(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str) -> dict:
    """``{hash of the full text: (sent, hidden)}``."""
    if conn is None or not sr._has(conn, TABLE):
        return {}
    return {h: (sent, json.loads(hidden)) for h, sent, hidden in conn.execute(
        f"SELECT hash, sent, hidden FROM {TABLE} WHERE kind = ? AND key = ? AND field = ?", (kind, key, field))}


def _record(conn: sqlite3.Connection, kind: str, key: str, field: str, text: str, sent: str, hidden: list) -> None:
    from hermes_cli.kanban_linear_out import text_hash
    with kb.write_txn(conn):
        conn.execute(SCHEMA)
        conn.execute(f"INSERT INTO {TABLE} (kind, key, field, hash, sent, hidden) VALUES (?, ?, ?, ?, ?, ?)",
                     (kind, key, field, text_hash(text), sent, json.dumps(hidden if kind == "card" else [])))


def sent_form(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> Any:
    """``text`` as Linear is sent it: its recorded masked form, else itself. Read only, no rule is asked."""
    from hermes_cli.kanban_linear_out import text_hash
    if not isinstance(text, str) or not text:
        return text
    return _records(conn, kind, key, field).get(text_hash(text), (text,))[0]


def outgoing(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> Any:
    """:func:`sent_form` for egress to judge before a send: the full text when it holds a known secret value by now, so
    that nothing of it is sent."""
    from agent.redact import known_secret_classes
    from hermes_cli.kanban_linear_out import text_hash
    form = sent_form(conn, kind, key, field, text)
    if conn is None or form == text:
        return text
    return text if sr.known(conn, text_hash(text)) or known_secret_classes(text) != () else form


def local_form(conn: Optional[sqlite3.Connection], card: str, field: str, sent: str, local: Any) -> Optional[str]:
    """The full text of ``card`` whose recorded form is exactly ``sent``, the current ``local`` one before any other;
    None: there is none."""
    from hermes_cli.kanban_linear_out import text_hash
    full = {h: _restored(sent, hidden) for h, (form, hidden) in _records(conn, "card", card, field).items()
            if form == sent}
    return full.get(text_hash(local), next(iter(full.values()), None))


def _in_linear(conn: sqlite3.Connection, kind: str, key: str, field: str, digest: str) -> bool:
    """Linear may hold this text in full: a card's of this hash was confirmed or sent, or the comment was confirmed once,
    by this enrollment or an archived one (a comment there never changes)."""
    from hermes_cli import kanban_linear_out as lo
    if kind == "card":
        return digest in lo._rows(conn, key).get(field, ())
    return any(conn.execute(f'SELECT 1 FROM "{table}" WHERE kind = ? AND key = ?', (kind, key)).fetchone()
               for (table,) in conn.execute(
                   "SELECT name FROM sqlite_master WHERE type = 'table' AND (name = 'kanban_linear_out_confirmed'"
                   " OR name GLOB 'kanban_linear_out_unenrolled_*_confirmed')").fetchall())


def make(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> bool:
    """Record a masked form of the refused ``text``; False when it may not have one, or has it."""
    from hermes_cli.kanban_linear_out import text_hash
    if conn is None or not isinstance(text, str) or not text:
        return False
    digest = text_hash(text)
    if (digest in _records(conn, kind, key, field) or sr.known(conn, digest)
            or _in_linear(conn, kind, key, field, digest) or sr.released(conn, kind, key, field, text)):
        return False
    made = mask(text)
    if made is not None:
        _record(conn, kind, key, field, text, *made)
    return made is not None


def confirm(conn: sqlite3.Connection, kind: str, key: str, texts: dict) -> None:
    """Linear holds ``texts`` (the key's full ones by field): their records are the confirmed ones, those of older texts
    go. Inside the confirming transaction."""
    from hermes_cli.kanban_linear_out import text_hash
    if not sr._has(conn, TABLE):
        return
    for field, text in texts.items():
        conn.execute(f"DELETE FROM {TABLE} WHERE kind = ? AND key = ? AND field = ? AND hash != ?",
                     (kind, key, field, text_hash(text)))
    conn.execute(f"UPDATE {TABLE} SET confirmed = 1 WHERE kind = ? AND key = ?", (kind, key))


def confirmed(conn: sqlite3.Connection) -> list:
    """``(kind, key, field, hash of the full text, number of marks)`` of every masked text Linear holds."""
    return [(*row, len(_MARK.findall(sent))) for *row, sent in conn.execute(
        f"SELECT kind, key, field, hash, sent FROM {TABLE} WHERE confirmed = 1")] if sr._has(conn, TABLE) else []


def unmask(conn: sqlite3.Connection, card: str, field: str, text: str) -> None:
    """The operator released ``text``: the masked form in Linear becomes the plain baseline, and the card goes out
    again, now with the full text. Inside the releasing transaction."""
    from hermes_cli import kanban_linear_out as lo
    full, form = lo.text_hash(text), sent_form(conn, "card", card, field, text)
    if form == text:
        return
    for column in ("hash", "sent_hash"):
        conn.execute(f"UPDATE kanban_linear_out_text SET {column} = ? WHERE card = ? AND field = ? AND {column} = ?",
                     (lo.text_hash(form), card, field, full))
    conn.execute(f"DELETE FROM {TABLE} WHERE kind = 'card' AND key = ? AND field = ? AND hash = ?", (card, field, full))
    lo.send_again(conn, card)


def imported(conn: sqlite3.Connection, card: str, values: dict, local_body: Optional[str]) -> Optional[dict]:
    """``values`` read from Linear (the local header still on the body) as the local card may take them: in a field
    whose confirmed or last sent text is masked, the hidden line ends are back at the marks, and Linear's text is
    recorded as the form of the result. None: a mark was changed or removed, or it is not clear which text the marks
    stand for."""
    from hermes_cli import kanban_linear_out as lo
    out, new = dict(values), []
    for field in lo.TEXT_FIELDS:
        value = values.get(field)
        records = _records(conn, "card", card, field)
        text = lo._linear_text(value, local_body) if field == "body" else value
        hidden = [records[h][1] for h in lo._rows(conn, card).get(field, ()) if h in records] if records else []
        # not masked, or unchanged (:func:`local_form` has mapped it)
        if not hidden or not isinstance(value, str) or not isinstance(text, str) or lo.text_hash(text) in records:
            continue
        full = _restored(text, hidden[0]) if all(h == hidden[0] for h in hidden) else None
        if full is None:
            return None
        if lo.text_hash(full) not in records:
            new.append((field, full, text, hidden[0]))
        out[field] = value[:len(value) - len(text)] + full
    for field, full, text, ends in new:
        _record(conn, "card", card, field, full, text, ends)
    return out
