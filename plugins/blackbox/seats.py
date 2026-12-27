"""``/cost seats``: which subscription seat served each call of one conversation (t_6bc0c975).

Read-only (every database opens ``mode=ro``) and telemetry only. The view never guesses a seat: a call whose seat is
not proven stays blank, with the reason. A seat is proven by

* a receipt: ``turn_api_calls.sub_key`` as the serving relay or the used credential named it. A name the record path
  derived from the provider's own name (a pinned lane without a receipt) is not one.
* a CPA link: hermes-home's ``subs-cpa-links.py`` matched the call's request id to one usage row whose figures agree;
  the seat is that ledger row's. Joined by request id only, never by time.

A switch is reported between answered main-line calls; each child session has its own line. Auxiliary calls and MoA
advisors are listed and never count as a switch; the MoA aggregator writes the reply, so it does.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator
from zoneinfo import ZoneInfo

from hermes_constants import get_default_hermes_root, get_hermes_home
from plugins.blackbox import card, store

DEFAULT_CALLS = 40
MAX_CALLS = 200

_CHUNK = 400
_PT = ZoneInfo("America/Los_Angeles")
_USABLE_LINKS = ("linked", "claude_input_counts_cache")
_UNLINKED = ("pending", "no_row")
# Lanes whose recorded key is a constant, also on auxiliary rows, which do not carry ``attribution='pinned'``.
_CONSTANT_KEY_PROVIDERS = ("gemini-bridge", "openrouter")

_TURN_COLUMNS = "turn_id, parent_turn_id, platform, chat_id, is_subagent, ts_end, api_calls, interrupted, terminal_error"
# The parent row of a MoA call, which only sums its physical calls.
_VIRTUAL = "(sub_harness IS NOT NULL AND parent_call_id IS NULL)"
# The member of a MoA call the writer appends last: the aggregator, whose reply the call returned.
_AGGREGATOR = ("(parent_call_id IS NOT NULL AND seq = (SELECT MAX(m.seq) FROM turn_api_calls m"
               " WHERE m.turn_id = turn_api_calls.turn_id AND m.parent_call_id = turn_api_calls.parent_call_id))")


@dataclass
class Call:
    turn_id: str
    seq: int
    ts: float
    provider: str
    lane: str
    http_status: int | None
    answered: bool
    child: bool
    aux: str  # the auxiliary task, or ""
    moa: str  # "MoA advisor", "MoA aggregator", or ""
    deferred: bool  # the relay reports this call's usage on a later call of the turn; the row's zeros are not measured
    cache_read: int | None
    cache_write: int | None
    request_id: str | None  # CPA only
    seat: str | None = None
    source: str = ""  # "receipt" | "CPA link", or why ``seat`` is blank
    final: bool = False

    @property
    def main_line(self) -> bool:
        return not self.aux and self.moa != "MoA advisor"


@dataclass
class History:
    calls: list[Call]  # grouped by turn, oldest turn first
    more: bool  # the conversation has older calls than these
    unrecorded_turns: int  # turns that made calls but have no per-call rows


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _chunked(conn: sqlite3.Connection, sql: str, keys: Iterable[str], before: tuple = (), after: tuple = ()) -> Iterator[sqlite3.Row]:
    """Rows of *sql* over *keys*, bound where it says ``{keys}``."""
    ordered = sorted(keys)
    for i in range(0, len(ordered), _CHUNK):
        part = ordered[i:i + _CHUNK]
        yield from conn.execute(sql.format(keys=",".join("?" * len(part))), (*before, *part, *after)).fetchall()


def _key_platform(session_key: str) -> str:
    """The platform of ``agent:<profile>:<platform>:...``; chats of two platforms may share a chat id."""
    parts = session_key.split(":")
    return parts[2] if len(parts) > 2 and parts[0] == "agent" else ""


def _conversation_turns(conn: sqlite3.Connection, platforms: tuple[str, ...], chat_id: str,
                        session_key: str) -> dict[str, sqlite3.Row]:
    """Every turn of the conversation and every delegated turn below them.

    Not cut by turn times: a turn that started or ended early or late can still hold one of the newest calls.
    A child turn names its parent's session key (then it also carries the parent's chat id) or, outside the gateway, its
    parent's session id, which is the parent's own turn-id prefix.
    """
    turns = {row["turn_id"]: row for row in conn.execute(
        f"SELECT {_TURN_COLUMNS} FROM turns WHERE platform IN ({','.join('?' * len(platforms))}) AND chat_id = ?",
        (*platforms, chat_id))}
    children: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute(f"SELECT {_TURN_COLUMNS} FROM turns WHERE is_subagent = 1 AND parent_turn_id <> ''"):
        parent = row["parent_turn_id"]
        if row["platform"] == "subagent" and row["chat_id"] == chat_id \
                and (parent == session_key or _key_platform(parent) in platforms):
            turns[row["turn_id"]] = row
        else:
            children.setdefault(parent, []).append(row)
    parents = [turn_id.split(":", 1)[0] for turn_id in turns]
    while parents:
        for row in children.pop(parents.pop(), ()):
            turns[row["turn_id"]] = row
            parents.append(row["turn_id"].split(":", 1)[0])
    return turns


def _call(row: sqlite3.Row, turn: sqlite3.Row) -> Call:
    attribution, provider, status = row["attribution"] or "", row["provider"] or "", row["http_status"]
    moa = "" if row["parent_call_id"] is None else "MoA aggregator" if row["aggregator"] else "MoA advisor"
    call = Call(
        turn_id=row["turn_id"], seq=row["seq"], ts=row["ts"] or 0.0, provider=provider,
        lane=row["lane_family"] or "", http_status=status,
        answered=status == 200 or (status is None and bool(row["output_tokens"])),
        child=bool(turn["is_subagent"]),
        aux=attribution.partition(":")[2] or "task" if store.is_aux_attribution(attribution) else "",
        moa=moa, deferred=bool(row["usage_deferred"]),
        cache_read=row["cache_read"], cache_write=row["cache_write"], request_id=row["cpa_request_id"])
    key = (row["sub_key"] or "").strip()
    if key and key not in ("none", provider) and attribution != "pinned" and provider not in _CONSTANT_KEY_PROVIDERS:
        if "@" in key:
            call.source = "withheld, not an opaque id"
        else:
            call.seat, call.source = key, "receipt"
    return call


def _link_cpa_seats(calls: list[Call]) -> None:
    """Fill the seat, or the reason there is none, of CPA calls that carry no receipt."""
    todo = [c for c in calls if not c.source and store.lane_family(c.provider) == "cpa"]
    if not todo:
        return
    home, root = get_hermes_home(), get_default_hermes_root()
    name = "default" if home.resolve() == root.resolve() else home.name
    ledger_dir = root / "var" / "ledger"
    try:
        with closing(_open(ledger_dir / "cpa-links.db")) as conn:
            began = conn.execute("SELECT ts FROM capture_start WHERE store = ?", (name,)).fetchone()
            links = {(r["turn_id"], r["seq"], r["request_id"]): r["state"] for r in _chunked(
                conn, "SELECT turn_id, seq, request_id, state FROM links WHERE store = ? AND turn_id IN ({keys})",
                {c.turn_id for c in todo}, before=(name,))}
        usable = {c.request_id for c in todo
                  if c.request_id and links.get((c.turn_id, c.seq, c.request_id)) in _USABLE_LINKS}
        seats: dict[str, str | None] = {}
        if usable:
            with closing(_open(ledger_dir / "ledger.db")) as conn:
                # Unary +source keeps the planner on the primary key.
                seats = {r["request_id"]: r["sub_key"] for r in _chunked(
                    conn, "SELECT request_id, sub_key FROM external_calls WHERE request_id IN ({keys})"
                          " AND +source = 'cliproxyapi'", usable)}
    except sqlite3.Error:
        for call in todo:
            call.source = "CPA link data not readable" if call.request_id else ""
        return
    for call in todo:
        if not call.request_id:
            if began is None or call.ts < began["ts"]:
                call.source = "before capture"
            continue
        state = links.get((call.turn_id, call.seq, call.request_id))
        seat = seats.get(call.request_id) if state in _USABLE_LINKS else None
        if seat and seat != "none" and "@" not in seat:
            call.seat, call.source = seat, "CPA link"
        elif state is None or state in _UNLINKED:
            call.source = "no linked usage row yet"
        elif state not in _USABLE_LINKS:
            call.source = "usage row disagrees"


def seat_history(platforms: tuple[str, ...], chat_id: str, limit: int = DEFAULT_CALLS,
                 session_key: str = "") -> History:
    """The newest *limit* recorded calls of one conversation and its delegated children.

    A turn's calls appear once its ``turns`` row lands. The virtual parent row of a MoA call is skipped; its physical
    calls are listed.
    """
    path = store._db_path()
    if not path.exists():
        return History([], False, 0)
    with closing(_open(path)) as conn:
        turns = _conversation_turns(conn, platforms, chat_id, session_key)
        rows = list(_chunked(
            conn, "SELECT turn_id, seq, ts, provider, lane_family, sub_key, attribution, http_status, output_tokens,"
                  f" cache_read, cache_write, usage_deferred, parent_call_id, {_AGGREGATOR} AS aggregator, cpa_request_id"
                  " FROM turn_api_calls"
                  f" WHERE turn_id IN ({{keys}}) AND NOT {_VIRTUAL}"
                  " ORDER BY ts DESC, turn_id DESC, seq DESC LIMIT ?", turns, after=(limit + 1,)))
        rows.sort(key=lambda r: (r["ts"] or 0.0, r["turn_id"], r["seq"]), reverse=True)
        more, rows = len(rows) > limit, rows[:limit]
        oldest = min((r["ts"] or 0.0 for r in rows), default=0.0) if more else 0.0
        # A turn that ended before the oldest call shown is older than this list.
        recent = {turn_id for turn_id, t in turns.items() if t["api_calls"] and (t["ts_end"] or 0.0) >= oldest}
        unrecorded = recent - {r[0] for r in _chunked(
            conn, "SELECT DISTINCT turn_id FROM turn_api_calls WHERE turn_id IN ({keys})", recent)}
    calls = [_call(row, turns[row["turn_id"]]) for row in rows]
    _link_cpa_seats(calls)
    for call in calls:
        if call.seat is None and not call.answered:
            call.source = "failed"
        call.source = call.source or "no receipt"

    started: dict[str, float] = {}
    for call in reversed(calls):
        started.setdefault(call.turn_id, call.ts)
    calls.sort(key=lambda c: (started[c.turn_id], c.turn_id, c.seq))
    # The newest answered main-line call of a turn that ran to its end is the response the turn returned.
    last = {c.turn_id: c for c in calls if c.answered and c.main_line}
    for turn_id, call in last.items():
        turn = turns[turn_id]
        call.final = not turn["interrupted"] and not turn["terminal_error"]
    return History(calls, more, len(unrecorded))


@dataclass
class _Line:
    """Where one line of calls (the conversation's own, or one child session's) stands."""

    provider: str
    seat: str | None  # the last proven seat on ``provider``
    unknown: int  # answered calls without a seat since then
    cache_read: str


def _switch(line: _Line | None, call: Call) -> str:
    """The switch note above *call*, or ""."""
    if line is None:
        return ""
    cache = f"cache read {line.cache_read} → {_cache(call, call.cache_read)}"
    if line.provider != call.provider:
        # Only a seat proven on the call just before the change is named as the one left.
        left = line.seat if line.seat and not line.unknown else "seat unknown"
        return f"⇄ provider switch: {line.provider}/{left} → {call.provider}/{call.seat or 'seat unknown'} · {cache}"
    if line.seat and call.seat and line.seat != call.seat:
        gap = f" · {line.unknown} call(s) with unknown seat between" if line.unknown else ""
        return f"⇄ seat switch: {line.seat} → {call.seat} · {cache}{gap}"
    return ""


def switches(calls: list[Call]) -> dict[tuple[str, int], str]:
    """{(turn_id, seq): note} for each answered main-line call whose provider or proven seat changed."""
    lines: dict[str, _Line] = {}
    notes = {}
    for call in sorted(calls, key=lambda c: (c.ts, c.turn_id, c.seq)):  # turns can overlap
        if not call.answered or not call.main_line:
            continue
        key = call.turn_id.split(":", 1)[0] if call.child else ""
        line = lines.get(key)
        note = _switch(line, call)
        if note:
            notes[(call.turn_id, call.seq)] = note
        if line is None or line.provider != call.provider:
            line = lines[key] = _Line(call.provider, None, 0, "")
        if call.seat:
            line.seat, line.unknown = call.seat, 0
        else:
            line.unknown += 1
        line.cache_read = _cache(call, call.cache_read)
    return notes


def _cache(call: Call, value: int | None) -> str:
    """A cache figure of *call*; one the relay reports on a later call is never shown as a measured zero."""
    if call.deferred:
        return "deferred"
    return "?" if value is None else card.humanize_tokens(value)


def _counts(counter: Counter) -> str:
    return ", ".join(f"{name} {n}" for name, n in counter.most_common())


def _call_line(call: Call) -> str:
    lane = f" [{call.lane}]" if call.lane and call.lane not in (call.provider, "aux") else ""
    outcome = ("final response" if call.final else "answered") if call.answered \
        else f"attempt failed ({call.http_status or 'no status'})"
    tags = "".join(f" · {tag}" for tag in (call.aux and f"aux {call.aux}", call.moa) if tag)
    return (f"  {call.seq}. {call.provider or '(no provider)'}{lane} · seat {call.seat or f'— ({call.source})'} · "
            f"{outcome}{tags} · "
            + ("cache deferred to a later call" if call.deferred else
               f"cache read {_cache(call, call.cache_read)}, write {_cache(call, call.cache_write)}"))


def render(history: History) -> str:
    calls = history.calls
    unrecorded = f"{history.unrecorded_turns} turn(s) have no per-call records (before capture)"
    if not calls:
        return f"No calls to show: {unrecorded}." if history.unrecorded_turns else "No calls recorded for this channel."
    notes = switches(calls)
    known, blank = Counter(c.source for c in calls if c.seat), Counter(c.source for c in calls if not c.seat)
    child_turns = {c.turn_id for c in calls if c.child}
    lines = [
        f"Seat history: {'newest ' if history.more else ''}{len(calls)} calls in {len({c.turn_id for c in calls})} turns"
        f" ({len(child_turns)} child), {len(notes)} switch(es)",
        f"Seat known: {known.total()} of {len(calls)}" + (f" ({_counts(known)})" if known else "")
        + (f". Blank: {blank.total()} ({_counts(blank)})" if blank else ""),
    ]
    if history.unrecorded_turns:
        lines.append(f"Not listed: {unrecorded}")
    turn_id = None
    for call in calls:
        if call.turn_id != turn_id:
            turn_id = call.turn_id
            when = datetime.fromtimestamp(call.ts, tz=_PT).strftime("%m/%d %H:%M:%S")
            lines.extend(["", f"{'↳ Child turn' if call.child else 'Turn'} {turn_id} · {when} PT"])
        if (turn_id, call.seq) in notes:
            lines.append(f"  {notes[(turn_id, call.seq)]}")
        lines.append(_call_line(call))
    return "\n".join(lines)


def view(platforms: tuple[str, ...], chat_id: str, count: str, session_key: str) -> str:
    """The text of ``/cost seats [count]``."""
    if count and not count.isdecimal():
        return "Usage: /cost seats [number of calls]"
    limit = min(max(int(count), 1), MAX_CALLS) if count else DEFAULT_CALLS
    return render(seat_history(platforms, chat_id, limit, session_key))
