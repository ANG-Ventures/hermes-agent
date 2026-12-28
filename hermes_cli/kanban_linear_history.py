"""Links from a Linear issue to finished cards that are not in Linear (t_d904a88a). Off by default.

A link with one end out of the Linear scope is withheld (``kanban_linear_out.link_scope``). On a board whose
``kanban.linear.boards.<slug>`` writes ``history_links: true``, ``linear-sync`` shows each one as an attachment on the
live card's issue that opens the finished card on the dashboard. Only ``linear-sync`` does, after everything else.
Turning the setting off stops the updates and leaves what is shown.

* **Display only.** It reads and writes no kanban record. A failure is one ``history:`` line: no card becomes pending,
  and neither the exit code nor the checkpoint knows of it.
* **Egress.** A title or result passes the transport's own projection whole, before anything is cut. A refused title
  reads ``finished card <id>``; a refused result (sent only with ``history_outcome: true``) is left out. So is one that
  repeats a value hidden in a text of either card (``kanban_linear_mask.repeats``). An operator's release of a text is
  not honoured here.
* **A person's edit comes first.** Linear records us as an issue's newest editor when we write an attachment, and the
  next poll then passes over a person's title or text. So a chunk of cards is read right before its writes, and an
  issue that is not as our record on it says (:func:`_untouched`) is left to a later run, which has polled the edit.
  Linear has no conditional write: an edit between that read and the write can still be passed over.
* **Room.** The transport can prove an issue's record only while its attachments fit one page of 50. An issue gets at
  most :data:`MAX_LINKS` of these, and none that would take it past :data:`MAX_ATTACHMENTS`.
* **Which are ours.** The table has one row per link shown, written before the first send, so an attachment whose reply
  was lost is found again by exactly the URL that was sent. One that a person made is never changed or deleted.
* **Refused.** A write Linear refuses by itself is remembered with its content and not sent again until that changes.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any, Iterable, Iterator, Optional
from urllib.parse import quote

from hermes_cli import kanban_backend_setting as kbs, kanban_db_capture as cap, kanban_linear_out as lo
from hermes_cli import kanban_linear_secret_release as sr, kanban_linear_transport as lt, linear_client as lc
from hermes_cli import kanban_linear_mask as km, kanban_mirror_egress as eg
from hermes_cli.kanban_linear_identity import recoverable_task_id
from hermes_cli.kanban_linear_write_batch import _RATE_ERROR

TABLE = "kanban_linear_out_history"
SCHEMA = (f"CREATE TABLE IF NOT EXISTS {TABLE} (card TEXT NOT NULL, other TEXT NOT NULL, attachment_id TEXT NOT NULL,"
          " url TEXT NOT NULL, content_hash TEXT NOT NULL, PRIMARY KEY (card, other))")
BASE = "https://kanban.ace"
MAX_LINKS, MAX_ATTACHMENTS, OUTCOME_CHARS = 8, 45, 500
WRITES = 25       # per request, and per chunk of cards: one hold of the sync lock (a claim gets in between), one read
MAX_REFUSED = 3   # refused writes before a run gives up: each one costs the requests that single it out
REFUSED = "refused:"   # before the content hash of a row: Linear refused to show this content (nothing: to delete it)
_BASE_URL = re.compile(r"https?://(?!kanban\.invalid\b)[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[^\s?#]*)?")
_WRITES = {"attachmentCreate": ("input", "AttachmentCreateInput!", "success attachment { id }"),
           "attachmentDelete": ("id", "String!", "success")}


class HistoryError(RuntimeError):
    """Ends the run; the message is ours and safe to print."""


@dataclass(frozen=True)
class Shown:
    url: str
    title: str
    subtitle: str
    metadata: dict

    @property
    def hash(self) -> str:
        return hashlib.sha256(json.dumps([self.url, self.title, self.subtitle, self.metadata],
                                         sort_keys=True).encode()).hexdigest()


def report(conn: sqlite3.Connection, tr: Any, settings: dict, capture: Any, *, dry_run: bool = False) -> str:
    """Bring every live card's history attachments up to date. The line to print, '' when nothing changed."""
    if settings.get(kbs.HISTORY_LINKS_KEY, False) is False:
        return ""
    done = {"sent": 0, "deleted": 0, "refused": 0}
    why, waits, tr.waits = "", tr.waits, False   # no sleep between the read of an issue and its writes
    try:
        with sr.one_store_reading():
            todo = _changes(conn, tr, settings)
        if dry_run:
            sends, drops = (sum(len(c[i]) for c in todo.values()) for i in (0, 1))
            return f"history: would send={sends} delete={drops}\n" if sends or drops else ""
        for cards in _chunks(todo):
            # as in a flush: the texts of a chunk are judged on one reading of the secret stores, right before they go
            with lo.board_sync_lock(conn), sr.one_store_reading():
                now = cap.enrollment(conn)
                if now is None or now.enrollment_id != capture.enrollment_id:
                    raise HistoryError("enrollment changed")
                if paced := tr.quota_hold():
                    raise HistoryError(paced)
                _apply(conn, tr, _changes(conn, tr, settings, cards), done)
    except (HistoryError, lt.LinearError, lt.TransportRefused) as exc:
        why = f"; stopped: {exc}"
    except Exception as exc:   # health: allow BLE001 -- display only: whatever failed, the sync's outcome stands
        why = f"; stopped: {type(exc).__name__}"
    finally:
        tr.waits = waits
    if not (why or any(done.values())):
        return ""
    return "history: " + " ".join(f"{k}={n}" for k, n in done.items()) + why + "\n"


