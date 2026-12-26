"""Linear backend: the masked form of a title, body or comment that only a secret PATTERN refuses (t_1e895c38).

On a board with ``masked_texts: true`` such a text leaves with the matching word and the rest of its line replaced by a
numbered :data:`MARK`; the local text never changes. A text that holds a known secret value, or that any rule outside
:data:`RULES` refuses, is never masked and stays withheld whole.

* **One record per text.** :data:`TABLE` keeps, per (kind, key, field, sha256 of the full text), the exact form that is
  sent. Every send, read, comparison and checkpoint row takes the form from there (:func:`sent_form`,
  :func:`local_form`), so a changed rule cannot make our own text look like a person's edit.
* **Made for a text the filter refuses** (:func:`make`) and Linear does not hold, those of one card before the first of
  them is sent. One that is there in full stays compared in full.
* **A value once hidden stays hidden.** The values the rules found are kept with the record. Every line that repeats one
  is marked too, and so is every line of a later text of the field, or of another text of the card, that holds one,
  though no rule matches it there (:func:`carried`). Where no mask can be made, that text is refused.
* **A person's edit** of a masked title or body gets the hidden line ends back at the marks (:func:`imported`); a mark
  that is changed, missing or there twice holds the card.

Named limits. Withheld whole, as before: a text that already contains something that reads as a mark, one whose matching
value goes on in the next line or may (:func:`_goes_on`), and one of a card taken in from a person's Linear issue. A
masked comment stays masked: comments in Linear are append-only. With the switch off again no new mask is made; the
recorded ones stay in use. A value is followed on its own card only, a short one (:data:`_SHORT`) in its own field only,
and no longer than its text is there in its masked form. A text that is in Linear already stays as it is.
"""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Iterable, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_secret_release as sr

TABLE = "kanban_linear_out_masked"
# JSON lists: hidden, of a card's text the replaced line ends in mark order; found, the values the rules found in them.
# confirmed: read back from Linear. A row whose hash is that of ``sent`` itself is of a text the operator released: it
# only says what the marks still in Linear stand for (:func:`unmask`).
SCHEMA = (f"CREATE TABLE IF NOT EXISTS {TABLE} (kind TEXT NOT NULL, key TEXT NOT NULL, field TEXT NOT NULL,"
          " hash TEXT NOT NULL, sent TEXT NOT NULL, hidden TEXT NOT NULL, found TEXT NOT NULL,"
          " confirmed INTEGER NOT NULL DEFAULT 0,"
          " PRIMARY KEY (kind, key, field, hash))")
RULES = frozenset({"assignment", "auth_header", "url_credential"})
MASKED = "masked"   # beside kanban_linear_secret_release.RELEASED and REFUSED
MARK = "(rest of line withheld {} of {} by the send filter)"
_MARK = re.compile(r"\(rest of line withheld ([0-9]+) of ([0-9]+) by the send filter\)")
# A line whose value goes on in the next one, which the line rules do not judge with it: a YAML block, an opening bracket,
# a here-document, a trailing ``+`` or backslash, a triple quote.
_OPEN = re.compile(r"""[:=]\s*(?:[!&]\S*\s+)*(?:[|>][-+0-9]*(?:\s+\#.*)?|[(\[{])\s*$|<<|\s\+\s*$|\S\\$|\"{3}|'{3}""")
_APOSTROPHE = re.compile(r"(?<=\w)'(?=(?:s|t|re|ve|ll|d|m)\b)")
_LEAD = re.compile(r"^[\s>|]*")                                     # indentation, block quote, table edge
_KEY_LEAD = re.compile(r"^[\s>|]*(?:(?:[-*+]|[0-9]+[.)])\s+)*")      # and the list signs before a key
# What the redactor puts for a value: these, or the value's first ``_HEAD`` and last ``_TAIL`` characters around ``...``.
_SHOWN = re.compile(r"\*{3}|\.{3}|\[redacted\]")
_HEAD, _TAIL = 6, 4   # agent.redact._mask_token
_AROUND = "`'\"()[]{}<>,;.:!?\\ \t\r"
_SHORT = 8            # a value shorter than this is found again only as a word of its own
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
    if "..." in judged[max(0, at - 2):at + 3]:   # the value's own next characters may be dots too
        at = max(0, at - _HEAD - 2)
    while at and not line[at - 1].isspace():
        at -= 1
    return 0 if line[:at].count("`") % 2 else at


def _marked(lines: list, cuts: dict) -> list:
    number = {n: i for i, n in enumerate(sorted(cuts), 1)}
    return [line[:cuts[n]] + MARK.format(number[n], len(cuts)) if n in cuts else line for n, line in enumerate(lines)]


def _goes_on(line: str, after: str) -> bool:
    """The value on ``line`` may go on in ``after``, the next line: :data:`_OPEN`, a quote that is open when a backslash
    before a quote is read either way, or a next line indented deeper than the key."""
    def lead(rx: re.Pattern, text: str) -> int:
        return len(text) - len(rx.sub("", text, count=1))

    plain = _APOSTROPHE.sub("", line)
    unescaped = re.sub(r"\\.", "", plain)
    return (_OPEN.search(line) is not None or any(t.count(q) % 2 for t in (plain, unescaped) for q in "\"'")
            or bool(after.strip()) and lead(_LEAD, after) > lead(_KEY_LEAD, line))


