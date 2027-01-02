"""Task graph initialization and atomic decomposition persistence."""
from __future__ import annotations
from contextlib import closing
from pathlib import Path
import sqlite3
import time
from typing import Any, Optional
from hermes_cli import kanban_db as _kb
from hermes_cli.kanban_board_ref import BoardRef
from hermes_cli.kanban_event_status import STATUS_CHANGING_KINDS
from hermes_cli.kanban_loop_host import BOOKED, STOP_WAIT, question_block, stop_wait


def inherit_creator_origin(
    conn: sqlite3.Connection, task_id: str, creator_task_id: Optional[str], *,
    created_at: int,
) -> None:
    """Copy durable origin inside creation's transaction, never adding dependencies."""
    if not creator_task_id:
        return
    from hermes_cli.kanban_db import _inherit_notify_subs

    conn.execute(
        "UPDATE tasks SET session_id = COALESCE(session_id, "
        "(SELECT session_id FROM tasks WHERE id = ?)) WHERE id = ?",
        (creator_task_id, task_id),
    )
    _inherit_notify_subs(conn, task_id, (creator_task_id,), created_at=created_at)


def initial_task_state(
    conn: sqlite3.Connection, parents: tuple[str, ...], initial_status: str,
    triage: bool, tenant: Optional[str],
) -> tuple[str, Optional[str]]:
    """Resolve state and tenant under the creator's write transaction.

    Parent order breaks ties in this soft namespace; explicit tenant wins.
    Validate parents even for parked tasks so links never dangle.
    """
    rows = {}
    if parents:
        rows = {row["id"]: row for row in conn.execute(
            "SELECT id, status, tenant FROM tasks WHERE id IN "
            "(" + ",".join("?" * len(parents)) + ")", parents,
        )}
        missing = [pid for pid in parents if pid not in rows]
        if missing:
            raise ValueError(f"unknown parent task(s): {', '.join(missing)}")
        if tenant is None:
            tenant = next((rows[pid]["tenant"] for pid in parents if rows[pid]["tenant"]), None)
    if initial_status == "blocked":
        return "blocked", tenant
    if triage:
        return "triage", tenant
    if any(row["status"] != "done" for row in rows.values()):
        return "todo", tenant
    return "ready", tenant


def _validate_children_graph(children: list) -> None:
    """DB-free shape check + Kahn's cycle check on the sibling graph (a cycle
    would deadlock every involved child in ``todo`` forever)."""
    for idx, child in enumerate(children):
        if not isinstance(child, dict):
            raise ValueError(f"child[{idx}] is not a dict")
        title = child.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ValueError(f"child[{idx}].title is required")
        parents_idx = child.get("parents") or []
        if not isinstance(parents_idx, list):
            raise ValueError(f"child[{idx}].parents must be a list")
        for p in parents_idx:
            if not isinstance(p, int) or p < 0 or p >= len(children):
                raise ValueError(f"child[{idx}].parents[{p}] is not a valid index into children")
            if p == idx:
                raise ValueError(f"child[{idx}] cannot list itself as a parent")

    in_deg = [0] * len(children)
    adj: list[list[int]] = [[] for _ in children]
    for i, c in enumerate(children):
        for p in (c.get("parents") or []):
            adj[p].append(i)
            in_deg[i] += 1
    queue = [i for i in range(len(children)) if in_deg[i] == 0]
    seen = 0
    while queue:
        seen += 1
        for nb in adj[queue.pop()]:
            in_deg[nb] -= 1
            if in_deg[nb] == 0:
                queue.append(nb)
    if seen != len(children):
        raise ValueError("cyclic dependency detected in decomposed children list")