def _chunks(todo: dict) -> Iterator[list]:
    """The cards of ``todo`` in groups of at most :data:`WRITES` writes, so that little time passes after their read."""
    part, size = [], 0
    for card, (send, drop) in todo.items():
        if part and size + len(send) + len(drop) > WRITES:
            yield part
            part, size = [], 0
        part.append(card)
        size += len(send) + len(drop)
    if part:
        yield part


# --- what each issue should show -----------------------------------------------------------------------------------
def _url(base: str, card: str) -> str:
    """Only kanban.ace has the short address; every dashboard opens a card from ``/kanban?task=``."""
    short = base == BASE and recoverable_task_id(card)
    return f"{base}/t/{card}" if short else f"{base}/kanban?task={quote(card, safe='')}"


def _passed(conn: sqlite3.Connection, tr: Any, cards: tuple, field: str, text: Optional[str]) -> Optional[str]:
    """``text`` when all of it may leave, else None. Secret stores that cannot be read end the run: that says nothing
    about a text, and must not rewrite every title."""
    if not text or sr.known(conn, lo.text_hash(text)):
        return None
    try:
        shown = lt._project(field, text, tr.real_text)
    except lt.TransportRefused as exc:
        if f":{sr.UNREADABLE}:" in exc.code:
            raise
        sr.note_refused(conn, text)   # a known secret value in it bars the text for good, as in a card's own send
        return None
    return None if km.repeats(conn, cards, text) else shown


def _shown(conn: sqlite3.Connection, tr: Any, base: str, outcome: bool, relation: str, live: str, card: str,
           row: tuple) -> Shown:
    title, status, closed, _created, result = row
    title = f"{relation}: {_passed(conn, tr, (live, card), 'title', title) or f'finished card {card}'}"
    status = "finished" if eg.status_refusal(status) else status   # one that a card may not leave with, as in its record
    day = time.strftime("%Y-%m-%d", time.localtime(closed)) if closed else ""
    meta: dict = {"kanban_history": 1}
    if outcome:
        facts = (("Card", card), ("Status", status), ("Closed", day))
        meta.update(title=title, attributes=[{"name": name, "value": value} for name, value in facts if value])
        text = _passed(conn, tr, (live, card), "comment", result)
        if text:
            meta["messages"] = [{"body": text[:OUTCOME_CHARS]}]
    return Shown(_url(base, card), title, f"{status} {day}".strip(), meta)


def _wanted(conn: sqlite3.Connection, tr: Any, settings: dict, only: Optional[Iterable[str]]) -> dict:
    """``{live card: {other card: Shown}}``, the most useful first. The live card's own id stands for all its links."""
    base, outcome = settings.get(kbs.HISTORY_BASE_KEY, BASE), settings.get(kbs.HISTORY_OUTCOME_KEY, False)
    if settings[kbs.HISTORY_LINKS_KEY] is not True or type(outcome) is not bool:
        raise HistoryError(f"{kbs.HISTORY_LINKS_KEY} and {kbs.HISTORY_OUTCOME_KEY} must be true or false")
    if not isinstance(base, str) or not _BASE_URL.fullmatch(base):
        raise HistoryError(f"{kbs.HISTORY_BASE_KEY} must be an http(s) address")
    base, excluded, links = base.rstrip("/"), cap.linear_excluded_cards(conn), {}
    for parent, child, kind in cap.linear_crossing_links(conn):
        gates = kind != "derived-from"   # NULL is the default kind, which gates
        if parent in excluded:
            links.setdefault(child, {})[parent] = ("Came from", gates)
        else:
            links.setdefault(parent, {})[child] = ("Blocked" if gates else "Led to", gates)
    links = links if only is None else {card: links[card] for card in only if card in links}
    rows = cap.linear_history_cards(conn, {other for ends in links.values() for other in ends})
    out: dict = {}
    for card, ends in links.items():
        # an id of another shape is free text: it goes into the address, so it is judged like one
        names = [o for o in ends if o in rows and (recoverable_task_id(o) or not sr.verdict(o))]
        names.sort(key=lambda o: (not ends[o][1], -(rows[o][2] or rows[o][3] or 0), o))
        shown = names if len(names) <= MAX_LINKS else names[:MAX_LINKS - 1]
        out[card] = {o: _shown(conn, tr, base, outcome, ends[o][0], card, o, rows[o]) for o in shown}
        if len(names) > MAX_LINKS:
            out[card][card] = Shown(_url(base, card), "All links of this card", f"{len(names)} finished cards",
                                    {"kanban_history": 1})
    return out


