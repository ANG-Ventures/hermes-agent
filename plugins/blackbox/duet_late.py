"""Book what a Claude Duet turn cost after it had ended (t_249ff479).

A turn can end with a Duet tool call still open: a background review out of its input budget, an interrupt. The shim answers
that call itself after 240 s and only then knows the cost, which no response carries. It holds the amount for the turn that
opened the call (``x-hermes-turn``, claude-pool ``duet_bridge._owe``) and never puts it into another turn's final receipt.
Here the ended turn asks for it (``POST /v1/duet/late-spend``) and the amount goes on that turn's own row.

Exactly once: the shim gives an amount either in a response or here; asked again it gives the same message ids, and a
message the row already counts is skipped. So no state is kept here: every sweep reads the ledger's unsettled rows and those
that ended in the last WATCH_S, and a turn whose process went away is settled by the next Duet turn's sweep.

A kanban worker's process ends with its turn, so nobody sweeps its profile's ledger, where its turn is (one from a pool
host comes home with its transcript, ``move.take``). So the process that dispatches the workers sweeps the ledgers of this
home and all its profiles, on a thread of its own (:func:`on_dispatch_tick`, t_738fa86f, t_a5ed3cd3).

One shim runs on each relay host and each holds only its own amounts, while the door this process dials answers with one of
them. ``blackbox.duet_late_urls`` lists the others (loopback links), and every sweep asks those too (t_a2386618).

A turn still unsettled WATCH_S after its end is closed by what the ledger itself knows (_close): an amount that came only on
a repeated answer is booked when no turn has it, and a step that waits for a final that never came says why.

Accepted limit: a turn whose Duet request was lost before any receipt and that another provider then finished has no trace
of Duet on its row, so nobody asks for its amount; the shim's log keeps it.
"""

from __future__ import annotations

import contextvars
import json
import logging
import random
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent import duet_receipt
from providers import get_provider_profile
from hermes_constants import get_hermes_home, named_profile_is_live

logger = logging.getLogger(__name__)

EVERY_S = 60.0
PROFILES_EVERY_S = 600.0   # the profiles' ledgers: every Duet turn of LOOKBACK_S in them is asked about each time
PASS_S = 300.0             # one pass over them asks no longer than this; below PROFILES_EVERY_S, so no two overlap
WATCH_S = 1200.0           # a call is open 240 s, its last step may take minutes: keep asking this long after a turn
LOOKBACK_S = 2 * 86400.0   # the shim keeps an amount 7 days
IN_LATER_TURN = "in_later_turn"   # the Duet turn went on into a later turn of ours, whose amount has this step's cost too
NEVER_REPORTED = "never_reported"  # no shim asked had an amount, and no later turn in the ledger has one from that room
_OPEN = (duet_receipt.CARRIED, IN_LATER_TURN, NEVER_REPORTED)
_UNSETTLED = ("unknown", "partial", "included")   # included: interrupted before its first answer came

_lock = threading.Lock()
_watching: dict[str, float] = {}   # ledger -> when its watcher stops (monotonic); every Duet turn moves it on
_profiles_due = 0.0                # when the next pass over the profiles may start (monotonic)


