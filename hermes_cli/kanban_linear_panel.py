"""Linear backend: the live panel, one extra attachment per issue that says who holds the card and why it is where it is.

Display only (t_3fe03113): nothing reads a panel back. Sync, claims, holds, the checkpoint and a rebuild ignore it because
its url is not under the record's prefix (``kanban_linear_transport.URL_ROOT``) and its metadata has another schema.
``linear-sync`` calls :func:`sync` last, only on a board whose owner approved ``live_panel``
(``kanban_backend_setting.live_panel_approved``); whatever goes wrong here is one printed line and is tried again by the
next run.

* **When.** A card's panel is written when its facts (:func:`_facts`) differ from the ones last sent, whose hash is kept
  in :data:`TABLE`. A heartbeat is no fact: Linear itself counts up the time since a run started. The first run writes
  the open cards only; a card that closes after it had a panel gets one last one.
* **A person's edit is never lost to one.** Linear records us as the issue's last editor when we write an attachment, so
  on a board with panels the poll goes by the text, not by the last editor (``kanban_linear_in.text_moved``). It keeps
  doing so after the approval is taken back, for as long as :data:`TABLE` exists.
* **One team.** Right before each request its issues are looked up in the approved team. Linear has no conditional
  write, so nothing comes between the two: a rate-limited write is not waited for, the next run asks again.
* **Claims come first.** No batch starts while less of the hourly quota is left than ``linear-sync`` leaves for claims.
* **Every text** passes the send path's secret check, whole, before it is cut; a refused one is shown as withheld. So is
  one that repeats a value hidden in a text of its card (``kanban_linear_mask.repeats``).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from typing import Any, Iterator, Optional

from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_linear_out as lo
from hermes_cli import kanban_linear_secret_release as sr, kanban_linear_transport as lt
from hermes_cli import kanban_linear_in as li, kanban_linear_mask as km
from hermes_cli.kanban_backend_setting import LIVE_PANEL_KEY
from hermes_cli.kanban_human_ask import _UNBLOCK_WHEN
from hermes_cli.kanban_open_pr import extract_pr_refs

URL_ROOT = "https://kanban.invalid/hermes-live/"
SCHEMA = "hermes-kanban-live/1"   # part of every hash: a new one writes every open panel again
TABLE = cap.LINEAR_PANEL_TABLE   # in lo.OUT_TABLES: unenrol archives it
_DDL = (f"CREATE TABLE IF NOT EXISTS {TABLE} (card TEXT PRIMARY KEY, hash TEXT NOT NULL,"
        " closed INTEGER NOT NULL CHECK (closed IN (0, 1)))")
BATCH = 50   # panels per request
REASON_MAX, LINE_MAX, PRS_MAX = 1500, 200, 10
WITHHELD = "withheld"
GAVE_UP = "The worker failed too many times. The error is on the board."
CLOSED = ("done", "archived")
_STATES = {"triage": "In triage", "todo": "Waiting for other cards", "scheduled": "Scheduled",
           "ready": "Waiting for a worker", "running": "Running", "blocked": "Blocked", "review": "In review",
           "done": "Done", "archived": "Archived"}
_ISSUES = ("query PanelIssues($ids: [ID!], $team: ID!, $first: Int!) { issues(first: $first, filter: { id: { in: $ids },"
           " team: { id: { eq: $team } } }) { nodes { id team { id } } } }")


def sync(conn: sqlite3.Connection, tr: lt.LinearTransport, settings: dict, enrolled: Optional[cap.Enrollment],
         poll: li.PollReport, *, dry_run: bool) -> None:
    """Write the panels that changed, on a board that has them on. ``poll``: this run's, empty when it failed; then
    nothing is written."""
    if not settings.get(LIVE_PANEL_KEY) or enrolled is None or not poll.pages:
        return
    sent, failed, waits = 0, [], tr.waits
    tr.waits = False   # by the time a rate-limited request went again the issue may have moved
    try:
        todo = _changed(conn, tr.namespace)
        if dry_run:
            with sr.one_store_reading():
                for one in todo:
                    print(f"panel: {one['card']}: {_render(conn, one['card'], one['facts'])['title']}")
            print(f"dry run: would send panels={len(todo)}")
            return
        for at in range(0, len(todo), BATCH):
            hold = tr.quota_hold()
            if hold:
                print(f"panels: {len(todo) - at} wait for a later run: {hold}")
                break
            for landed in _send(conn, tr, enrolled.enrollment_id, todo[at:at + BATCH], failed):
                _keep(conn, landed)
                sent += len(landed)
    except Exception as exc:  # health: allow BLE001 -- display only: no failure here may change the sync's result
        failed.append(f"{type(exc).__name__}: {exc}")
    finally:
        tr.waits = waits
    if failed:
        print(f"panels: failed, the next run tries again: {'; '.join(failed)}")
    if sent:
        print(f"panels: sent={sent}")


def _changed(conn: sqlite3.Connection, namespace: str) -> list[dict]:
    """The cards Linear is confirmed to hold whose panel is not the one last sent."""
    has = sr._has(conn, TABLE)
    known = {r[0]: (r[1], r[2]) for r in conn.execute(f"SELECT card, hash, closed FROM {TABLE}")} if has else {}
    out_of_scope, todo = cap.linear_excluded_cards(conn), []
    for row in cap.linear_panel_cards(conn):
        card, closed = row["id"], row["status"] in CLOSED
        digest, was_closed = known.get(card, (None, 1))
        if card in out_of_scope or (closed and was_closed):
            continue
        facts = _facts(conn, row)
        new = hashlib.sha256(json.dumps([SCHEMA, facts], sort_keys=True).encode()).hexdigest()
        if new != digest:
            todo.append({"card": card, "issue": lt.linear_id(row["remote_id"]), "url": f"{URL_ROOT}{namespace}/{card}",
                         "facts": facts, "hash": new, "closed": int(closed)})
    return todo


def _facts(conn: sqlite3.Connection, task: sqlite3.Row) -> dict:
    """What the panel of ``task`` says, as stored: a change of exactly these writes it again."""
    card, status = task["id"], task["status"]
    run = cap.linear_panel_run(conn, card, task["current_run_id"] if status == "running" else None,
                               (kb.NO_WORKER_SYNTHETIC, kb.NO_WORKER_REFUSED, kb.NO_WORKER_OPERATOR))
    refs = extract_pr_refs(*kb._card_recorded_pr_refs(conn, card))
    return {"status": status, "assignee": task["assignee"], "worker": run and run["profile"], "host": run and run["host"],
            "at": run and run["at"], "reason": _reason(conn, card, status),
            "prs": [f"https://github.com/{r.repo}/pull/{r.number}" for r in refs[-PRS_MAX:]]}


def _reason(conn: sqlite3.Connection, card: str, status: str) -> str:
    """Why the card is blocked now; '' when it is not. A block that was lifted is not the reason. Of a card the
    dispatcher parked after failures the panel says only that: the recorded reason is the raw error."""
    if status not in ("blocked", "triage"):   # triage: where a card that blocks again and again is sent
        return ""
    row = cap.linear_panel_block(conn, card)
    kind, payload = (row["kind"], kb._json_dict(row["payload"])) if row else ("", {})
    if kind == "gave_up" or payload.get("auto") is True:   # auto: the block the dispatcher adds to its own gave_up
        return GAVE_UP
    return str(payload.get("reason") or "").strip() if kind in kb._BLOCK_REASON_EVENTS else ""


def _passed(conn: sqlite3.Connection, card: str, field: str, text: str) -> Optional[str]:
    """``text`` when it may leave, else None. One refused for a known secret stays refused after that secret left the
    store, as on the send path, which judges a block reason as the comment the ``block`` verb makes of it. Unreadable
    secret stores refuse every text: then no panel goes at all."""
    if any(sr.known(conn, lo.text_hash(form)) for form in (text, f"BLOCKED: {text}")):
        return None
    try:
        lt._no_secret(field, text, None)
    except lt.TransportRefused as exc:
        if f":{sr.UNREADABLE}:" in exc.code:
            raise
        sr.note_refused(conn, text)
        return None
    return None if km.repeats(conn, [card], text) else text


def _cut(text: str, most: int) -> str:
    return text if len(text) <= most else text[:most - 1] + "…"


def _render(conn: sqlite3.Connection, card: str, facts: dict) -> dict:
    """The attachment's ``title``, ``subtitle`` and ``metadata`` (Linear's rich attachment fields)."""
    def line(field: str) -> str:
        return _cut(_passed(conn, card, field, facts[field]) or WITHHELD, LINE_MAX) if facts[field] else ""

    state = _STATES.get(facts["status"], facts["status"])
    worker, host, reason = line("worker"), line("host"), facts["reason"]
    who = (worker or "A worker") + (f" on {host}" if host else "")
    meta: dict = {"schema": SCHEMA}
    if facts["status"] == "running":
        title, subtitle = who, f"{state}, started {{startedAt__since}}"
        meta["startedAt"] = _iso(facts["at"])
    elif facts["at"]:
        title, subtitle = state, f"Last worker: {who}, stopped {{stoppedAt__since}}"
        meta["stoppedAt"] = _iso(facts["at"])
    else:
        title, subtitle = state, "No worker has run this card"
    why = _passed(conn, card, "reason", reason) if reason else ""
    until = [found.strip() for found in _UNBLOCK_WHEN.findall(why or "") if found.strip()]
    attributes = [("State", state), ("Worker", worker), ("Host", host), ("Assignee", line("assignee") or "nobody"),
                  ("Unblocks when", _cut(until[-1], LINE_MAX) if until else ""),
                  ("Panel written at", time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()))]
    messages = [("Pull requests", "\n".join(_passed(conn, card, "pr", url) or WITHHELD for url in facts["prs"])),
                ("Why it is blocked", _cut(why or f"reason {WITHHELD}", REASON_MAX) if reason else "")]
    return {"title": title, "subtitle": subtitle, "metadata": {
        **meta, "title": title, "attributes": [{"name": n, "value": v} for n, v in attributes if v],
        "messages": [{"subject": s, "body": b} for s, b in messages if b]}}


def _iso(at: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(at))


def _send(conn: sqlite3.Connection, tr: lt.LinearTransport, enrollment_id: str, batch: list,
          failed: list) -> Iterator[list]:
    """The panels of ``batch`` that are settled, request by request, all under one hold of the board sync lock."""
    with lo.board_sync_lock(conn), sr.one_store_reading():
        enr = cap.enrollment(conn)
        if enr is None or enr.enrollment_id != enrollment_id:
            raise lt.TransportRefused("enrollment_changed")
        queued = [("AttachmentCreate", {"input": {"issueId": one["issue"], "url": one["url"], **_render(conn, one["card"], one["facts"])}})
                  for one in batch]
        for landed, gone, refused, why in _write(tr, queued, list(range(len(queued)))):
            if gone:   # nothing to show it on; asked again when the card changes, not on every run
                print(f"panels: no issue in the team for {', '.join(batch[n]['card'] for n in gone)}")
                _keep(conn, [batch[n] for n in gone])
            failed += [f"{batch[n]['card']}: {why}" for n in refused]
            yield [batch[n] for n in landed]


def _in_team(tr: lt.LinearTransport, ids: list) -> set:
    data, err, _ = tr._request("PanelIssues", _ISSUES, {"ids": ids, "team": tr.team_id, "first": len(ids)})
    nodes = (data.get("issues") or {}).get("nodes")
    if err or not isinstance(nodes, list):
        raise lt.LinearError("PanelIssues: read failed")
    return {node["id"] for node in nodes if (node.get("team") or {}).get("id") == tr.team_id}


def _write(tr: lt.LinearTransport, queued: list, order: list, *,
           retry: bool = True) -> Iterator[tuple[list, list, list, str]]:
    """Per request ``(written, gone, refused, why)``, as indexes in ``queued``. Right before each one its issues are
    looked up in the approved team: those not there are ``gone``. Linear undoes a request with a refused write in it and
    names that write: the others go once more without it. If that is refused too, they wait for the next run and the
    caller goes on with its next batch. An error that names no write raises."""
    doc, variables, alias_of = tr._batch_document(queued, order)
    if len(order) > 1 and lt._request_size("WriteBatch", doc, variables) > lt.LARGE_REQUEST_BYTES:
        mid = len(order) // 2
        yield from _write(tr, queued, order[:mid], retry=retry)
        yield from _write(tr, queued, order[mid:], retry=retry)
        return
    issue = {n: queued[n][1]["input"]["issueId"] for n in order}
    there = _in_team(tr, list(issue.values()))
    gone = [n for n in order if issue[n] not in there]
    if gone:
        yield [], gone, [], ""
        order = [n for n in order if n not in gone]
        if not order:
            return
        doc, variables, alias_of = tr._batch_document(queued, order)
    data, err, paths = tr._request("WriteBatch", doc, variables)
    if not err:
        landed = [n for alias, n in alias_of.items() if (data.get(alias) or {}).get("success") is True]
        yield landed, [], [n for n in order if n not in landed], "no success in the reply"
        return
    refused = [n for alias, n in alias_of.items() if alias in paths]
    if not refused:
        raise lt.LinearError(f"WriteBatch: {_cut(err, LINE_MAX)}")
    rest = [n for n in order if n not in refused]
    held_up = f" ({len(rest)} more of its request not sent)" if rest and not retry else ""
    yield [], [], refused, _cut(err, LINE_MAX) + held_up
    if rest and retry:
        yield from _write(tr, queued, rest, retry=False)


def _keep(conn: sqlite3.Connection, settled: list) -> None:
    with kb.write_txn(conn):
        conn.execute(_DDL)
        conn.executemany(f"INSERT OR REPLACE INTO {TABLE} (card, hash, closed) VALUES (?, ?, ?)",
                         [(one["card"], one["hash"], one["closed"]) for one in settled])
