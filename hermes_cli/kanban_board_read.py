"""What the dashboard's board view reads: which cards it shows, and their diagnostics."""
from __future__ import annotations

import re
import sqlite3
from typing import Optional

from hermes_cli import kanban_db
from hermes_cli import kanban_diagnostics as kd

#: Done cards on a first load. A busy board finishes 400-800 cards a day, so 200 is the last several hours;
#: at ~1.5 KB a card it is ~0.3 MB. Older ones come with "show more" (a larger ``done_limit``) or a search.
DONE_LIMIT = 200
#: The rollups bind one SQL variable per card and SQLite's stock limit is 32,766.
DONE_LIMIT_MAX = 20_000

# Newest completion first. A writer that bypassed complete_task can leave text: an ISO stamp sorts by its time,
# anything else last (the sort in the dashboard's get_board orders the chosen cards the same way).
_COMPLETED_KEY = ("CASE WHEN typeof(completed_at) IN ('integer', 'real') THEN completed_at "
                  "ELSE CAST(strftime('%s', completed_at) AS INTEGER) END")


def recorded_homes(conn: sqlite3.Connection, card_ids: list[str], viewer_filter: tuple[str, list[str]]):
    """Channel labels and ownership for the visible page, resolving each recorded chat once."""
    recorded, matches = {}, set()
    from hermes_cli import conversations

    clause, params = viewer_filter
    chats = {}
    for tid, cid, mine in conn.execute(
        f"SELECT id, home_conversation_id, {clause} FROM tasks WHERE id IN ({_placeholders(card_ids)})",
        [*params, *card_ids],
    ):
        if mine:
            matches.add(tid)
        if cid:
            if cid not in chats:
                try:
                    chats[cid] = conversations.get(cid)
                except conversations.ConversationStoreUnavailable:
                    chats[cid] = None
            chat = chats[cid]
            recorded[tid] = (chat.platform, chat.chat_id) if chat else None
    return recorded, matches


def board_tasks(
    conn: sqlite3.Connection, *, equals: dict[str, Optional[str]], include_archived: bool, q: str,
    home: Optional[str], viewer_home: frozenset[str], worker_created: set[str], done_limit: int,
    viewer_filter: Optional[tuple[str, list[str]]] = None,
) -> tuple[list[kanban_db.Task], int]:
    """``(cards in dispatch order, done cards matching in total)``: every matching open card plus the newest
    ``done_limit`` done ones. The filters run here because the client only holds part of the done column."""
    where, params = "1=1", []
    for col, val in equals.items():
        if val:
            where += f" AND {col} = ?"
            params.append(val)
    if home == "unstamped":
        # ``unhomed`` is the stored form of "no home session"; Task.from_row reads it as None.
        where += " AND TRIM(COALESCE(session_id, '')) IN ('', ?)"
        params.append(kanban_db.UNHOMED_SESSION)
    elif home == "this":
        clause, values = viewer_filter or kanban_db.home_filter(viewer_home)
        where += f" AND {clause}"
        params.extend(values)
    elif home == "worker":
        where += f" AND id IN ({_placeholders(list(worker_created))})"
        params.extend(worker_created)
    if q:
        match, needle = "{} LIKE ? ESCAPE '\\'", "%" + re.sub(r"([\\%_])", r"\\\1", q) + "%"
        if not q.isascii():  # LIKE folds ASCII case only; the Python call per row is slower, so only when needed
            conn.create_function("board_fold", 1, _fold, deterministic=True)
            match, needle = "instr(board_fold(CAST({} AS BLOB)), ?)", q.casefold()
        text = ("(id || ' ' || title || ' ' || COALESCE(body, '') || ' ' || COALESCE(result, '') || ' ' ||"
                " COALESCE(assignee, '') || ' ' || COALESCE(tenant, ''))")
        where += (f" AND ({match.format(text)}"
                  f" OR id IN (SELECT task_id FROM task_runs WHERE {match.format('summary')}))")
        params += [needle, needle]
    if not include_archived:
        where += " AND status != 'archived'"
    # One scan (a text search reads every body), and SQLite picks the cards: handing every done row to Python
    # costs more than the scan. The first row carries the done total.
    rows = conn.execute(
        f"WITH hit AS MATERIALIZED (SELECT id, status, {_COMPLETED_KEY} AS finished FROM tasks WHERE {where}) "
        "SELECT NULL AS id, COUNT(*) AS n FROM hit WHERE status = 'done' "
        "UNION ALL SELECT id, 0 FROM hit WHERE status != 'done' "
        "UNION ALL SELECT id, 0 FROM (SELECT id FROM hit WHERE status = 'done' "
        "ORDER BY finished DESC NULLS LAST, id DESC LIMIT ?)", [*params, done_limit]).fetchall()
    ids = [r["id"] for r in rows if r["id"] is not None]
    # Sort ids alone, then attach the full rows: sorting whole rows spills bodies to temp files.
    marks = _placeholders(ids)
    cards = {r["id"]: r for r in conn.execute(f"SELECT * FROM tasks WHERE id IN ({marks})", ids)}
    order = conn.execute(f"SELECT id FROM tasks WHERE id IN ({marks}) ORDER BY priority DESC, created_at ASC", ids)
    return [kanban_db.Task.from_row(cards[r["id"]]) for r in order.fetchall() if r["id"] in cards], sum(r["n"] for r in rows)