def _changes(conn: sqlite3.Connection, tr: Any, settings: dict, only: Optional[Iterable[str]] = None) -> dict:
    """``{card: ({other: Shown} to send, [other] to delete)}`` of the cards (of ``only``) that have an issue and no
    recorded hold."""
    wanted = _wanted(conn, tr, settings, only)
    with lo._txn(conn):
        conn.execute(SCHEMA)
    have: dict = {}
    for card, other, digest in conn.execute(f"SELECT card, other, content_hash FROM {TABLE}"):
        have.setdefault(card, {})[other] = digest
    out = {}
    for card in sorted({*wanted, *have} if only is None else only):
        want, had = wanted.get(card, {}), have.get(card, {})
        drop = [o for o in had if o not in want and had[o] != REFUSED and not _real_link_waits(conn, card, o)]
        room = max(0, MAX_LINKS - len(had) + len(drop))   # one that waits for its real link keeps its place
        new = [o for o in want if o not in had][:room]
        send = {o: s for o, s in want.items() if had.get(o) not in (s.hash, REFUSED + s.hash)
                and (o in had or o in new)}
        if (send or drop) and _remote_id(conn, card) and lo.included(conn, card) and not lo._conflicted(conn, card):
            out[card] = (send, drop)
    return out


def _real_link_waits(conn: sqlite3.Connection, card: str, other: str) -> bool:
    """The link stands and ``other`` is in Linear's scope now, but Linear does not hold both of them yet."""
    keys = {key for key in (f"{card}>{other}", f"{other}>{card}") if cap._state(conn, "link", key) is not None}
    return bool(keys) and lo.included(conn, other) and (_remote_id(conn, other) is None or any(
        kind == "link" and key in keys for kind, key, _ in lo.unconfirmed(conn, card)))


def _remote_id(conn: sqlite3.Connection, card: str) -> Optional[str]:
    """Our id of the issue Linear was read back to hold for ``card``."""
    row = conn.execute("SELECT s.remote_id FROM kanban_linear_out_sent s JOIN kanban_linear_out_confirmed c "
                       "USING (kind, key) WHERE s.kind = 'card' AND s.key = ?", (card,)).fetchone()
    return str(row[0]) if row else None


# --- making it so --------------------------------------------------------------------------------------------------
def _untouched(tr: Any, issue: dict, card: str) -> bool:
    """The issue is as our record on it says, so no person's edit waits there for the next poll: exactly the title and
    text a rebuild asks for, and the state and priority we wrote (of a card taken in from Linear, those it came with)."""
    meta = None if tr.pending_issue_ack(card) or issue.get("archivedAt") else tr._card_record(issue, card)
    if meta is None:
        return False   # a write of our own is not finished, or there is no record to compare with
    ours = meta["card"]
    kept = (meta.get("native_kept") or {}).get("priority") if meta.get("native") == issue["id"] else None
    return (issue.get("title") == ours["title"]
            and tr._ours("card", issue["id"], issue.get("description") or "", ours["body"])
            and tr._status_request(issue, meta, ours["status"]) is None
            and issue.get("priority") == (kept if type(kept) is int else lt.out_priority(ours["priority"])))


def _read(conn: sqlite3.Connection, tr: Any, cards: Iterable[str]) -> dict:
    """``{card: issue}`` from one request, without those of another team and those a person may have edited."""
    found = {}
    tr.prefetch([lo.Revision("card", card, 0, rid, {}) for card in cards if (rid := _remote_id(conn, card))])
    try:
        for card in cards:
            try:
                issue = tr._issue(tr._card_iid(card))
            except lt.TransportRefused:
                continue   # moved to another team: not ours to write
            if issue is not None and _untouched(tr, issue, card):
                found[card] = issue
    finally:
        tr.end_batch()
    return found


