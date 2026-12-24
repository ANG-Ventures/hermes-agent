"""Book what a Claude Duet turn cost after it had ended (t_249ff479).

A turn can end with a Duet tool call still open: a background review out of its input budget, an interrupt. The shim answers
that call itself after 240 s and only then knows the cost, which no response carries. It holds the amount for the turn that
opened the call (``x-hermes-turn``, claude-pool ``duet_bridge._owe``) and never puts it into another turn's final receipt.
Here the ended turn asks for it (``POST /v1/duet/late-spend``) and the amount goes on that turn's own row.

Exactly once: the shim gives an amount either in a response or here; asked again it gives the same message ids, and a
message the row already counts is skipped. So no state is kept here: every sweep reads the ledger's unsettled rows and those
that ended in the last WATCH_S, and a turn whose process went away is settled by the next Duet turn's sweep.

Accepted limit: a turn whose Duet request was lost before any receipt and that another provider then finished has no trace
of Duet on its row, so nobody asks for its amount; the shim's log keeps it.
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from agent import duet_receipt

logger = logging.getLogger(__name__)

EVERY_S = 60.0
WATCH_S = 1200.0           # a call is open 240 s, its last step may take minutes: keep asking this long after a turn
LOOKBACK_S = 2 * 86400.0   # the shim keeps an amount 7 days
_UNSETTLED = ("unknown", "partial", "included")   # included: interrupted before its first answer came

_lock = threading.Lock()
_watching: dict[str, float] = {}   # ledger -> when its watcher stops (monotonic); every Duet turn moves it on


def _ask(url: str, turn_id: str) -> tuple[bool, list[dict[str, Any]]]:
    """-> (whether the turn may still cost more, its late amounts so far)."""
    req = urllib.request.Request(
        url.rstrip("/") + "/duet/late-spend", data=json.dumps({"turn": turn_id}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    # loopback only (duet_shim_dial): never through a proxy from the environment
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as resp:
        doc = json.loads(resp.read())
    rows = doc.get("rows")
    return bool(doc.get("pending")), [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _receipt(row: dict[str, Any]) -> dict[str, Any]:
    message = str(row.get("message") or "")
    return duet_receipt.parse({
        duet_receipt.SPENT: str(row.get("spentUsd") or ""), duet_receipt.SEAT: row.get("seat"),
        duet_receipt.CHANNEL: row.get("channel"), duet_receipt.MESSAGE: message}, "chatcmpl-" + message)


def book(turn_id: str, rows: list[dict[str, Any]]) -> float:
    """Put the shim's late amounts on the turn's row. -> the USD added (0.0 when all of it was there already)."""
    from plugins.blackbox import store

    late = [r for r in map(_receipt, rows) if r["ok"]]
    if not late:
        return 0.0
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")   # two processes may sweep one ledger
        turn = conn.execute("SELECT cost_status, cost_receipts_json FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
        if turn is None:
            return 0.0
        receipts = json.loads(turn["cost_receipts_json"] or "[]")
        added = 0.0
        for r in late:
            key = (r["seat"], r["channel"], r["message"])
            at = next((i for i, old in enumerate(receipts)
                       if (old.get("seat"), old.get("channel"), old.get("message")) == key), None)
            if at is None:   # the answer that opened the call never reached the turn
                receipts.append(r)
            elif receipts[at].get("ok"):
                continue
            else:
                receipts[at] = {**receipts[at], **r}
            added += float(r["spent_usd"])
        if not added:
            return 0.0
        unknown = duet_receipt.price_receipt_calls([{"duet_receipt": r} for r in receipts])[2]
        # another provider's calls: their cost may be what an unsettled row lacks; a settled row has it
        others = turn["cost_status"] in _UNSETTLED and conn.execute(
            "SELECT 1 FROM turn_api_calls WHERE turn_id = ? AND COALESCE(lane_family, '') != 'aux' "
            "AND COALESCE(provider, '') != ? LIMIT 1", (turn_id, duet_receipt.PROVIDER)).fetchone()
        conn.execute(
            "UPDATE turns SET cost_usd = COALESCE(cost_usd, 0) + ?, cost_status = ?, cost_receipts_json = ? "
            "WHERE turn_id = ?",
            (added, "partial" if unknown or others else "estimated", json.dumps(receipts, sort_keys=True), turn_id))
    return added


def sweep(url: str) -> bool:
    """Ask for every Duet turn of the ledger that is unsettled or ended just now (a settled one can have left a later call
    open). -> whether to ask again soon. Raises OSError when the shim is away or has no such verb."""
    from plugins.blackbox import store

    now = time.time()
    with store._connect() as conn:
        turns = conn.execute(
            "SELECT turn_id, ts_end, cost_status FROM turns WHERE ts_start >= ? "
            "AND (provider = ? OR cost_receipts_json IS NOT NULL) AND (cost_status IN (?, ?, ?) OR ts_end >= ?)",
            (now - LOOKBACK_S, duet_receipt.PROVIDER, *_UNSETTLED, now - WATCH_S)).fetchall()
    again = False
    for t in turns:
        young = now - (t["ts_end"] or 0) < WATCH_S
        try:
            pending, rows = _ask(url, t["turn_id"])
            if pending:   # book all of it at once: a row that looks settled is not asked about for long
                again = True
                continue
            added = book(t["turn_id"], rows)
        except Exception as exc:   # this turn's own fault: the others are still asked about
            if isinstance(exc, OSError) and (not isinstance(exc, urllib.error.HTTPError) or exc.code == 404):
                raise   # no shim, or one without the verb
            _log_failure("turn %s" % t["turn_id"], exc)
            again = again or young
            continue
        if added:
            logger.info("blackbox: turn %s cost %.4f USD more after it ended (Duet, estimated)", t["turn_id"], added)
        elif t["cost_status"] in _UNSETTLED:
            again = again or young
    return again


def _log_failure(what: str, exc: Exception) -> None:
    if isinstance(exc, OSError):   # a shim without the verb, or one that restarts: the row stays as it is
        logger.debug("blackbox: late Duet spend not read (%s): %s", what, exc)
    else:
        logger.warning("blackbox: late Duet spend not booked (%s)", what, exc_info=exc)


def _watch(url: str, key: str) -> None:
    again = True
    while True:
        with _lock:   # with watch(): a turn that ends now either moves the end on or starts the next watcher
            if not again or time.monotonic() >= _watching[key]:
                del _watching[key]
                return
        time.sleep(EVERY_S)
        with _lock:
            end = _watching[key]
        try:
            again = sweep(url)
        except Exception as exc:
            _log_failure("sweep", exc)
        with _lock:
            again = again or _watching[key] != end   # a turn ended during the sweep


def watch(record: Any) -> None:
    """After a turn's row is written: look for late amounts in the background, one watcher per ledger."""
    from plugins.blackbox import store

    url = duet_receipt.shim_url()
    if not url or not (record.cost_receipts or duet_receipt.is_duet_route(record.provider)):
        return
    key = str(store._db_path())
    with _lock:
        running = key in _watching
        _watching[key] = time.monotonic() + WATCH_S
    if running:
        return
    # copy_context: the profile home is a ContextVar
    threading.Thread(target=contextvars.copy_context().run, args=(_watch, url, key), name="blackbox-duet-late",
                     daemon=True).start()
