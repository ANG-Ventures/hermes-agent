"""Which kanban workers run their agent loop on their pool host, behind a stub here (``hermes_cli.kanban_loop_stub``).

A card's own line decides first: ``loop: host`` or ``loop: studio`` at the start of a body line. Without one,
``kanban.worker_loop_default`` in the ROOT config.yaml decides, read at every decision: ``studio`` (the default, and what
any other value means) runs the loop on this host; ``host`` runs it on the card's pool host when that host is green in
the last output of hermes-home ``scripts/loop-host-readiness.py``. :func:`refresh_readiness` keeps that output in
``<kanban home>/state/loop-host-readiness.txt``. No file, or a host it does not name as green, is a loop on this host.

Whatever asked for it, a loop goes to a host only if it can log in to its provider there
(:func:`hermes_cli.kanban_loop_stub.login_url`): after the loop has said hello nothing brings the card back here.

A host loop passes the agent start line (``studio_load``), which protects this host from full loops. With the switch on,
that exemption ends at ``kanban.worker_loop_max_stubs`` running stubs of the board: past it a start asks the line like
any other. The stub is still what starts, never a full loop in its place.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

READINESS_FILE = "loop-host-readiness.txt"
READINESS_MAX_AGE = 600.0       # seconds before the saved table is asked for again
READINESS_RETRY = 60.0          # least time between two asks: a failed one, or a table that is no use yet
READINESS_TIMEOUT = 180.0       # one ask of every host; 11 s for 17 hosts on 2026-12-26
BOOKED = "loop_host_booked"         # on the run, written right before its stub starts
MAX_STUBS_DEFAULT = 40
_LOOP_LINE = re.compile(r"^loop: (host|studio)[ \t\r]*$", re.MULTILINE)
_GREEN = re.compile(r"^Green in every column: (.*) \(\d+ of \d+\)$", re.MULTILINE)
_GENERATION = re.compile(r"^Generation looked for: (\S+)$", re.MULTILINE)
_DOOR = re.compile(r"^Relay door asked: (\d+)\b", re.MULTILINE)
_asking = threading.Lock()
_asked_at = float("-inf")


def _default_is_host() -> bool:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    return _root_kanban_cfg().get("worker_loop_default") == "host"


def _max_stubs() -> int:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    value = _root_kanban_cfg().get("worker_loop_max_stubs")
    return value if type(value) is int and value >= 0 else MAX_STUBS_DEFAULT


def _readiness_path() -> Path:
    from hermes_cli.kanban_db import kanban_home
    return kanban_home() / "state" / READINESS_FILE


def _readiness() -> str:
    """The saved readiness table; empty when it is absent or unreadable."""
    try:
        return _readiness_path().read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""


def green_hosts() -> frozenset[str]:
    """Hosts green in every column of the saved readiness table."""
    found = _GREEN.search(_readiness())
    return frozenset(found[1].split(", ")) - {"none"} if found else frozenset()


def refresh_readiness() -> None:
    """With the switch on, ask for a new readiness table in the background when the saved one is old, is for another
    commit than this process runs, or names no green host. The old one stays in use until a whole new one is there."""
    global _asked_at
    if not _default_is_host():
        return
    from hermes_cli.kanban_db import kanban_home
    from hermes_cli.kanban_loop_stub import runtime_commit
    script, path, commit = kanban_home() / "scripts" / "loop-host-readiness.py", _readiness_path(), runtime_commit()
    if not commit or not script.is_file() or time.monotonic() - _asked_at < READINESS_RETRY:
        return
    generation, asked_for = f"gen-{commit[:12]}", _GENERATION.search(_readiness())
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        age = READINESS_MAX_AGE
    if age < READINESS_MAX_AGE and asked_for and asked_for[1] == generation and green_hosts():
        return
    if _asking.acquire(blocking=False):
        _asked_at = time.monotonic()
        threading.Thread(target=_ask_readiness, args=(script, path, generation), name="loop-host-readiness",
                         daemon=True).start()


def _ask_readiness(script: Path, path: Path, generation: str) -> None:
    from utils import atomic_write_text
    try:
        done = subprocess.run([sys.executable, str(script), "--generation", generation], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", timeout=READINESS_TIMEOUT,
                              check=True)
        if not _GREEN.search(done.stdout):
            raise ValueError("no table in its output")
        atomic_write_text(path, done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        logger.warning("loop host readiness not refreshed, the saved table stays in use: %s", exc)
    finally:
        _asking.release()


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


def _served_there(url: Optional[str]) -> bool:
    """Whether a pool host serves the provider at ``url``. A loopback one is a relay door each host runs itself, and
    the readiness table names the only door it asked for. With no table (an explicit line) nothing is known against it."""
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
    return not conn_is_delegations(conn) and opted_in(conn, task, host) and _served_there(login_url(task))


def passes_start_line(conn: sqlite3.Connection, row: Any, host: Any, assignee: Optional[str], fallback: Any = None, *,
                      lane_of: Callable[[Optional[str]], Any], now: int) -> bool:
    """Whether this card's start skips the agent start line: a host loop, up to the stub cap once the switch is on. It
    is judged as it will spawn: for ``assignee``, on its lane's route or the tick's ``fallback`` from a capped pool."""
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
    if fallback is not None:
        task.model_override, task.provider_override = fallback[0]
    return loops_on_host(conn, task, host)
