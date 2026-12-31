"""The ready lane's turns: a card is decided with the board's dispatch lock handed back, and started under it (t_64d384ee).

Deciding reads profiles, models, PR state and file overlap, 7.5 s per start on the Studio on 2026-12-27, and none of it
needs the lock. Booking a host slot and claiming the card do. So a turn reads the card
(:func:`~hermes_cli.kanban_records.card_facts`), decides, and in :meth:`ReadyTurns.settle` takes the lock and asks
whether what it read still stands. A card is never started on facts that moved:

* it is no longer ready, or somebody claimed it: its turn is over;
* a column its route was chosen from moved (body, skills, assignee, origin ...): the next tick routes it again;
* anything else moved, or another run started on this board (an admit, a second dispatcher: the caps, the PR owner and
  the file overlap were judged without it), or this tick's budget shrank: the same card has its turn again at once, and
  that one is decided with the lock held from start to claim.

A gate that blocks the card asks the same before it writes: a stale refusal must not end a run started meanwhile.
"""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterator
from typing import Any, Optional

from hermes_cli import kanban_db as _kb
from hermes_cli.kanban_records import card_facts

_log = logging.getLogger(__name__)

# Routed columns a gate of the turn itself may write: a reaped or handed-over workspace it makes good. They cost a second
# turn, which starts the card in this tick as before. So does the default assignee, on a card that had none.
_OWN_WRITES = frozenset({"workspace_kind", "workspace_path", "branch_name"})


class ReadyTurns:
    """The routed ready rows, one turn each; a card asked again gets its second turn right behind the first. ``active``:
    each turn starts with the lock handed back (``release``) and :meth:`settle` takes it again (``hold``); otherwise the
    caller holds the lock throughout (``kanban admit``, ``narrow_lock: false``) and a turn is one plain pass. ``budget``:
    what is left to this tick, now. Built when routing is done, with the lock held."""

    def __init__(self, conn: sqlite3.Connection, rows: list, *, active: bool, release: Callable[[], None],
                 hold: Callable[[], None], budget: Callable[[], Any],
                 more: Callable[[], list] = lambda: []) -> None:
        self.routed = rows
        self._conn, self._turns, self._active = conn, list(rows), active
        self._release, self._hold, self._budget, self._more = release, hold, budget, more
        self._index = 0
        self._read: Any = None                          # (facts, budget) of a turn decided without the lock
        self._again: Optional[dict[str, Any]] = None    # the row as it is now, for the same card's second turn
        # Routing itself clears the origin of a card whose old host has nothing left of it, and routes the card on that.
        self._origins = {r["id"]: task.origin_host for r in rows
                         if active and r["origin_host"] and (task := _kb.get_task(conn, r["id"])) is not None}

    def __iter__(self) -> Iterator[Any]:
        for self._index, row in enumerate(self._rows()):
            if row is self._again:
                self._again = self._read = None
            elif self._active:
                self._release()
                self._read = card_facts(self._conn, row["id"]), self._budget()
            yield row

    def _rows(self) -> Iterator[Any]:
        """Every turn in order: settle() inserts a second turn behind the running one, and when the last is
        done ``more`` is asked for the cards that are ready again (a host stopped before it started them)."""
        at = 0
        while at < len(self._turns) or self._turns.extend(self._more()) or at < len(self._turns):
            yield self._turns[at]
            at += 1

    def __getitem__(self, where: slice) -> list:
        return self._turns[where]

    def _moved(self, row: Any, now: dict[str, Any]) -> bool:
        """Whether a column the card was routed on is no longer what routing left."""
        routed = {**dict(row), "origin_host": self._origins.get(row["id"], row["origin_host"])}
        if not routed["assignee"]:
            del routed["assignee"]
        return any(now[k] != v for k, v in routed.items() if k not in _OWN_WRITES)

    def settle(self, row: Any) -> bool:
        """Take the lock; whether the card may start, or be blocked, on what this turn read."""
        if self._read is None:
            return True         # held since before the first read
        self._hold()
        now = card_facts(self._conn, row["id"])
        if now is None or now["status"] != "ready" or now["claim_lock"] is not None:
            _log.info("kanban dispatch: %s left ready while it was decided; not started", row["id"])
            return False
        if self._moved(row, now):
            _log.info("kanban dispatch: %s was edited after it was routed; the next tick routes it again", row["id"])
            return False
        if (now, self._budget()) != self._read:
            self._again = now
            self._turns.insert(self._index + 1, now)
            return False
        return True

    def unclaimed(self, row: Any) -> bool:
        """Take the lock; whether nobody claimed the card meanwhile, so its files are this tick's to clean up."""
        self._hold()
        now = card_facts(self._conn, row["id"])
        return now is not None and now["claim_lock"] is None


def claim_refusal(exc: RuntimeError) -> str:
    """What a claim refused by the linear door is booked as; any other error is raised again."""
    code = str(getattr(exc, "code", ""))
    if not code.startswith("linear_"):
        raise exc
    detail = getattr(exc, "detail", "")
    return f"{code} ({detail})" if detail else code


def note_lane_route(conn: sqlite3.Connection, claimed: Any, source: Optional[str]) -> None:
    """Record the lane-override route on the run (in-memory only on the
    card) so a rate-limited close is charged to the pool that served it."""
    if source is None or not claimed.provider_override:
        return
    with _kb.write_txn(conn):
        _kb._append_event(conn, claimed.id, "dispatch_lane_route", {
            "provider": claimed.provider_override, "model": claimed.model_override,
        }, run_id=claimed.current_run_id)


def fallback_route_source(source, selection):
    """The route source of a start that took a fallback, for its spawn line."""
    if selection[1].get("reason") == "pool_shed":
        return (f"pool-shed({source}; {selection[1]['pool']} eligible "
                f"{selection[1]['eligible']}, priority <= {selection[1]['max_priority']})")
    if selection[1].get("reason") == "duet_credit":
        return (f"duet-credit({source}; ${selection[1]['lapsing_24h_usd']:.0f} lapses in 24 h, "
                f"card {selection[1]['on_duet']} of {selection[1]['cap']})")
    skipped = selection[1].get("fallback_skipped")
    if not skipped:
        return f"dispatch-fallback(capped {source})"
    return (f"dispatch-fallback(capped {source}; "
            f"skipped {_kb._format_skipped_rungs(skipped)})")
