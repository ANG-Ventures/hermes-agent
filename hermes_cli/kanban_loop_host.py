"""Which kanban workers run their agent loop on their pool host, behind a stub here (``hermes_cli.kanban_loop_stub``).

A card's own line decides first: ``loop: host`` or ``loop: studio`` at the start of a body line. Without one,
``kanban.worker_loop_default`` in the ROOT config.yaml decides, read at every decision: ``studio`` (the default, and what
any other value means) runs the loop on this host; ``host`` runs it on the card's pool host when that host was green in
the last saved output of hermes-home ``scripts/loop-host-readiness.py``::

    python3 scripts/loop-host-readiness.py > <kanban home>/state/loop-host-readiness.txt

The table counts only for the commit it was read for, its ``Dispatcher commit`` line: a runtime deploy moves this
host's tree up to half an hour before the pool hosts have that generation (t_16247594), so until a table for the new
commit is saved every loop runs here. No file, or a host it does not name as green, is a loop on this host too, and
``loop: host`` still needs a host that holds the generation. A host that refuses the start all the same costs one
uncounted run: the card is ready again at once, and its next run is a loop on this host.

Whatever asked for it, a loop goes to a host only if it can log in to its provider there
(:func:`hermes_cli.kanban_loop_stub.login_url`): after the loop has said hello nothing brings the card back here.

A host loop passes the agent start line (``studio_load``), which protects this host from full loops. With the switch on,
that exemption ends at ``kanban.worker_loop_max_stubs`` running stubs of the board: past it a start asks the line like
any other. The stub is still what starts, never a full loop in its place.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

READINESS_FILE = "loop-host-readiness.txt"
BOOKED = "loop_host_booked"         # on the run, written right before its stub starts
MAX_STUBS_DEFAULT = 40
_LOOP_LINE = re.compile(r"^loop: (host|studio)[ \t\r]*$", re.MULTILINE)
_GREEN = re.compile(r"^Green in every column: (.*) \(\d+ of \d+\)$", re.MULTILINE)
_HOLDS = re.compile(r"^\| ([^ |]+) \| ok\b", re.MULTILINE)      # the first column is the generation
_COMMIT = re.compile(r"^Dispatcher commit: ([0-9a-f]{40})$", re.MULTILINE)
_DOOR = re.compile(r"^Relay door asked: (\d+)\b", re.MULTILINE)


def _default_is_host() -> bool:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    return _root_kanban_cfg().get("worker_loop_default") == "host"


def _max_stubs() -> int:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    value = _root_kanban_cfg().get("worker_loop_max_stubs")
    return value if type(value) is int and value >= 0 else MAX_STUBS_DEFAULT


def _readiness() -> str:
    """The saved readiness table; empty when it is absent, unreadable or about another commit than a stub would run."""
    from hermes_cli.kanban_db import kanban_home
    from hermes_cli.kanban_loop_stub import runtime_commit
    try:
        text = (kanban_home() / "state" / READINESS_FILE).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""
    read_for = _COMMIT.search(text)
    return text if read_for and read_for[1] == runtime_commit() else ""


def green_hosts() -> frozenset[str]:
    """Hosts green in every column of the saved readiness table."""
    found = _GREEN.search(_readiness())
    return frozenset(found[1].split(", ")) - {"none"} if found else frozenset()


def wanted(body: Optional[str], host: Any) -> bool:
    """Whether the card's line, or without one the switch, puts its loop on ``host``: the placed pool host, or the card's
    route (a string) while no host is chosen yet, which then stands for any green host."""
    from hermes_cli.kanban_worker_hosts import is_pool_host
    name = getattr(host, "name", host)
    if not is_pool_host(name) or host == "local":
        return False
    lines = _LOOP_LINE.findall(body or "")
    if "studio" in lines or not (lines or _default_is_host()):
        return False
    fit = frozenset(_HOLDS.findall(_readiness())) if lines else green_hosts()
    return bool(fit) if isinstance(host, str) else name in fit


def _served_there(url: Optional[str]) -> bool:
    """Whether a pool host serves the provider at ``url``. A loopback one is a relay door each host runs itself, and
    the readiness table names the only door it asked for."""
    if not url:
        return False
    parts, door = urlsplit(url), _DOOR.search(_readiness())
    return parts.hostname not in ("127.0.0.1", "localhost", "::1") or door is None or parts.port == int(door[1])


def loops_on_host(conn: sqlite3.Connection, task: Any, host: Any) -> bool:
    """Whether ``task``, on the route it carries, runs its agent loop on ``host`` (see :func:`wanted`). A card that stays
    here imports no loop code. A delegation unit is a runner of its own, never this loop."""
    if not wanted(task.body, host):
        return False
    from hermes_cli.kanban_delegations_board import conn_is_delegations
    from hermes_cli.kanban_loop_stub import login_url, opted_in
    return not conn_is_delegations(conn) and opted_in(conn, task) and _served_there(login_url(task))


def passes_start_line(conn: sqlite3.Connection, row: Any, host: Any, assignee: Optional[str], fallback: Any = None, *,
                      ask: Optional[Callable[[str, str], tuple[bool, Any]]] = None,
                      lane_of: Callable[[Optional[str]], Any], now: int) -> bool:
    """Whether this card's start skips the agent start line: a host loop, up to the stub cap once the switch is on. It
    is judged as it will spawn: for ``assignee``, on its lane's route or the tick's ``fallback`` from a capped pool.
    Before the tick has looked for one, ``ask`` does (``(deferred, fallback)``; it probes, so only for a card that gets
    this far). A deferred card is judged on its own route: its turn says why it waits."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import running_host_loops
    if not assignee or not wanted(row["body"], host):
        return False
    if _default_is_host() and running_host_loops(conn) >= _max_stubs():
        return False
    task = kb.get_task(conn, row["id"])
    if task is None:
        return False
    task.assignee = assignee
    kb.apply_lane_model_override(task, lane_of(assignee), now=now)
    if ask is not None:
        fallback = ask(row["id"], assignee)[1]
    if fallback is not None:
        task.model_override, task.provider_override = fallback[0]
    return loops_on_host(conn, task, host)


