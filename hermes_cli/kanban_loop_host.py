"""Which kanban workers run their agent loop on their pool host, behind a stub here (``hermes_cli.kanban_loop_stub``).

A card's own line decides first: ``loop: host`` or ``loop: studio`` at the start of a body line. Without one,
``kanban.worker_loop_default`` in the ROOT config.yaml decides, read at every decision: ``studio`` (the default, and what
any other value means) runs the loop on this host; ``host`` runs it on the card's pool host when that host was green in
the last saved output of hermes-home ``scripts/loop-host-readiness.py``::

    python3 scripts/loop-host-readiness.py > <kanban home>/state/loop-host-readiness.txt

No file, or a host it does not name as green, is a loop on this host. A row that has gone stale costs one uncounted
start: the host refuses a commit it does not have, and the card's next run is a loop on this host.

A host loop passes the agent start line (``studio_load``), which protects this host from full loops. With the switch on,
that exemption ends at ``kanban.worker_loop_max_stubs`` running stubs of the board: past it a start asks the line like
any other. The stub is still what starts, never a full loop in its place.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Optional

READINESS_FILE = "loop-host-readiness.txt"
BOOKED = "loop_host_booked"         # on the run, written right before its stub starts
MAX_STUBS_DEFAULT = 40
_LOOP_LINE = re.compile(r"^loop: (host|studio)[ \t]*$", re.MULTILINE)
_GREEN = re.compile(r"^Green in every column: (.*) \(\d+ of \d+\)$", re.MULTILINE)


def _default_is_host() -> bool:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    return _root_kanban_cfg().get("worker_loop_default") == "host"


def _max_stubs() -> int:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    value = _root_kanban_cfg().get("worker_loop_max_stubs")
    return value if type(value) is int and value >= 0 else MAX_STUBS_DEFAULT


def green_hosts() -> frozenset[str]:
    """Hosts green in every column of the saved readiness table; none when it is absent or unreadable."""
    from hermes_cli.kanban_db import kanban_home
    try:
        text = (kanban_home() / "state" / READINESS_FILE).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return frozenset()
    found = _GREEN.search(text)
    return frozenset(found[1].split(", ")) - {"none"} if found else frozenset()


def wanted(body: Optional[str], host: Any) -> bool:
    """Whether the card's line, or without one the switch, puts its loop on ``host``: the placed pool host, or the card's
    route (a string) while no host is chosen yet, which then stands for any green host."""
    from hermes_cli.kanban_worker_hosts import is_pool_host
    name = getattr(host, "name", host)
    if not is_pool_host(name) or host == "local":
        return False
    lines = _LOOP_LINE.findall(body or "")
    if lines:
        return "studio" not in lines
    if not _default_is_host():
        return False
    green = green_hosts()
    return bool(green) if isinstance(host, str) else name in green


def loops_on_host(conn: sqlite3.Connection, task_id: str, body: Optional[str], host: Any) -> bool:
    """Whether this card's agent loop runs on ``host`` (see :func:`wanted`). A card that stays here imports no loop
    code. A delegation unit is a runner of its own, never this loop."""
    if not wanted(body, host):
        return False
    from hermes_cli.kanban_delegations_board import conn_is_delegations
    from hermes_cli.kanban_loop_stub import opted_in
    return not conn_is_delegations(conn) and opted_in(conn, task_id)


def running_stubs(conn: sqlite3.Connection) -> int:
    """Runs of this board whose loop is on a pool host now. STARTED counts a stub from before BOOKED was written."""
    from hermes_cli.kanban_loop_stub import STARTED
    return conn.execute(
        "SELECT COUNT(DISTINCT t.id) FROM tasks t JOIN task_events e ON e.run_id = t.current_run_id "
        "WHERE t.status = 'running' AND e.task_id = t.id AND e.kind IN (?, ?)", (BOOKED, STARTED)).fetchone()[0]


def passes_start_line(conn: sqlite3.Connection, row: Any, host: Any) -> bool:
    """Whether this card's start skips the agent start line: a host loop, up to the stub cap once the switch is on."""
    return (wanted(row["body"], host) and (not _default_is_host() or running_stubs(conn) < _max_stubs())
            and loops_on_host(conn, row["id"], row["body"], host))


def book_stub(task: Any, board: Optional[str], host: Any) -> bool:
    """For the spawn: whether this claimed card starts as a stub. If so its run says so, for :func:`running_stubs`."""
    if not wanted(task.body, host):
        return False
    from hermes_cli import kanban_db as kb
    with kb.connect_closing(board=board) as conn:
        if not loops_on_host(conn, task.id, task.body, host):
            return False
        with kb.write_txn(conn):
            kb._append_event(conn, task.id, BOOKED, {"host": host.name}, run_id=task.current_run_id)
    return True