@_kb._home_session_guarded("decompose")
def decompose_triage_task(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    root_assignee: Optional[str],
    children: list[dict],
    author: Optional[str] = None,
    auto_promote: bool = True,
    board: Optional[str] = None,
) -> Optional[list[str]]:
    """Fan a triage task out into children and move the root to ``todo``; the root
    waits on every child and wakes (``ready``) when all are done.

    ``children``: dicts of ``title`` (required), ``body``, ``assignee``,
    ``parents`` (indices into this list), optional workspace overrides.
    Returns child ids in input order, or None when the root is missing / not
    in triage, or has already decomposed. Atomic: malformed entries abort fan-out.
    A child that pins the Studio raises ``StudioPinRefused``; the caller then parks the
    root (:func:`block_refused_root`).
    """
    from hermes_cli.kanban_db import (
        _canonical_assignee, _link, _append_event, _insert_comment,
        write_txn, recompute_ready,
    )

    if not children:
        return None
    if root_assignee is not None:
        root_assignee = _canonical_assignee(root_assignee)
    _validate_children_graph(children)
    from hermes_cli.kanban_ruling_citation import validate_fields
    from hermes_cli.kanban_studio_browser_pin import check_child, worker_or_kept
    for child in children:
        validate_fields(conn, [("title", child["title"]), ("body", child.get("body"))])
        check_child(conn, task_id, child)

    # ONE txn so the fan-out is atomic; helpers that open their own write_txn
    # (create_task, link_tasks, add_comment) must not be called in here.
    now = int(time.time())
    from hermes_cli import kanban_boomerang_default as _kbd
    from hermes_cli import kanban_records_schema as _krs
    from hermes_cli.kanban_db_connect import write_card_boomerang_wake

    policy_boomerang = _kbd.policy_default()
    with write_txn(conn):
        root_row = conn.execute(
            "SELECT id, status, tenant, workspace_kind, workspace_path, "
            "session_id, body, boomerang_wake FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if root_row is None or root_row["status"] != "triage":
            return None
        # Dependency links alone do not imply lineage. The completion event is
        # committed with the graph, and survives re-triage or unlinking.
        if conn.execute(
            "SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'decomposed' LIMIT 1",
            (task_id,),
        ).fetchone():
            return None
        tenant = root_row["tenant"]
        root_home = (root_row["session_id"] or "").strip() or None
        root_origin = _kb._origin_line(root_row["body"])
        # Children carry the root's boomerang choice (an opt-out included); a root
        # that predates the creation default gets the policy default.
        if root_row["boomerang_wake"] is None:
            child_boomerang, boomerang_source = policy_boomerang, _kbd.SOURCE_DEFAULT
        else:
            child_boomerang, boomerang_source = bool(root_row["boomerang_wake"]), _kbd.SOURCE_INHERITED
        # Children inherit the root's workspace by default so a fan-out
        # of a code-gen task lands in the parent's project dir/worktree
        # rather than throwaway scratch tmp dirs. A child dict can still
        # override with its own 'workspace_kind' / 'workspace_path'.
        root_ws_kind = root_row["workspace_kind"] or "scratch"
        root_ws_path = root_row["workspace_path"]
        # When the root task was created with the default scratch workspace
        # (no explicit path), fall back to the board's default_workdir so
        # children land in the project directory rather than a throwaway
        # kanban scratch dir. The root itself is also upgraded so its
        # orchestration run shares the same directory.
        _board_ws_upgraded = False
        if root_ws_kind == "scratch" and not root_ws_path:
            # Resolve the board ONCE and thread it explicitly, matching
            # every other board-aware function here. Falling back to the
            # ambient get_current_board() only when no board was passed
            # would let an outer scope point the lookup at a
            # different board than the caller's connection is scoped to,
            # silently upgrading children into an unrelated project dir.
            _resolved_board = board if board is not None else _kb.get_current_board()
            _board_meta = _kb.read_board_metadata(_resolved_board)
            _board_default = _board_meta.get("default_workdir")
            if _board_default:
                root_ws_kind = "dir"
                root_ws_path = str(_board_default)
                _board_ws_upgraded = True

        # Create children. Status is 'todo' regardless of parents — we
        # link them under the root AFTER creation so the dispatcher
        # sees a coherent state, and recompute_ready() at the end
        # promotes parent-free children to 'ready'.
        child_ids: list[str] = []
        for idx, child in enumerate(children):
            new_id = _kb._new_task_id()
            title = child["title"].strip()
            body = child.get("body")
            assignee = _canonical_assignee(child.get("assignee"))
            # Per-child override wins; otherwise inherit the root's
            # workspace. A child that sets workspace_kind without a path
            # falls back to the root path only when kinds match (so a
            # child can't accidentally point a 'dir' at the root's
            # worktree path or vice versa).
            child_ws_kind = child.get("workspace_kind") or root_ws_kind
            if child.get("workspace_path"):
                child_ws_path = child.get("workspace_path")
            elif child_ws_kind == "worktree":
                # Never share one worktree checkout between siblings: the
                # root's literal path would put every child in the same
                # directory on the first-dispatched sibling's branch, with
                # no lock — siblings can be promoted and dispatched
                # concurrently. Leave the path unset so dispatch
                # materializes a fresh <repo>/.worktrees/<child-id> per
                # child from the board anchor.
                child_ws_path = None
            elif child_ws_kind == root_ws_kind:
                child_ws_path = root_ws_path
            else:
                child_ws_path = None
            # Decomposed children belong to the root's HOME session, and
            # carry its origin line, exactly like any other parented card.
            child_body = body if isinstance(body, str) else None
            if root_origin and not _kb._origin_line(child_body):
                child_body = (
                    f"{root_origin}\n\n{child_body}"
                    if (child_body or "").strip() else root_origin
                )
            # The one task INSERT, with the stored-body check (t_41763e36).
            _kb._insert_task_row(conn, {
                'id': new_id, 'title': title, 'body': child_body, 'assignee': assignee,
                'status': 'todo', 'workspace_kind': child_ws_kind,
                'workspace_path': child_ws_path, 'tenant': tenant, 'created_at': now,
                'created_by': (author or "decomposer"), 'session_id': root_home,
                **_kb._kbn.inherited_home(conn, task_id),
                'boomerang_wake': 1 if child_boomerang else 0,
            })
            write_card_boomerang_wake(conn, new_id, 1 if child_boomerang else 0)
            _krs.inherit_card_origin(conn, task_id, new_id)
            _append_event(
                conn, new_id, "created",
                {"by": author or "decomposer", "from_decompose_of": task_id,
                 "boomerang_wake": child_boomerang, "boomerang_wake_source": boomerang_source},
            )
            _kb._inherit_notify_subs(conn, new_id, (task_id,), created_at=now)
            child_ids.append(new_id)

        # Link children to their sibling parents (within the decomposed graph).
        for idx, child in enumerate(children):
            for p_idx in child.get("parents") or []:
                parent_id, child_id = child_ids[p_idx], child_ids[idx]
                _link(conn, parent_id, child_id)
                _append_event(conn, child_id, "linked", {"parent": parent_id, "child": child_id})
        # Root waits for the whole graph: link it under EVERY child (simpler
        # than computing leaves; cycle-free since the root is only ever a child).
        for cid in child_ids:
            conn.execute(
                "INSERT OR IGNORE INTO task_links (parent_id, child_id) "
                "VALUES (?, ?)",
                (cid, task_id),
            )

        # Flip the root: triage -> todo, set assignee to the orchestrator.
        # Also persist the resolved board workspace so the orchestration
        # run lands in the project directory (not a kanban scratch dir).
        root_assignee, kept = worker_or_kept(conn, task_id, root_assignee)
        sets = ["status = 'todo'"]
        params: list[Any] = []
        if root_assignee is not None:
            sets.append("assignee = ?")
            params.append(root_assignee)
        if _board_ws_upgraded:
            sets.append("workspace_kind = ?")
            sets.append("workspace_path = ?")
            params.append(root_ws_kind)
            params.append(root_ws_path)
        params.append(task_id)
        conn.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id = ?", tuple(params))
        if author and author.strip():
            _insert_comment(
                conn, task_id, author.strip(),
                "Decomposed into " + ", ".join(child_ids)
                + ". Root will wake when all children complete." + kept,
                now,
            )
        _append_event(
            conn, task_id, "decomposed", {"child_ids": child_ids, "root_assignee": root_assignee},
        )
    # Outside the txn (own IMMEDIATE txn). ``auto_promote=False`` leaves the
    # children in ``todo`` for manual-review-first workflows.
    if auto_promote:
        recompute_ready(conn)
    return child_ids


@_kb._home_session_guarded("decompose")
def block_refused_root(conn: sqlite3.Connection, task_id: str, why: str, author: str) -> bool:
    """Block a triage root whose decomposition was refused, with the reason in a comment and in the block.
    Left in triage, auto-decompose asks the model for the same graph on every tick (t_ccac4ce6)."""
    reason = (f"Not decomposed: {why} Edit this card and move it back to Triage to decompose it again, "
              "or unblock it to run it as one card.")
    with _kb.write_txn(conn):
        if conn.execute(
            "UPDATE tasks SET status = 'blocked', block_kind = 'needs_input', block_recurrences = 1 "
            "WHERE id = ? AND status = 'triage'", (task_id,),
        ).rowcount != 1:
            return False
        _kb._insert_comment(conn, task_id, author, reason, int(time.time()))
        _kb._append_event(conn, task_id, "blocked", {
            "reason": reason, "kind": "needs_input", "recurrences": 1, "source_status": "ready"})
        task = _kb.get_task(conn, task_id)
    _kb._fire_task_hook("kanban_task_blocked", task, task_id, None, reason=reason)
    return True


#: ``scheduled`` is parked until later and ``triage`` is not agreed work: neither needs its assignee now. A
#: ``needs_input`` card that blocked repeatedly also lands in ``triage``; that one still does (``lane_cards``).
_LANE_STATUSES = ("todo", "ready", "running", "review", "blocked")


def lane_cards(board: str | BoardRef, assignee: str) -> list[dict[str, Any]]:
    """``assignee``'s open cards on ``board`` that wait on no other card, each with ``waiting``: the titles of
    the open cards it holds back. Read-only."""
    from hermes_cli.kanban_db_connect import connect_closing

    marks = ",".join("?" * len(_LANE_STATUSES))
    with connect_closing(board=board, readonly=True) as conn:
        cards = conn.execute(
            "SELECT id, title, body, session_id, created_at FROM tasks WHERE assignee = ? "
            f"AND (status IN ({marks}) OR (status = 'triage' AND block_kind = 'needs_input'))",
            (assignee, *_LANE_STATUSES)).fetchall()
        return [{**dict(card), "waiting": [row["title"] for row in conn.execute(
            "SELECT c.title FROM task_links l JOIN tasks c ON c.id = l.child_id WHERE l.parent_id = ? "
            f"AND l.kind IN (?, ?){_kb.unreleased_sql(conn)} AND c.status NOT IN ('done', 'archived') ORDER BY c.created_at",
            (card["id"], *_kb.GATING_LINK_KINDS))]}
            for card in cards if _kb._parents_satisfied(conn, card["id"])]


def events_of_kind(conn: sqlite3.Connection, task_id: str, kind: str, since: int = 0) -> "list[_kb.Event]":
    """The card's events of one ``kind`` from ``since`` on, oldest first. A tick may ask it per card under the dispatch
    lock: it reads the ``(kind, created_at)`` index, so give ``since`` for a kind every run writes."""
    return [_kb.Event.from_row(r) for r in conn.execute(
        "SELECT * FROM task_events WHERE task_id = ? AND kind = ? AND created_at >= ? ORDER BY id",
        (task_id, kind, since))]


def unsettled_run_events(conn: sqlite3.Connection, kind: str, settled_by: str, since: float) -> "list[_kb.Event]":
    """This board's events of one ``kind`` after ``since``, oldest first, whose run has no ``settled_by`` event."""
    return [_kb.Event.from_row(r) for r in conn.execute(
        "SELECT * FROM task_events e WHERE e.kind = ? AND e.created_at > ? AND NOT EXISTS "
        "(SELECT 1 FROM task_events s WHERE s.run_id = e.run_id AND s.kind = ?) ORDER BY e.id",
        (kind, since, settled_by))]


def running_rerouted(conn: sqlite3.Connection, reason: str) -> int:
    """Runs of this board now that the dispatcher started on another route for ``reason``. Its event is written with the
    claim, so a start still on its way counts."""
    return conn.execute(
        "SELECT COUNT(DISTINCT t.id) FROM tasks t JOIN task_events e ON e.run_id = t.current_run_id WHERE t.status = "
        "'running' AND e.task_id = t.id AND e.kind = 'dispatch_provider_fallback' "
        "AND json_extract(e.payload, '$.reason') = ?", (reason,)).fetchone()[0]


def running_host_loops(conn: sqlite3.Connection) -> int:
    """Runs of this board whose loop is on a pool host now. ``loop_host_started`` counts a stub from before BOOKED."""
    return conn.execute(
        "SELECT COUNT(DISTINCT t.id) FROM tasks t JOIN task_events e ON e.run_id = t.current_run_id WHERE t.status = "
        "'running' AND e.task_id = t.id AND e.kind IN (?, 'loop_host_started')", (BOOKED,)).fetchone()[0]


def run_events(conn: sqlite3.Connection, run_id: int, kind: str) -> "list[_kb.Event]":
    """One run's events of one ``kind``, oldest first (``idx_events_run``: the card's other runs are not read)."""
    return [_kb.Event.from_row(r) for r in conn.execute(
        "SELECT * FROM task_events WHERE run_id = ? AND kind = ? ORDER BY id", (run_id, kind))]


def run_has_event(conn: sqlite3.Connection, run_id: int, kind: str) -> bool:
    return conn.execute("SELECT 1 FROM task_events WHERE run_id = ? AND kind = ?", (run_id, kind)).fetchone() is not None


def block_that_says(conn: sqlite3.Connection, task_id: str, begins: str) -> "tuple[Optional[int], Optional[_kb.Event]]":
    """Id of the card's newest ``blocked`` event whose reason begins so, and the first event after it that changed the
    card's status: what ended THAT block. Either is None when there is none."""
    block = next((e.id for e in reversed(events_of_kind(conn, task_id, "blocked"))
                  if str((e.payload or {}).get("reason")).startswith(begins)), None)
    if block is None:
        return None, None
    kinds = STATUS_CHANGING_KINDS - {"assigned"}        # an assignee can change under a block that stands
    after = conn.execute(f"SELECT * FROM task_events WHERE task_id = ? AND id > ? AND kind IN ({','.join('?' * len(kinds))}) "
                         "ORDER BY id LIMIT 1", (task_id, block, *kinds)).fetchone()
    return block, after and _kb.Event.from_row(after)


def question_to_answer(conn: sqlite3.Connection, task_id: str, run_id: int, read: Optional[int]) -> int:
    """Block event that ``unblock --start-beside run_id`` answers: the newest question about that run. ``read``: the one
    the caller had read, if he says so; a ``ValueError`` when the card asked again after it."""
    asked = question_block(conn, task_id, run_id)
    if read not in (None, asked):
        raise ValueError(f"cannot unblock {task_id}: this answers block event {read}, but the newest question about run "
                         f"{run_id} is block event {asked or '(none)'}; nothing was changed")
    return asked


def add_run_event(board: str, task_id: str, run_id: int, kind: str, **payload: Any) -> None:
    """Write one event on a run of the board whose file is ``board``, in a transaction of its own."""
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(Path(board)) as conn, _kb.write_txn(conn):
        _kb._append_event(conn, task_id, kind, payload, run_id=run_id)


def board_run_event(board: str, run_id: int, kind: str) -> dict:
    """:func:`newest_run_event` of the board whose file is ``board``."""
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(Path(board), readonly=True) as conn:
        return newest_run_event(conn, run_id, kind)


def newest_run_event(conn: sqlite3.Connection, run_id: int, kind: str) -> dict:
    """Payload of the run's newest event of ``kind``; empty when it has none."""
    row = conn.execute("SELECT payload FROM task_events WHERE run_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                       (run_id, kind)).fetchone()
    return _kb._json_dict(row[0]) if row is not None else {}


def fences_let_go(task_id: str, sent: str, ended: str) -> list[str]:
    """Fences of the card's runs that the operator let its next one start beside, with no proof that they are dead
    (``kanban_loop_host._ask_operator``). Their host still cannot prove it: untold, it refuses the start he allowed."""
    from hermes_cli.kanban_db_connect import connect_closing

    with connect_closing(readonly=True) as conn:
        return [newest_run_event(conn, word.run_id, sent)["fence"] for word in events_of_kind(conn, task_id, ended)
                if word.run_id is not None and (word.payload or {}).get("how") == "operator"]


# CROSS JOIN: the runs first, then each one's events by their index. Left to choose, the planner starts from the
# events of one kind, which is every host start of the board for each card that is asked.
_OPEN_HOST_RUNS = (
    "SELECT r.id, r.task_id, r.worker_pid, r.worker_started_at, r.claim_lock, s.payload FROM task_runs r "
    "CROSS JOIN task_events s ON s.run_id = r.id AND s.kind = ? WHERE r.ended_at IS NOT NULL "
    "AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.run_id = r.id AND e.kind = ?) AND ")


def open_host_runs(conn: sqlite3.Connection, sent: str, ended: str, *, card: Optional[str] = None,
                   since: int = 0) -> list:
    """Ended runs with a ``sent`` event (their start went to a pool host) and no ``ended`` one (nothing says they are
    dead there), each with the ``sent`` payload, oldest first. Of ``card``: every run of it. Not its last one only: a
    run row added since (the operator's block or schedule, a review claim) went to no host and would hide the one
    that may still live there. Else of the board, from run id ``since`` on."""
    if card is not None:
        return conn.execute(_OPEN_HOST_RUNS + "r.task_id = ? ORDER BY r.id", (sent, ended, card)).fetchall()
    return conn.execute(_OPEN_HOST_RUNS + "r.id >= ? ORDER BY r.id", (sent, ended, since)).fetchall()


def host_runs_settled_below(conn: sqlite3.Connection, sent: str, ended: str, since: int, now: int) -> int:
    """The run id below which :func:`open_host_runs` has nothing and never will again, given that this held for
    ``since``: the first run from there on that is open now or can still become so (it runs, or ended within the
    hour before ``now``: a stub writes ``sent`` while its run runs, or seconds after a reclaim ended it). One past
    the board's last run when there is none."""
    return conn.execute(
        "SELECT COALESCE((SELECT r.id FROM task_runs r WHERE r.id >= ? AND (r.ended_at IS NULL OR r.ended_at > ? OR ("
        "EXISTS (SELECT 1 FROM task_events s WHERE s.run_id = r.id AND s.kind = ?) AND NOT EXISTS "
        "(SELECT 1 FROM task_events e WHERE e.run_id = r.id AND e.kind = ?))) ORDER BY r.id LIMIT 1), "
        "(SELECT COALESCE(MAX(id), 0) + 1 FROM task_runs))", (since, now - 3600, sent, ended)).fetchone()[0]


class HostRunLives(RuntimeError):
    """A claim by hand was refused: a run of the card is not proven dead on its pool host."""
    code = STOP_WAIT


def claim_by_hand(conn: sqlite3.Connection, task_id: str, **kw: Any) -> Optional[Any]:
    """``claim_task`` for ``hermes kanban claim``, behind the wait every start by the dispatcher is behind
    (``kanban_loop_host.stop_wait``): never beside a run of the card that may still live on a pool host."""
    detail: dict = {}
    if stop_wait(conn, task_id, int(time.time()), detail):
        raise HostRunLives(f"cannot claim {task_id}: {STOP_WAIT}, {detail.get('hold')}")
    return _kb.claim_task(conn, task_id, **kw)


def scheduled_wakes(board_db: Path, task_ids: list[str], now: float) -> list[int]:
    """The wake times still ahead of those of ``task_ids`` that are scheduled on the board at ``board_db``."""
    with closing(_kb.connect_readonly(board_db)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT next_eligible_at FROM tasks WHERE status='scheduled' AND next_eligible_at>? "
            f"AND id IN ({','.join('?' * len(task_ids))})", (int(now), *task_ids))]