def _values(line: str, judged: str) -> Optional[set]:
    """The values the rules replaced in ``line``, without the punctuation around them; None: it cannot be told."""
    kept, shown = _SHOWN.split(judged), _SHOWN.findall(judged)
    if line == judged:
        return set()
    if not shown or not line.startswith(kept[0]) or not line.endswith(kept[-1]):
        return None
    out, at = set(), len(kept[0])
    for n, (mark, rest) in enumerate(zip(shown, kept[1:]), 1):
        end = len(line) - len(rest) if n == len(shown) else line.find(rest, at)
        if end < at:
            return None
        if line[at:end] != mark:
            value = line[max(0, at - _HEAD):end + _TAIL] if mark == "..." else line[at:end]
            out.add(value.strip(_AROUND) or value)   # and the long parts of a cookie, a pair or a phrase
            out.update(part for part in re.split(r"[\s=;:&,]+", value.strip(_AROUND)) if len(part) >= _SHORT)
        at = end + len(rest)
    return out - {""}


def _without(text: str, values: Iterable[str]) -> str:
    """``text`` with every one of ``values`` in it replaced; ``text`` itself when it holds none."""
    for value in sorted(values, key=len, reverse=True):
        edges = ("", "") if len(value) >= _SHORT else (r"(?<!\w)", r"(?!\w)")
        text = re.sub(edges[0] + re.escape(value) + edges[1], "***", text)
    return text


def mask(text: str, before: Iterable[str] = ()) -> Optional[tuple]:
    """``(masked form, hidden line ends, values found)``, or None: nothing matches, it may not be masked, or masking is
    not enough. ``before``: values hidden in an older text of the field, which match like a rule."""
    from agent.redact import egress_rules, known_secret_classes
    rules, found = egress_rules(text), {v for v in before if _without(text, (v,)) != text}
    if (not (rules or found) or not RULES.issuperset(rules) or known_secret_classes(text) != ()
            or _MARK.search(text)):
        return None
    lines, cuts = text.split("\n"), {}
    for whole in (False, True):   # from the matching word on; then, where a line still matches, all of it
        now = _marked(lines, cuts)
        judged = _judged("\n".join(now)).split("\n")
        if len(judged) != len(lines):
            return None
        for n, (a, b) in enumerate(zip(now, judged)):
            values = _values(a, b) if n not in cuts else set()   # a cut one shows our mark
            if values is None:
                return None
            found |= values
        shown = [b if a != b else _without(a, found) for a, b in zip(now, judged)]
        cuts.update({n: 0 if whole else _cut(a, b) for n, (a, b) in enumerate(zip(now, shown)) if a != b})
    sent = "\n".join(_marked(lines, cuts))
    if any(n + 1 < len(lines) and _goes_on(lines[n].rstrip("\r"), lines[n + 1]) for n in cuts):
        return None
    if egress_rules(sent) or known_secret_classes(sent) != () or _without(sent, found) != sent:
        return None
    return sent, [lines[n][cuts[n]:] for n in sorted(cuts)], sorted(found)


def _restored(text: str, hidden: list) -> Optional[str]:
    """``text`` with each hidden line end back at its mark; None unless every mark is there exactly once."""
    marks = _MARK.findall(text)
    if sorted(marks) != sorted((str(n), str(len(hidden))) for n in range(1, len(hidden) + 1)):
        return None
    return _MARK.sub(lambda m: hidden[int(m[1]) - 1], text)


def _records(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str) -> dict:
    """``{hash of the full text: (sent, hidden, found)}``."""
    if conn is None or not sr._has(conn, TABLE):
        return {}
    return {h: (sent, json.loads(hidden), json.loads(found)) for h, sent, hidden, found in conn.execute(
        f"SELECT hash, sent, hidden, found FROM {TABLE} WHERE kind = ? AND key = ? AND field = ?", (kind, key, field))}


def _record(conn: sqlite3.Connection, kind: str, key: str, field: str, text: str, sent: str, hidden: list,
            found: list) -> None:
    from hermes_cli.kanban_linear_out import text_hash
    with kb.write_txn(conn):
        conn.execute(SCHEMA)
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} (kind, key, field, hash, sent, hidden, found)"
                     " VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (kind, key, field, text_hash(text), sent, json.dumps(hidden if kind == "card" else []),
                      json.dumps(found)))