def _apply(conn: sqlite3.Connection, tr: Any, todo: dict, done: dict) -> None:
    """One read of the cards' issues, then the deletes, then what still has room. The caller holds the sync lock."""
    issues = _read(conn, tr, todo) if todo else {}
    deletes, kept = [], set()
    for card, issue in issues.items():
        there = issue["attachments"]["nodes"]
        rows = {other: at for other, *at in conn.execute(
            f"SELECT other, attachment_id, url FROM {TABLE} WHERE card = ?", (card,))}
        send, drop = todo[card]
        for other in [*drop, *(o for o in send if o in rows)]:
            known, url = rows[other]   # no id: the reply to our last send was lost, or it was refused
            old = next((a for a in there if (a["id"] == known if known else a["url"] == url)), None)
            moved = other in send and old is not None and old["url"] != send[other].url   # the base changed
            if old is not None and _ours(tr, old) and (other in drop or moved):
                deletes.append((card, other, old, there))
            elif other in drop:
                _forget(conn, card, other)   # somebody removed it, or it is a person's own link
    for n, reply in _write(tr, [("attachmentDelete", old["id"]) for *_, old, _ in deletes], done):
        card, other, old, there = deletes[n]
        if reply is None:   # it still shows: its row keeps the address, and a new address waits
            kept.add((card, other))
            shown = todo[card][0].get(other)
            _store(conn, card, other, old["id"], old["url"], REFUSED + (shown.hash if shown else ""))
            continue
        there.remove(old)
        done["deleted"] += 1
        _forget(conn, card, other)
    queued = []
    for card, issue in issues.items():
        there, more = issue["attachments"]["nodes"], issue["attachments"]["pageInfo"]["hasNextPage"]
        room = 0 if more else MAX_ATTACHMENTS - len(there)
        for other, shown in todo[card][0].items():
            if (card, other) in kept:
                continue
            old = next((a for a in there if a["url"] == shown.url), None)
            if old is not None and not _ours(tr, old):
                _store(conn, card, other, "", shown.url, shown.hash)   # a person linked that card already: theirs stands
                continue
            if old is None:
                if room <= 0:
                    continue
                room -= 1
            queued.append((card, other, shown, {"issueId": issue["id"], "url": shown.url, "title": shown.title,
                                                "subtitle": shown.subtitle, "metadata": shown.metadata}))
    with lo._txn(conn):
        conn.executemany(f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, '', ?, '')",
                         [(card, other, shown.url) for card, other, shown, _ in queued])
    for n, reply in _write(tr, [("attachmentCreate", q[3]) for q in queued], done):
        card, other, shown, _ = queued[n]
        if reply is None:
            _store(conn, card, other, "", shown.url, REFUSED + shown.hash)
            continue
        done["sent"] += 1
        _store(conn, card, other, str((reply.get("attachment") or {}).get("id") or ""), shown.url, shown.hash)


def _ours(tr: Any, attachment: dict) -> bool:
    return (attachment.get("creator") or {}).get("id") == tr.me


def _store(conn: sqlite3.Connection, card: str, other: str, attachment_id: str, url: str, digest: str) -> None:
    with lo._txn(conn):
        conn.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?, ?)", (card, other, attachment_id, url, digest))


def _forget(conn: sqlite3.Connection, card: str, other: str) -> None:
    with lo._txn(conn):
        conn.execute(f"DELETE FROM {TABLE} WHERE card = ? AND other = ?", (card, other))


def _write(tr: Any, ops: list, done: dict) -> Iterator[tuple]:
    """``(index in ops, reply)`` of every write, the reply None when Linear refused it. One refused write undoes its
    whole request, so a refused request goes again in halves until that write is alone; both writes may be sent twice."""
    waiting = [list(enumerate(ops))[i:i + WRITES] for i in range(0, len(ops), WRITES)]
    while waiting:
        batch = waiting.pop(0)
        heads, fields, variables = [], [], {}
        for n, (field, value) in batch:
            arg, kind, returns = _WRITES[field]
            if field == "attachmentCreate":   # a delete names no issue: its id was just read on one of this team
                lc.check_team_pin("AttachmentCreate", {"input": value}, tr.team_id, tr.owned, ())
            heads.append(f"$m{n}_{arg}: {kind}")
            fields.append(f"m{n}: {field}({arg}: $m{n}_{arg}) {{ {returns} }}")
            variables[f"m{n}_{arg}"] = value
        data, err, _ = tr._request("WriteBatch", f"mutation WriteBatch({', '.join(heads)}) {{ {' '.join(fields)} }}",
                                   variables)
        if _RATE_ERROR.search(err):
            raise HistoryError("rate limited")   # says nothing about the content: a later run sends it
        if err and len(batch) > 1:
            half = len(batch) // 2
            waiting[:0] = [batch[:half], batch[half:]]
            continue
        for n, (field, _) in batch:
            reply = data.get(f"m{n}")
            if not err and isinstance(reply, dict) and reply.get("success") is True:
                yield n, reply
            elif field == "attachmentDelete" and "not found" in err:
                yield n, {}   # gone since the read
            else:
                done["refused"] += 1
                yield n, None
                if done["refused"] >= MAX_REFUSED:
                    raise HistoryError("too many refused writes")