def requeue_refused(conn: sqlite3.Connection) -> None:
    """Make every card ready again whose stub ended because the host refused the loop. No agent ran and the next run is a
    loop on this host, so nothing is waited for: no failure, no cooldown. Runs before the crash sweep, which would book
    the stub's exit code as ``infra_unavailable``."""
    from hermes_cli import kanban_db as kb
    for row in conn.execute(
            "SELECT t.id, t.worker_pid, t.claim_lock, t.current_run_id, e.payload FROM tasks t JOIN task_events e "
            "ON e.run_id = t.current_run_id AND e.task_id = t.id AND e.kind = 'loop_host_refused' "
            "WHERE t.status = 'running' AND t.worker_pid IS NOT NULL").fetchall():
        if not str(row["claim_lock"]).startswith(kb._host_prefix()) or kb._recorded_worker_alive(
                conn, row["id"], row["worker_pid"], row["current_run_id"]):
            continue
        said = kb._json_dict(row["payload"])
        with kb.write_txn(conn):
            retry_status = kb._retry_status_for_run(conn, row["id"])
            if conn.execute(
                    "UPDATE tasks SET status = ?, claim_lock = NULL, claim_expires = NULL, worker_pid = NULL, "
                    "worker_started_at = NULL WHERE id = ? AND status = 'running' AND current_run_id = ? AND worker_pid = ?",
                    (retry_status, row["id"], row["current_run_id"], row["worker_pid"])).rowcount:
                kb._record_reclaim(
                    conn, row["id"], {}, error=f"{said.get('host')} refused the worker loop (rc {said.get('rc')}); the next "
                    "run is a loop on this host. No failure counted.",
                    payload={"reason": "loop_host_refused", "host": said.get("host"), "retry_status": retry_status})