def _fold(raw: Optional[bytes]) -> Optional[str]:
    # Bytes, because SQLite fails the whole query on a cell that is not valid UTF-8.
    return None if raw is None else raw.decode("utf-8", "replace").casefold()


def _placeholders(ids: list) -> str:
    return ",".join(["?"] * len(ids))


def _compute_task_diagnostics(conn: sqlite3.Connection, task_ids: Optional[list[str]] = None) -> dict[str, list[dict]]:
    """``{task_id: [diagnostic_dict, ...]}`` (tasks with none omitted) via three aggregate
    queries (tasks, events, runs) — slurps the board; paginate if profiling shows a hotspot."""
    from hermes_cli.config import load_config

    if task_ids is not None and not task_ids:
        return {}
    diag_config = kd.config_from_runtime_config(load_config())
    if task_ids is not None:
        rows = conn.execute(f"SELECT * FROM tasks WHERE id IN ({_placeholders(task_ids)})", tuple(task_ids)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM tasks WHERE status != 'archived'").fetchall()
    if not rows:
        return {}
    row_ids = [r["id"] for r in rows]

    task_filter = f"task_id IN ({_placeholders(row_ids)})"

    def _rows_by_task(query: str) -> dict[str, list]:
        by_task: dict[str, list] = {tid: [] for tid in row_ids}
        for row in conn.execute(query, row_ids):
            by_task[row["task_id"]].append(row)
        return by_task

    # Liveness rules use tasks.last_heartbeat_at. The partial index (hence the redundant
    # ``!= 'heartbeat'``) skips the heartbeat log while preserving arrival order within each card's
    # history; ``+kind`` keeps SQLite off the kind index, which walks every card on the board.
    # Only a blocked card's comments matter, and only that they exist.
    kinds = ",".join(f"'{k}'" for k in kd.RULE_EVENT_KINDS if k != "commented")
    events_by_task = _rows_by_task(
        "SELECT id, task_id, run_id, kind, created_at, CASE WHEN kind != 'commented' THEN payload END AS payload "
        f"FROM task_events WHERE {task_filter} AND kind != 'heartbeat' AND (+kind IN ({kinds}) OR (+kind = 'commented' "
        "AND task_id IN (SELECT id FROM tasks WHERE status = 'blocked'))) ORDER BY task_id, id")
    runs_by_task = _rows_by_task(f"SELECT * FROM task_runs WHERE {task_filter} ORDER BY id")
    graph_by_task = kanban_db.task_graph_contexts(conn, row_ids)
    out: dict[str, list[dict]] = {}
    for r in rows:
        tid = r["id"]
        diags = kd.compute_task_diagnostics(
            r, events_by_task[tid], runs_by_task[tid], config=diag_config, graph=graph_by_task.get(tid))
        if diags:
            out[tid] = [d.to_dict() for d in diags]
    return out


def _warnings_summary_from_diagnostics(diagnostics: list[dict]) -> Optional[dict]:
    """Compact card badge summary ``{count, kinds, latest_at, highest_severity}``; None when empty."""
    if not diagnostics:
        return None
    kinds: dict[str, int] = {}
    count = latest = 0
    highest_idx, highest_sev = -1, None
    for d in diagnostics:
        n = d.get("count", 1)
        kinds[d["kind"]] = kinds.get(d["kind"], 0) + n
        count += n
        latest = max(latest, d.get("last_seen_at") or 0)
        sev = d.get("severity")
        if sev in kd.SEVERITY_ORDER and kd.SEVERITY_ORDER.index(sev) > highest_idx:
            highest_idx, highest_sev = kd.SEVERITY_ORDER.index(sev), sev
    return {"count": count, "kinds": kinds, "latest_at": latest, "highest_severity": highest_sev}