def sent_form(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> Any:
    """``text`` as Linear is sent it: its recorded masked form, else itself. Read only, no rule is asked."""
    from hermes_cli.kanban_linear_out import text_hash
    if not isinstance(text, str) or not text:
        return text
    return _records(conn, kind, key, field).get(text_hash(text), (text,))[0]


def as_sent(conn: sqlite3.Connection, card: str, hashes: dict) -> dict:
    """``hashes`` of ``card``'s full texts by field, that of a masked one replaced by its form's: texts that differ in
    their hidden line ends only are the same text in Linear."""
    from hermes_cli.kanban_linear_out import text_hash
    out = dict(hashes)
    for field, digest in hashes.items():
        record = _records(conn, "card", card, field).get(digest)
        if record is not None:
            out[field] = text_hash(record[0])
    return out


def carried(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> list:
    """The hidden values that ``text`` shows as it is sent, in its masked form if it has one: of an older text of the
    field or of another text of its card. [] when Linear holds it or the operator released it. Else it may not leave
    like that, though no rule matches."""
    from hermes_cli.kanban_linear_out import text_hash
    if conn is None or not isinstance(text, str) or not text or not sr._has(conn, TABLE):
        return []
    records, digest = _records(conn, kind, key, field), text_hash(text)
    form = records.get(digest, (text,))[0]

    def card(kind: str, key: str) -> Any:
        return key if kind == "card" else (cap._state(conn, kind, key) or {}).get("task_id")

    held = {v for *_, found in records.values() for v in found if _without(form, (v,)) != form}
    for other, its_key, found in conn.execute(f"SELECT kind, key, found FROM {TABLE}").fetchall():
        shown = [v for v in json.loads(found) if len(v) >= _SHORT and v in form]
        if shown and card(other, its_key) == card(kind, key):
            held.update(shown)
    return [] if held and (_in_linear(conn, kind, key, field, digest)
                           or sr.released(conn, kind, key, field, text)) else sorted(held)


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
    full = {h: _restored(sent, hidden) for h, (form, hidden, _) in _records(conn, "card", card, field).items()
            if form == sent and h != text_hash(form)}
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
                   " OR (substr(name, 1, 29) = 'kanban_linear_out_unenrolled_' AND substr(name, -10) = '_confirmed'))").fetchall())


def make(conn: Optional[sqlite3.Connection], kind: str, key: str, field: str, text: Any) -> bool:
    """Record a masked form of the refused ``text``; False when it may not have one, or has it. A recorded form that
    shows a value hidden elsewhere since is made again without it, or dropped."""
    from hermes_cli.kanban_linear_out import text_hash
    if conn is None or not isinstance(text, str) or not text:
        return False
    digest = text_hash(text)
    own, shown = _records(conn, kind, key, field).get(digest), carried(conn, kind, key, field, text)
    if (own and not shown or sr.known(conn, digest)
            or _in_linear(conn, kind, key, field, digest) or sr.released(conn, kind, key, field, text)):
        return False
    made = mask(text, [*shown, *(own[2] if own else ())])
    if made is not None:
        _record(conn, kind, key, field, text, *made)
    elif own:
        with kb.write_txn(conn):
            conn.execute(f"DELETE FROM {TABLE} WHERE kind = ? AND key = ? AND field = ? AND hash = ?",
                         (kind, key, field, digest))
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
    again, now with the full text. The record stays, under the hash of the form, until Linear holds the full text: a
    person may still edit beside the marks, and a checkpoint names them. Inside the releasing transaction."""
    from hermes_cli import kanban_linear_out as lo
    full, form = lo.text_hash(text), sent_form(conn, "card", card, field, text)
    if form == text:
        return
    for column in ("hash", "sent_hash"):
        conn.execute(f"UPDATE kanban_linear_out_text SET {column} = ? WHERE card = ? AND field = ? AND {column} = ?",
                     (lo.text_hash(form), card, field, full))
    conn.execute(f"UPDATE OR REPLACE {TABLE} SET hash = ? WHERE kind = 'card' AND key = ? AND field = ?"
                 " AND hash = ?", (lo.text_hash(form), card, field, full))
    if cap.enrollment(conn) is not None:
        lo.mark_card(conn, card)


def imported(conn: sqlite3.Connection, card: str, values: dict, local_body: Optional[str]) -> Optional[dict]:
    """``values`` read from Linear (the local header still on the body) as the local card may take them: in a field
    whose confirmed or last sent text is masked, the hidden line ends are back at the marks, and Linear's text is
    recorded as the form of the result. None: a mark was changed or removed, or it is not clear which text the marks
    stand for."""
    from hermes_cli import kanban_linear_out as lo
    out, new = dict(values), []
    for field in lo.TEXT_FIELDS:
        records = _records(conn, "card", card, field) if field in values else {}
        held = [records[h][1:] for h in lo._rows(conn, card).get(field, ()) if h in records] if records else []
        if not held:   # not masked
            continue
        value = values[field] or ""
        text = lo._linear_text(value, local_body) if field == "body" else value
        if records.get(lo.text_hash(text), (text,))[0] != text:   # unchanged: :func:`local_form` has mapped it
            continue
        full = _restored(text, held[0][0]) if all(h == held[0] for h in held) else None
        if full is None:
            return None
        if lo.text_hash(full) not in records:
            new.append((field, full, text, *held[0]))
        out[field] = value[:len(value) - len(text)] + full
    for record in new:
        _record(conn, "card", card, *record)
    return out
