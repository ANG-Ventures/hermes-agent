"""``hermes kanban cost <card>``: what a card cost, from the Blackbox records. Read-only.

A run's turns are found two ways: ``turns.chat_id`` = the card id, and the run's worker session id
(:func:`session_turn_ids`; a killed or reclaimed run can leave calls with no turn row, or a row with no chat id).
Dollars are priced per ``turn_api_calls`` row, because ``turns.model`` holds only a turn's last model. A turn
with no call rows falls back to its stored row. Every database is opened ``mode=ro``.
"""

from __future__ import annotations

import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from hermes_cli.sqlite_safe_read import connect_tracked
from hermes_constants import get_default_hermes_root

HEADER = "Dollars are list price (notional) and exclude operator chat time."
_SLACK_S = 10
_TOKENS = ("input_tokens", "output_tokens", "cache_read", "cache_write")


def _open_ledger(path: Path) -> sqlite3.Connection:
    conn = connect_tracked(f"{path.resolve().as_uri()}?mode=ro", tracking_path=path, uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _stores(root: Path) -> dict[str, Path]:
    """profile name -> that profile's home."""
    homes = {"default": root}
    homes.update({p.name: p for p in sorted((root / "profiles").glob("*")) if p.is_dir()})
    return homes


def _session_turn_ids(db: sqlite3.Connection, table: str, session_id: str) -> tuple[str, tuple]:
    """``(sql, args)`` for the ids of a session's turns in *table* (``turns`` or ``turn_api_calls``): the session is the id's
    prefix, or for an id that names none (a claimed ``trn_...``) the row's ``session_id``."""
    # ';' sorts right after ':' -> a PK range scan, no LIKE
    sql, args = f"SELECT turn_id FROM {table} WHERE turn_id >= ? AND turn_id < ?", (session_id + ":", session_id + ";")
    if _has_session(db, table):
        sql, args = f"{sql} UNION SELECT turn_id FROM {table} WHERE session_id = ?", (*args, session_id)
    return sql, args


def _has_session(db: sqlite3.Connection, table: str) -> bool:
    """A ledger no current process has written yet lacks the column; it is opened read-only here."""
    return any(row[1] == "session_id" for row in db.execute(f"PRAGMA table_info({table})"))


def session_totals(ledger: Path, session_id: str, columns: str) -> tuple:
    """The aggregate *columns* over the ``turns`` rows of one session."""
    with closing(_open_ledger(ledger)) as db:
        ids, args = _session_turn_ids(db, "turns", session_id)
        return tuple(db.execute(f"SELECT {columns} FROM turns WHERE turn_id IN ({ids})", args).fetchone())


def _bucket() -> dict:
    return {**dict.fromkeys(_TOKENS, 0), "usd": 0.0, "priced": 0, "unpriced": 0, "from_row": 0, "records": 0}


def _add(into: dict, row: dict, usd: float | None) -> None:
    for key in _TOKENS:
        into[key] += row.get(key) or 0
    into["records"] += 1
    if usd is None:
        into["unpriced"] += 1
    else:
        into["usd"] += usd
        into["priced"] += 1


def _price_call(call: dict) -> float | None:
    from plugins.blackbox.cost import compute_turn_cost
    from plugins.blackbox.store import _ledger_call

    item = _ledger_call(*(call.get(k) for k in (*_TOKENS, "reasoning", "provider", "model")))
    if call.get("ts"):
        item["priced_at"] = datetime.fromtimestamp(call["ts"], timezone.utc)
    if call.get("corrected_prompt_tokens") is not None:
        item["tier_prompt_tokens"] = call["corrected_prompt_tokens"]
        item["tier_requests"] = call.get("upstream_requests")
    usd, status, _ = compute_turn_cost(item["model"], item["provider"], None, [item])
    return None if status == "unknown" else usd


def _session_ids(home: Path, card: str, start: float, end: float) -> set[str]:
    """Sessions started inside the run window whose first user message is this card's kickoff."""
    path = home / "state.db"
    if not path.is_file() or not path.stat().st_size:
        return set()
    kickoff = re.compile(rf"\s*work kanban task {re.escape(card)}(?![0-9A-Za-z_])")
    found = set()
    with closing(_open_ledger(path)) as conn:
        for row in conn.execute("SELECT id FROM sessions WHERE started_at BETWEEN ? AND ?", (start, end)):
            first = conn.execute(
                "SELECT content FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 1",
                (row["id"],),
            ).fetchone()
            if first and kickoff.match(str(first["content"] or "")):
                found.add(row["id"])
    return found


def _worker_runs(history: list, spawned: set[int], now: float) -> list[dict]:
    """The runs that had a worker, each with its time window and recorded session id.

    Event GC drops old ``spawned`` events, so the run row's own pid or session id counts too.
    """
    def meta(run) -> dict:
        return run.metadata if isinstance(run.metadata, dict) else {}

    workers = [r for r in history if r.id in spawned or r.worker_pid or meta(r).get("worker_session_id")]
    runs = []
    for i, run in enumerate(workers):
        nxt = workers[i + 1].started_at if i + 1 < len(workers) else now
        runs.append({"id": run.id, "profile": run.profile, "outcome": run.outcome,
                     "session_id": meta(run).get("worker_session_id"), "start": run.started_at,
                     "window": (run.started_at - _SLACK_S, (run.ended_at or nxt) + _SLACK_S)})
    return runs


def card_cost(card: str, history: list, spawned: set[int], root: Path | None = None,
              now: float | None = None) -> dict:
    """``{"runs": [run + bucket], "outside": bucket, "unreadable": [str]}`` for ``card``."""
    root = root or get_default_hermes_root()
    runs = _worker_runs(history, spawned, now or time.time())
    for run in runs:
        run["cost"] = _bucket()
    outside, unreadable, seen = _bucket(), [], set()
    if not runs:
        return {"runs": runs, "outside": outside, "unreadable": unreadable}
    since = min(r["window"][0] for r in runs)
    homes = _stores(root)

    # profile -> session id -> run; None = several runs claim it, so each turn goes by its time
    sessions: dict[str, dict[str, dict | None]] = {}
    recorded = {(r["profile"] or "default", r["session_id"]) for r in runs if r["session_id"]}
    for run in runs:
        profile = run["profile"] or "default"
        home = homes.get(profile)
        if home is None:
            continue
        ids = set()
        try:
            ids = _session_ids(home, card, *run["window"])
        except sqlite3.Error as exc:
            unreadable.append(f"{home / 'state.db'}: {exc}")
        # a run's recorded session id beats another run's window search
        ids = {sid for sid in ids if (profile, sid) not in recorded}
        if run["session_id"]:
            ids.add(run["session_id"])
        for sid in ids:
            claims = sessions.setdefault(profile, {})
            claims[sid] = None if sid in claims else run

    for profile, home in homes.items():
        path = home / "blackbox" / "turns.db"
        if not path.is_file():
            continue
        try:
            with closing(_open_ledger(path)) as db:
                turns: dict[str, dict | None] = {}  # turn_id -> run named by its session, else None
                for sid, run in sessions.get(profile, {}).items():
                    for table in ("turns", "turn_api_calls"):
                        for r in db.execute(*_session_turn_ids(db, table, sid)):
                            turns[r["turn_id"]] = run
                for r in db.execute(
                    "SELECT turn_id FROM turns WHERE ts_start >= ? AND chat_id = ?", (since, card)):
                    turns.setdefault(r["turn_id"], None)
                _add_delegated(db, since, sessions.get(profile, {}), turns)
                for turn_id, run in turns.items():
                    if turn_id not in seen:
                        seen.add(turn_id)
                        _add_turn(db, turn_id, run, runs, outside)
        except sqlite3.Error as exc:
            unreadable.append(f"{path}: {exc}")
    return {"runs": runs, "outside": outside, "unreadable": unreadable}


def _add_delegated(db: sqlite3.Connection, since: float, sessions: dict, turns: dict) -> None:
    """Add ``delegate_task`` children: their rows name only the parent session, in ``parent_turn_id``."""
    parents = {turn_id.split(":", 1)[0]: run for turn_id, run in turns.items()}
    if _has_session(db, "turns"):
        for turn_id in [t for t in turns if ":" not in t]:
            row = db.execute("SELECT session_id FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
            if row and row["session_id"]:
                parents[row["session_id"]] = turns[turn_id]
    parents |= sessions
    children = db.execute(
        "SELECT turn_id, parent_turn_id FROM turns WHERE ts_start >= ? AND parent_turn_id != ''", (since,)).fetchall()
    grew = True
    while grew:  # a grandchild names the child's session
        grew = False
        for row in children:
            parent = str(row["parent_turn_id"]).split(":", 1)[0]
            if row["turn_id"] not in turns and parent in parents:
                turns[row["turn_id"]] = parents[parent]
                parents.setdefault(row["turn_id"].split(":", 1)[0], parents[parent])
                grew = True


def _add_turn(db: sqlite3.Connection, turn_id: str, run: dict | None, runs: list[dict], outside: dict) -> None:
    row = db.execute("SELECT * FROM turns WHERE turn_id = ?", (turn_id,)).fetchone()
    row = dict(row) if row else None
    calls = [dict(c) for c in db.execute("SELECT * FROM turn_api_calls WHERE turn_id = ? ORDER BY seq", (turn_id,))]
    # A composite (MoA) virtual row repeats the sum of its children: count the children only.
    parents = {c["parent_call_id"] for c in calls if c.get("parent_call_id") is not None}
    calls = [c for c in calls if c["seq"] not in parents]
    if run is None:
        # a killed worker's turn has no row: its first call dates it
        ts = (row or {}).get("ts_start") or min((c["ts"] for c in calls if c.get("ts")), default=0)
        held = [r for r in reversed(runs) if r["window"][0] <= ts <= r["window"][1]]
        # a run already started at ``ts`` beats the next one's leading slack
        run = next((r for r in held if r["start"] <= ts), held[0] if held else None)
    into = run["cost"] if run else outside
    for call in calls:
        if any(call.get(k) is None or call.get(k) for k in _TOKENS):
            _add(into, call, _price_call(call))
    if not calls and row and any(row.get(k) for k in _TOKENS):
        _add(into, row, row.get("cost_usd"))
        into["from_row"] += 1
        if row.get("cost_status") == "partial" and row.get("cost_usd") is not None:
            into["unpriced"] += 1  # the stored figure omits a call: the total is a lower bound


def _money(bucket: dict) -> str:
    return f"${bucket['usd']:.2f}" if bucket["priced"] else "unpriced"


def _line(label: str, bucket: dict) -> str:
    return (f"{label}  in {bucket['input_tokens']:,}  out {bucket['output_tokens']:,}  "
            f"cache read {bucket['cache_read']:,}  cache write {bucket['cache_write']:,}  {_money(bucket)}")


def render(card: str, report: dict) -> str:
    runs, outside = report["runs"], report["outside"]
    lines = [HEADER, f"card {card}"]
    total, unmatched = _bucket(), 0
    for run in runs:
        label = f"run {run['id']}  {run['profile']}  {run['outcome'] or 'running'}"
        if run["cost"]["records"]:
            lines.append(_line(label, run["cost"]))
        else:
            unmatched += 1
            lines.append(f"{label}  unmatched")
    if outside["records"]:
        lines.append(_line("outside any run window", outside))
    for bucket in [r["cost"] for r in runs] + [outside]:
        for key in total:
            total[key] += bucket[key]
    if not runs:
        lines.append("no worker runs")
    elif not total["records"]:
        lines.append(f"total  unmatched ({unmatched}/{len(runs)} runs)")
    else:
        lines.append(_line(f"total  {len(runs) - unmatched}/{len(runs)} runs matched", total))
    if total["records"] and (unmatched or total["unpriced"] or report["unreadable"]):
        lines.append(f"total is a lower bound: {unmatched} unmatched run(s), {total['unpriced']} unpriced record(s)")
    if total["from_row"]:
        lines.append(f"{total['from_row']} turn(s) had no per-call rows: priced from the stored turn row")
    lines += [f"unreadable: {item}" for item in report["unreadable"]]
    return "\n".join(lines)