def _ask(url: str, turn_id: str, host: str | None = None) -> tuple[bool, list[dict[str, Any]]]:
    """-> (whether the turn may still cost more, its late amounts so far). host: the door's, the only name but its own
    port's that a shim takes (it refuses a rebound name)."""
    req = urllib.request.Request(
        url.rstrip("/") + "/duet/late-spend", data=json.dumps({"turn": turn_id}).encode(),
        headers={"Content-Type": "application/json", **({"Host": host} if host else {})}, method="POST")
    # loopback only (duet_shim_dial, _other_urls): never through a proxy from the environment
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=10) as resp:
        doc = json.loads(resp.read())
    rows = doc.get("rows")
    return bool(doc.get("pending")), [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def _loopback(url: Any) -> bool:
    return isinstance(url, str) and urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")


def _other_urls() -> list[str]:
    """The other relay hosts' shims (``blackbox.duet_late_urls``), loopback ones only."""
    from plugins import blackbox

    return [u for u in (blackbox._config() or {}).get("duet_late_urls") or [] if _loopback(u)]


def _receipt(row: dict[str, Any]) -> dict[str, Any]:
    message = str(row.get("message") or "")
    return duet_receipt.parse({
        duet_receipt.SPENT: str(row.get("spentUsd") or ""), duet_receipt.SEAT: row.get("seat"),
        duet_receipt.CHANNEL: row.get("channel"), duet_receipt.MESSAGE: message}, "chatcmpl-" + message)


def _held_elsewhere(conn: Any, turn_id: str, since: float, receipt: dict[str, Any], keys: tuple[str, ...]) -> bool:
    """Whether another turn started after ``since`` has an amount with the same ``keys`` as this receipt."""
    for other in conn.execute(
            "SELECT cost_receipts_json FROM turns WHERE turn_id != ? AND ts_start > ? "
            "AND instr(cost_receipts_json, ?) > 0 AND json_valid(cost_receipts_json)",
            (turn_id, since, receipt[keys[-1]])):
        if any(r.get("ok") and all(r.get(k) == receipt[k] for k in keys) for r in json.loads(other[0])):
            return True
    return False


def _close(conn: Any, turn_id: str, started: float, receipts: list[dict[str, Any]]) -> float:
    """Settle what no shim will. -> the USD added."""
    added = 0.0
    for r in receipts:
        if r.get("reason") != "repeat" or r.get("spent_usd") is None:
            continue
        # the first answer was lost on its way and only the shim's cached copy arrived
        key = ("seat", "channel", "message")
        here = any(o.get("ok") and all(o.get(k) == r[k] for k in key) for o in receipts)
        if not here and not _held_elsewhere(conn, turn_id, started - LOOKBACK_S, r, key):
            r.update(ok=True, reason=None)
            added += float(r["spent_usd"])
    priced: set[tuple] = set()
    for r in reversed(receipts):
        room = (r.get("seat"), r.get("channel"))
        if r.get("ok"):
            priced.add(room)
        elif r.get("reason") in _OPEN and room not in priced:
            r["reason"] = (IN_LATER_TURN if _held_elsewhere(conn, turn_id, started, r, ("seat", "channel"))
                           else NEVER_REPORTED)
    return added


def _booked(conn: Any, turn_id: str, late: list[dict[str, Any]], close: bool) -> tuple[Any, list, float] | None:
    """-> (the turn's row, its receipts with all that is known now, the USD added); None when nothing is new."""
    turn = conn.execute("SELECT ts_start, cost_status, cost_receipts_json FROM turns WHERE turn_id = ?",
                        (turn_id,)).fetchone()
    if turn is None:
        return None
    receipts, before = (json.loads(turn["cost_receipts_json"] or "[]") for _ in range(2))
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
        for old in receipts:   # steps named before this amount came: it carries them
            if old.get("reason") in _OPEN and (old.get("seat"), old.get("channel")) == key[:2]:
                old["reason"] = duet_receipt.CARRIED
    if close:
        added += _close(conn, turn_id, turn["ts_start"], receipts)
    return (turn, receipts, added) if receipts != before else None


def book(turn_id: str, rows: list[dict[str, Any]], close: bool = False, ledger: Path | None = None) -> float:
    """Put the shim's late amounts on the turn's row; close: nothing more will come, so settle the rest from the ledger
    (this profile's, or the one given). -> the USD added (0.0 when all of it was there already)."""
    from plugins.blackbox import store

    late = [r for r in map(_receipt, rows) if r["ok"]]
    if not (late or close):
        return 0.0
    with store._connect(ledger) as conn:
        if _booked(conn, turn_id, late, close) is None:   # most sweeps: no write lock for nothing new
            return 0.0
        conn.execute("BEGIN IMMEDIATE")   # two processes may sweep one ledger
        now = _booked(conn, turn_id, late, close)
        if now is None:
            return 0.0
        turn, receipts, added = now
        doc = json.dumps(receipts, sort_keys=True)
        if not added:
            conn.execute("UPDATE turns SET cost_receipts_json = ? WHERE turn_id = ?", (doc, turn_id))
            return 0.0
        unknown = duet_receipt.price_receipt_calls([{"duet_receipt": r} for r in receipts])[2]
        # another provider's calls: their cost may be what an unsettled row lacks; a settled row has it
        others = turn["cost_status"] in _UNSETTLED and conn.execute(
            "SELECT 1 FROM turn_api_calls WHERE turn_id = ? AND COALESCE(lane_family, '') != 'aux' "
            "AND COALESCE(provider, '') != ? LIMIT 1", (turn_id, duet_receipt.PROVIDER)).fetchone()
        conn.execute(
            "UPDATE turns SET cost_usd = COALESCE(cost_usd, 0) + ?, cost_status = ?, cost_receipts_json = ? "
            "WHERE turn_id = ?",
            (added, "partial" if unknown or others else "estimated", doc, turn_id))
    return added


def sweep(url: str, ledger: Path | None = None, away: set[str] | None = None, until: float = float("inf")) -> None:
    """Ask for every Duet turn of this profile's ledger that is unsettled or ended just now (a settled one can have left a
    later call open). In a given ``ledger``, every one: a worker's turn can come home long after it ended; of this home's
    own, whose other turns have their watcher, the workers' ones. ``away``: the other hosts' shims that did not answer,
    shared by the sweeps of one pass. Stops at ``until`` (monotonic). Raises OSError when the shim is away or has no such
    verb."""
    from plugins.blackbox import store

    now, others, away = time.time(), _other_urls(), set() if away is None else away
    settled = "placement_host IS NOT NULL" if ledger == store._db_path() else "1"
    with store._connect(ledger) as conn:
        # random(): a pass that ends early leaves other turns each time
        turns = conn.execute(
            "SELECT turn_id, ts_end, cost_status FROM turns WHERE ts_start >= ? "
            "AND (provider = ? OR cost_receipts_json IS NOT NULL) "
            f"AND (cost_status IN (?, ?, ?) OR (ts_end >= ? AND {settled})) ORDER BY random()",
            (now - LOOKBACK_S, duet_receipt.PROVIDER, *_UNSETTLED, 0 if ledger else now - WATCH_S)).fetchall()
    for t in turns:
        if time.monotonic() >= until:
            return
        try:
            pending, rows = _ask(url, t["turn_id"])
            for other in others:
                if other in away:
                    continue
                try:
                    more, found = _ask(other, t["turn_id"], urlsplit(url).netloc)
                except OSError as exc:   # that host is away: the next sweep asks it again
                    _log_failure("shim %s" % other, exc)
                    away.add(other)
                    continue
                pending, rows = pending or more, rows + found
            if pending:   # book all of it at once: a row that looks settled is not asked about for long
                continue
            over = not away and t["cost_status"] in _UNSETTLED and (t["ts_end"] or now) < now - WATCH_S
            added = book(t["turn_id"], rows, over, ledger)
        except Exception as exc:   # this turn's own fault: the others are still asked about
            if isinstance(exc, OSError) and (not isinstance(exc, urllib.error.HTTPError) or exc.code == 404):
                raise   # no shim, or one without the verb
            _log_failure("turn %s" % t["turn_id"], exc)
            continue
        if added:
            logger.info("blackbox: turn %s cost %.4f USD more after it ended (Duet, estimated)", t["turn_id"], added)


def sweep_profiles(url: str) -> None:
    """One pass: :func:`sweep` this home's own ledger and that of every live profile under it (a named profile's home has
    none), for at most PASS_S and waiting for a shim that is away once."""
    from plugins.blackbox import store

    away: set[str] = set()
    until = time.monotonic() + PASS_S
    ledgers = [store._db_path(), *get_hermes_home().glob("profiles/*/blackbox/turns.db")]
    random.shuffle(ledgers)   # a pass that ends early leaves other ledgers each time
    for ledger in ledgers:
        home = ledger.parents[1]
        if home != get_hermes_home() and not named_profile_is_live(home):   # removed, its files still there
            continue
        try:
            sweep(url, ledger, away, until)
        except sqlite3.Error as exc:   # this ledger's own fault; a shim that is away (OSError) ends it for all
            _log_failure("ledger %s" % ledger, exc)


def _pass() -> None:
    try:
        # before this process's first Duet turn: the door its provider names
        url = duet_receipt.shim_url() or getattr(get_provider_profile(duet_receipt.PROVIDER), "base_url", None)
        if _loopback(url):
            sweep_profiles(url)
    except Exception as exc:
        _log_failure("profiles", exc)


def on_dispatch_tick(dry_run: bool = False, **_: Any) -> None:
    """The kanban dispatcher's tick: every PROFILES_EVERY_S a pass in the background, whether or not this process has Duet
    turns of its own."""
    global _profiles_due
    from plugins import blackbox

    if dry_run or not blackbox._config():
        return
    with _lock:
        if time.monotonic() < _profiles_due:
            return
        _profiles_due = time.monotonic() + PROFILES_EVERY_S
    # copy_context: the profile home is a ContextVar
    threading.Thread(target=contextvars.copy_context().run, args=(_pass,), name="blackbox-duet-late-profiles",
                     daemon=True).start()


def _log_failure(what: str, exc: Exception) -> None:
    if isinstance(exc, OSError):   # a shim without the verb, or one that restarts: the row stays as it is
        logger.debug("blackbox: late Duet spend not read (%s): %s", what, exc)
    else:
        logger.warning("blackbox: late Duet spend not booked (%s)", what, exc_info=exc)


def _watch(url: str, key: str) -> None:
    while True:
        with _lock:   # with watch(): a turn that ends now either moves the end on or starts the next watcher
            if time.monotonic() >= _watching[key]:
                del _watching[key]
                return
        time.sleep(EVERY_S)
        try:
            sweep(url)
        except Exception as exc:
            _log_failure("sweep", exc)


def watch(record: Any) -> None:
    """After a turn's row is written: look for late amounts in the background, one watcher per ledger."""
    from plugins.blackbox import store

    url = duet_receipt.shim_url()
    if not url or not (record.cost_receipts or duet_receipt.is_duet_route(record.provider)):
        return
    key = str(store._db_path())
    with _lock:
        running = key in _watching
        _watching[key] = time.monotonic() + WATCH_S + 2 * EVERY_S   # one sweep past WATCH_S closes the turn (_close)
    if running:
        return
    # copy_context: the profile home is a ContextVar
    threading.Thread(target=contextvars.copy_context().run, args=(_watch, url, key), name="blackbox-duet-late",
                     daemon=True).start()
