"""Which kanban workers run their agent loop on their pool host, behind a stub here (``hermes_cli.kanban_loop_stub``).

A card's own line decides first: ``loop: host`` or ``loop: studio`` at the start of a body line. Without one,
``kanban.worker_loop_default`` in the ROOT config.yaml decides, read at every decision: ``studio`` (the default, and what
any other value means) runs the loop on this host; ``host`` runs it on the card's pool host when that host was green in
the last saved output of hermes-home ``scripts/loop-host-readiness.py``::

    python3 scripts/loop-host-readiness.py > <kanban home>/state/loop-host-readiness.txt

A runtime deploy moves this host's tree up to half an hour before the pool hosts have that generation (t_16247594), so
a host counts with either of the last two commits deployed here, and its loop runs the newest of them it has
(:func:`commit_on`, t_17bbd9ce): until a table for the new commit is saved, the one for the commit before it counts as it
stands; after that its ``Green one deploy behind`` line names the hosts still on the older one. A table for any other
commit, no file, or a host it does not name as green, is a loop on this host, and
``loop: host`` still needs a host that holds the generation. A host that refuses the start all the same costs one
uncounted run: the card is ready again at once, and for this commit it goes to another such host. When every one of them
has refused it, or none has taken it ``kanban.loop_host_fallback_minutes`` after a refusal (:func:`overdue`), the card is
a loop on this host, and its run says why (:data:`FALLBACK`). Every other run whose loop stays here although it was asked
to run on a pool host says why too (:data:`STAYED`): ``json_extract(payload, '$.reason')`` of those events is the count.

Whatever asked for it, a loop goes to a host only if it can log in to its provider there
(:func:`hermes_cli.kanban_loop_stub.login_url`): after the loop has said hello nothing brings the card back here. A
provider behind a loopback relay door is there only on the hosts the table says that door answers on: every green host
for the door in ``Relay door asked``, the named ones for a door with an ``Also answers`` line (t_82e60f3c). The file
``state/loop-host-doors.off`` turns those lines off. A card whose provider no pool host serves hears it when it is made
and in its wake (:func:`no_door`).

A host loop passes the agent start line (``studio_load``), which protects this host from full loops. With the switch on,
no count ends that exemption (owner order 2026-12-27, t_e25aa78b): the pool host's own free CPU and RAM decide there. What
a host loop costs here is its stub, so the exemption ends when this host's free memory has no room for one more
(:func:`_stub_fits`), and a start then asks the line like any other. The stub is still what starts, never a full loop in
its place. The file ``state/worker-loop-resources.off`` brings back the old count, :data:`OLD_MAX_STUBS` of the board. An
operator's ``kanban admit`` asks neither, and while the line holds it starts host loops only (:func:`held_reason`,
t_80e24f69). The line
holds only a start whose loop would run on this host: while it holds, the tick asks the allocator for a host loop on the
hosts that run it and on no other (:func:`candidate_hosts`), and with none open the card waits :data:`NO_LOOP_HOST`.

A loop outlives its stub's connection, so a stub that dies without the host's proof that its run is dead leaves a run
behind. The card's next run starts (:func:`stop_wait`) only when the host has PROVEN that run dead, every process of it
gone, which :func:`settle_stops` asks of it every tick; or when the host cannot be reached and :data:`UNREACHED_SECONDS`
have passed on this host's monotonic clock since the stub was first seen dead: the loop ends itself after 15 minutes on
its own. No shorter wait opens it, and no wall clock is compared on either side.

A native lane with ``foreign_lane.pool_host: true`` (cc-worker, t_2bdd2c0b) has no agent loop here either: its lane
runs on whatever pool host its card is placed on, from that host's skills mirror. So it is a host loop on every pool
host, whatever the card's line, the switch and the readiness table say, and counts as one stub.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import json
import re
import sqlite3
import subprocess
import time
from typing import Any, Callable, Optional, TypeVar, cast
from urllib.parse import urlsplit

from hermes_cli.kanban_dispatch_defaults import ADMIT_ANY

READINESS_FILE = "loop-host-readiness.txt"
DOORS_OFF_FILE = "loop-host-doors.off"  # in the same state dir: the "Also answers" lines count for nothing
ADMIT_FULL_LOOP = "admit_full_loop"  # placement_waits prefix: `kanban admit` of a loop that would run here, during a hold
BOOKED = "loop_host_booked"         # on the run, written right before its stub starts
FALLBACK = "loop_host_fallback"     # on the run instead: a loop on this host after a refusal, with the reason
STAYED = "loop_stayed"              # on every run :func:`asked` for a pool host whose loop is here: reason, detail, hosts
NO_LOOP_HOST = "no_loop_host"       # placement_waits code: the line holds, and no host that runs this card's loop is open
RESOURCES_OFF_FILE = "worker-loop-resources.off"  # in the same state dir; hermes-home's allocator reads it too
OLD_MAX_STUBS = 70                  # the count that file brings back
STUB_GIB = 0.25                     # one stub here: 63 live ones measured 2026-12-27, 0.15 median, 0.22 max
OWED = "loop_host_stop_owed"        # on an ended run: its stub was first seen dead, at this reading of this boot's monotonic clock
STOP_WAIT = "loop_host_stop_unconfirmed"    # respawn-guard reason: the card's last run is not proven dead on its host
STOP_TRY_SECONDS = 30               # one connection that asks a host to end a run and prove it is given this long
UNREACHED_SECONDS = 16 * 60         # a host that cannot be asked: this long after the stub was seen dead its loop has ended itself
RECENT_RUNS = 5000                  # :func:`settle_stops` looks at this many newest runs: days of them
FALLBACK_MINUTES_DEFAULT = 10
_LOOP_LINE = re.compile(r"^loop: (host|studio)[ \t\r]*$", re.MULTILINE)
_GREEN = re.compile(r"^Green in every column: (.*) \(\d+ of \d+\)$", re.MULTILINE)
_HOLDS = re.compile(r"^\| ([^ |]+) \| ok\b", re.MULTILINE)      # the first column is the generation
_BEHIND = re.compile(r"^Green one deploy behind, at ([0-9a-f]{40}): (.*)$", re.MULTILINE)
_COMMIT = re.compile(r"^Dispatcher commit: ([0-9a-f]{40})$", re.MULTILINE)
_DOOR = re.compile(r"^Relay door asked: (\d+)\b", re.MULTILINE)
_ALSO = re.compile(r"^Also answers: (\d+) \([^)\n]*\) on (.*)$", re.MULTILINE)     # one line per further door


def _default_is_host() -> bool:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    return _root_kanban_cfg().get("worker_loop_default") == "host"


def _free_memory() -> Optional[tuple[int, int]]:
    """This host's ``(available, total)`` memory in KiB; None when it cannot be read."""
    try:
        import psutil
        memory = psutil.virtual_memory()
    except Exception:  # health: allow BLE001 -- psutil raises OS-specific errors; an unread host holds no start
        return None
    return memory.available // 1024, memory.total // 1024


def _stub_fits(conn: sqlite3.Connection) -> bool:
    """Whether this host has room for one more stub: with it, free memory is still above the ``critical`` line of
    ``gateway.memory_status`` (5 % of the total). Memory that cannot be read holds nothing back."""
    from gateway.memory_status import PRESSURE_CRITICAL, classify_pressure
    from hermes_cli.kanban_db import kanban_home
    from hermes_cli.kanban_db_graph import running_host_loops
    if (kanban_home() / "state" / RESOURCES_OFF_FILE).exists():
        return running_host_loops(conn) < OLD_MAX_STUBS
    free = _free_memory()
    return free is None or classify_pressure(max(0, free[0] - int(STUB_GIB * 2 ** 20)), free[1]) != PRESSURE_CRITICAL


def _fallback_minutes() -> int:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    value = _root_kanban_cfg().get("loop_host_fallback_minutes")
    return value if type(value) is int and value >= 0 else FALLBACK_MINUTES_DEFAULT


class HostLoopLost(RuntimeError):
    """A start that skipped the agent start line as a host loop would now be a loop on this host: a deploy moved the
    commit, or the table changed, between the two. Nothing started; the card is ready again and asks the line."""


def _readiness() -> str:
    """The saved readiness table; empty when it is absent, unreadable or about neither of the last two commits deployed
    here. One about the older of them comes without the hosts that were a deploy behind it: they are two behind now."""
    from hermes_cli.kanban_db import kanban_home
    from hermes_cli.kanban_loop_stub import previous_commit, runtime_commit
    try:
        text = (kanban_home() / "state" / READINESS_FILE).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return ""
    read_for = _COMMIT.search(text)
    if read_for is None:
        return ""
    if read_for[1] == runtime_commit():
        return text
    return _BEHIND.sub("", text) if read_for[1] == previous_commit() else ""


def _behind_hosts(table: str) -> frozenset[str]:
    found = _BEHIND.search(table)
    return frozenset(found[2].split(", ")) if found else frozenset()


def commit_on(host: str) -> Optional[str]:
    """The commit a loop on ``host`` runs, on both ends: the newest of the last two deployed here that the readiness table
    says the host has. The runtime's own when the table does not say."""
    from hermes_cli.kanban_loop_stub import runtime_commit
    table = _readiness()
    found = _BEHIND.search(table) if host in _behind_hosts(table) else _COMMIT.search(table)
    return found[1] if found else runtime_commit()


def stub_env(host: Any) -> dict[str, str]:
    """What the stub of a loop on ``host`` is told beyond the worker's environment: the commit to run."""
    from hermes_cli.kanban_loop_stub import COMMIT_ENV
    return {COMMIT_ENV: commit_on(host.name) or ""}


def green_hosts() -> frozenset[str]:
    """Hosts green in every column of the saved readiness table, with either commit."""
    table = _readiness()
    found = _GREEN.search(table)
    return (frozenset(found[1].split(", ")) - {"none"} if found else frozenset()) | _behind_hosts(table)


def fit_hosts(body: Optional[str]) -> frozenset[str]:
    """Hosts the card's line, or without one the switch, lets its loop run on. Empty is a loop on this host."""
    lines = _LOOP_LINE.findall(body or "")
    if "studio" in lines or not (lines or _default_is_host()):
        return frozenset()
    return green_hosts().union(_HOLDS.findall(_readiness()) if lines else ())


def asked(body: Optional[str]) -> bool:
    """Whether the switch or the card's own line asks for loops on pool hosts, so that a loop here needs a reason."""
    return _default_is_host() or "host" in _LOOP_LINE.findall(body or "")


def _refusals(conn: sqlite3.Connection, task_id: str) -> list:
    """The card's refusal events for the commit a stub would run on that host now, oldest first."""
    from hermes_cli.kanban_db_graph import events_of_kind
    from hermes_cli.kanban_loop_stub import REFUSED
    said = [(e, e.payload or {}) for e in events_of_kind(conn, task_id, REFUSED)]
    return [e for e, p in said if p.get("host") and p.get("commit") == commit_on(p["host"])]


def refused_by(conn: sqlite3.Connection, task_id: str) -> frozenset[str]:
    """Hosts that refused this card's loop for the commit a stub would run there now."""
    return frozenset(e.payload["host"] for e in _refusals(conn, task_id))


def overdue(conn: sqlite3.Connection, task_id: str) -> Optional[str]:
    """Why the card is a loop on this host whatever :func:`loop_hosts` says, or None: ``loop_host_fallback_minutes`` have
    passed since its last refusal and no host has started its loop since. So a wrong :func:`loop_hosts` costs minutes."""
    from hermes_cli.kanban_db_graph import events_of_kind
    from hermes_cli.kanban_loop_stub import STARTED
    said, minutes = _refusals(conn, task_id), _fallback_minutes()
    if not said or time.time() - said[-1].created_at < minutes * 60 or any(
            e.id > said[-1].id for e in events_of_kind(conn, task_id, STARTED, said[-1].created_at)):
        return None
    return f"no host took it within {minutes} min after a refusal by {', '.join(sorted({e.payload['host'] for e in said}))}"


def loop_hosts(conn: sqlite3.Connection, row: Any, only: Any, plan: Any, assignee: Optional[str],
               board: Optional[str], cache: dict) -> list[str]:
    """The hosts this card can use that can still run its loop: of its routed ones ``only`` (None = every pool host),
    those that serve ``assignee``, can hold ``board``, are open to new work (a full one is; a drained, excluded,
    unreachable or fwa-held one is not) and have not refused it. Placement and the wake both ask here."""
    from hermes_cli import kanban_db as kb, kanban_pause_hold
    from hermes_cli.kanban_native_worker import lane_on_pool
    left = frozenset(plan.hosts) if lane_on_pool(assignee) else fit_hosts(row["body"]) - refused_by(conn, row["id"])
    names = {str(h).lower() for h in (plan.hosts if only is None else only)}
    board = kb._normalize_board_slug(board) or kb.get_current_board()
    return [n for n, host in plan.hosts.items() if n in left and n.lower() in names and assignee in host.profiles
            and plan.board_refusal(n, board) is None and plan.pin_host_refusal(n, skip_admission=True) is None
            and kanban_pause_hold.destination_wait(n, cache) is None]


def host_left(conn: sqlite3.Connection, board: Optional[str], rows: Any, plan: Any, caps: Any, caps_out: dict,
              ports: dict, routes: dict, cache: dict, task: Any) -> tuple[bool, Optional[str]]:
    """For the wake: whether a host this tick's final route gives ``task`` is one of its loop hosts, and its pin: a pool
    host, or ``studio`` for a card this tick routed here."""
    from hermes_cli import kanban_capability_exclude
    from hermes_cli.kanban_db_dispatch import _portable_only, _root_kanban_cfg
    from hermes_cli.kanban_placement_reasons import PIN_STUDIO
    row = next((r for r in rows if r["id"] == task.id), None)
    route, pin = routes.get(task.id, ("local", None))
    if row is None or plan is None or route not in ("pin", "origin", "portable"):
        return False, PIN_STUDIO if row is not None and plan is not None and route == "local" else None
    only: Any = (pin,)
    if route == "portable":
        pin = None
        only = _portable_only(conn, row, task.assignee, plan, caps, caps_out.get("only", {}).get(task.id), ports.get(task.id))[0]
        if kanban_capability_exclude.enabled(_root_kanban_cfg()):
            only = kanban_capability_exclude.exclude(conn, row, only, None, list(plan.hosts))[0]
        only = getattr(only, "fallback", only)      # a prose preference is soft: its hard set decides
    return bool(loop_hosts(conn, row, only, plan, task.assignee, board, cache)), pin


def _pool_name(host: Any) -> Optional[str]:
    """The name of a pool host, or a card's route while no host is chosen yet; None for this host."""
    from hermes_cli.kanban_worker_hosts import is_pool_host
    name = getattr(host, "name", host)
    return name if is_pool_host(name) and host != "local" else None


def _lane_there(assignee: Optional[str], host: Any) -> bool:
    """Whether ``assignee`` is a native lane that runs on ``host``, a pool host or a route to one."""
    from hermes_cli.kanban_native_worker import lane_on_pool
    return _pool_name(host) is not None and lane_on_pool(assignee)


def wanted(body: Optional[str], host: Any) -> bool:
    """Whether the card's line, or without one the switch, puts its loop on ``host``: the placed pool host, or the card's
    route (a string) while no host is chosen yet, which then stands for any green host."""
    name = _pool_name(host)
    if name is None:
        return False
    fit = fit_hosts(body)
    return bool(fit) if isinstance(host, str) else name in fit


def _also_answers() -> dict[int, frozenset[str]]:
    """Port of each further relay door the readiness table asked for -> the hosts it answered on."""
    from hermes_cli.kanban_db import kanban_home
    if (kanban_home() / "state" / DOORS_OFF_FILE).exists():
        return {}
    return {int(port): frozenset(hosts.split(", ")) - {"none"} for port, hosts in _ALSO.findall(_readiness())}


def _door_hosts(url: Optional[str]) -> Optional[frozenset[str]]:
    """The pool hosts that serve the provider at ``url``; None is all of them. A loopback one is a relay door each host
    runs itself: green covers the door every green host was asked for, and another door only where it answered."""
    if not url:
        return frozenset()
    parts, door = urlsplit(url), _DOOR.search(_readiness())
    if parts.hostname not in ("127.0.0.1", "localhost", "::1") or door is None or parts.port == int(door[1]):
        return None
    return _also_answers().get(parts.port or 0, frozenset())


def loops_on_host(conn: sqlite3.Connection, task: Any, host: Any) -> bool:
    """Whether ``task``, on the route it carries, runs its agent loop on ``host`` (see :func:`wanted`): no reason in
    :func:`stays` keeps it here."""
    return stays(conn, task, host) is None


def stays(conn: sqlite3.Connection, task: Any, host: Any) -> Optional[tuple[str, str]]:
    """Why ``task``'s agent loop runs on this host and not on ``host``, as (code, detail); None when it runs there. A card
    that stays here for its line or the table imports no loop code. A host that refused it is out, and every host once it
    is :func:`overdue`. A delegation unit is a runner of its own, never this loop."""
    from hermes_cli.kanban_delegations_board import conn_is_delegations
    if _lane_there(task.assignee, host):
        return ("delegation", "a delegation unit is no agent loop") if conn_is_delegations(conn) else None
    if _pool_name(host) is None:
        return "unplaced", "the card itself was placed on this host"

    def among(hosts: frozenset[str]) -> bool:
        return bool(hosts) if isinstance(host, str) else host.name in hosts

    fit = fit_hosts(task.body)
    if not among(fit):
        return _unfit(task.body)
    from hermes_cli.kanban_loop_stub import login_url, opted_in
    refused = refused_by(conn, task.id)
    left = fit - refused
    late = overdue(conn, task.id)
    if late is not None or not among(left):
        return "refused", late or f"refused by {', '.join(sorted(refused))}"
    if conn_is_delegations(conn):
        return "delegation", "a delegation unit is no agent loop"
    if not opted_in(task):
        return "no_stub", "a goal-loop card, or a profile that runs a native lane or does not resolve"
    url = login_url(task)
    if not url:
        return "no_login", "its provider has no login that can be sent to a pool host"
    served = _door_hosts(url)
    if served is None or among(left & served):
        return None
    return "no_door", f"its provider's door, port {urlsplit(url).port}, answers on {', '.join(sorted(served)) or 'no pool host'}"


def _unfit(body: Optional[str]) -> tuple[str, str]:
    """Why :func:`fit_hosts` leaves out the host a card is on."""
    if "studio" in _LOOP_LINE.findall(body or ""):
        return "card_line", "the card says loop: studio"
    if not asked(body):
        return "switch", "kanban.worker_loop_default is not host"
    if not _readiness():
        from hermes_cli.kanban_loop_stub import runtime_commit
        return "no_table", f"no readiness table for the running commit {(runtime_commit() or 'unknown')[:12]}"
    return "not_green", "the readiness table does not name the host as ready"


def stay_note(conn: sqlite3.Connection, task: Any, host: Any) -> dict:
    """The :data:`STAYED` payload of a start on ``host`` (None: unplaced) whose loop is here."""
    from hermes_cli.kanban_provider_health import effective_provider
    reason, detail = stays(conn, task, host) or ("changed", "a pool host became ready while this start was booked")
    return {"reason": reason, "detail": detail, "host": _pool_name(host), "provider": effective_provider(task),
            "hosts": sorted(fit_hosts(task.body))}


def no_door(task: Any, lane: Any) -> Optional[str]:
    """Why no green pool host can run ``task``'s loop whatever its load: its provider has no door there, or no login that
    can be sent. None when one can, for a card whose loop is not for a pool host, and while the table names no green host
    (it says nothing about doors then). ``task`` is judged on the route ``lane`` (``kb.get_lane_model_override``, or None)
    gives it, and not changed."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_loop_stub import login_url, opted_in
    from hermes_cli.kanban_provider_health import effective_provider
    hosts = fit_hosts(task.body)
    if not hosts or not opted_in(task):
        return None
    task = copy.copy(task)
    kb.apply_lane_model_override(task, lane)
    url = login_url(task)
    served = _door_hosts(url)
    if served is None or hosts & served:
        return None
    name = effective_provider(task)
    if not url:
        return f"its provider {name} has no login that can be sent to any pool host"
    return f"its provider {name} has no door on any pool host: port {urlsplit(url).port} answers on none of {', '.join(sorted(hosts))}"


def line_wait(conn: sqlite3.Connection, held: str, row: Any, route: Any, assignee: Optional[str], host_loop: Callable[..., bool],
              *, lane_of: Callable[[Optional[str]], Any], ask: Callable[[str, str], tuple[bool, Any]]) -> Optional[str]:
    """Why this card waits while the start line holds (``held``); None when ``host_loop`` (:func:`passes_start_line`) lets
    it past. :data:`NO_LOOP_HOST` with the missing door when its loop is for a pool host and none serves its provider,
    because then this host's load is not what it waits for. The provider is the one the line judged: ``ask``'s fallback
    when the card's own is capped."""
    if host_loop(row, route, assignee, ask=ask):
        return None
    from hermes_cli import kanban_db as kb
    from hermes_cli.studio_agent_pause import is_load_wait
    if not assignee or not is_load_wait(held) or _pool_name(route) is None:
        return held
    task = kb.get_task(conn, row["id"])
    if task is None:
        return held
    task.assignee = assignee
    kb.apply_lane_model_override(task, lane_of(assignee))
    fallback = ask(row["id"], assignee)[1]
    if fallback is not None:
        task.model_override, task.provider_override = fallback[0]
    door = no_door(task, None)
    return f"{NO_LOOP_HOST} ({door})" if door else held


def start_note(conn: sqlite3.Connection, task: Any, host: Any) -> tuple[Optional[str], dict]:
    """The event a start on ``host`` (None: unplaced) writes on its run: BOOKED for a host loop, FALLBACK with the reason
    for a loop on this host after a refusal, else no event."""
    if loops_on_host(conn, task, host):
        return BOOKED, {"host": host.name}
    refused = refused_by(conn, task.id)
    if not refused:
        return None, {}
    by, left = ", ".join(sorted(refused)), ", ".join(sorted(fit_hosts(task.body) - refused))
    if not left:
        return FALLBACK, {"reason": f"every green host refused it: {by}"}
    return FALLBACK, {"reason": overdue(conn, task.id)
                      or f"refused by {by}; no start on {left} (full, or not a host this card can use)"}


def book_start(conn: sqlite3.Connection, task: Any, host: Any, exempt: bool = False) -> bool:
    """Whether a claimed card starts as a stub on ``host``. Its run says so, or why its loop stays here. ``exempt``: the
    start skipped the agent start line as a host loop, so it is one or raises :class:`HostLoopLost`."""
    from hermes_cli import kanban_db as kb
    kind, said = start_note(conn, task, host)
    notes = [(kind, said)] if kind else []
    if kind != BOOKED:
        stay = stay_note(conn, task, host)
        if exempt:
            raise HostLoopLost(f"not started: it passed the agent start line as a loop on {stay['host']}, and now its "
                               f"loop would run on this host ({stay['reason']}: {stay['detail']})")
        notes.append((STAYED, stay))
    with kb.write_txn(conn):
        for name, payload in notes:
            kb._append_event(conn, task.id, name, payload, run_id=task.current_run_id)
    return kind == BOOKED


def passes_start_line(conn: sqlite3.Connection, row: Any, host: Any, assignee: Optional[str], fallback: Any = None, *,
                      ask: Optional[Callable[[str, str], tuple[bool, Any]]] = None,
                      lane_of: Callable[[Optional[str]], Any], now: int, capped: bool = True) -> bool:
    """Whether this card's start skips the agent start line: a host loop, while its stub fits here (the switch on). It
    is judged as it will spawn: for ``assignee``, on its lane's route or the tick's ``fallback`` from a capped pool.
    Before the tick has looked for one, ``ask`` does (``(deferred, fallback)``; it probes, so only for a card that gets
    this far). A deferred card is judged on its own route: its turn says why it waits. ``capped=False`` (admit) leaves
    the stub's room out: only where the loop runs."""
    from hermes_cli import kanban_db as kb
    if not assignee or not (wanted(row["body"], host) or _lane_there(assignee, host)):
        return False
    if capped and _default_is_host() and not _stub_fits(conn):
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
    """Make every card ready again whose stub ended because the host refused the loop. No agent ran and the next run goes
    to another host, so nothing is waited for: no failure, no cooldown. Runs before the crash sweep, which would book
    the stub's exit code as ``infra_unavailable``. Then, in the same place of the tick, :func:`settle_stops`."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _record_task_failure
    from hermes_cli.kanban_loop_stub import REFUSED
    for task in kb.list_tasks(conn, status="running"):
        run_id = task.current_run_id
        if not (task.worker_pid and run_id and str(task.claim_lock).startswith(kb._host_prefix())):
            continue
        refused = kb._latest_event(conn, task.id, REFUSED, run_id)
        if refused is None or kb._recorded_worker_alive(conn, task.id, task.worker_pid, run_id):
            continue
        said = kb._json_dict(refused["payload"])
        _record_task_failure(
            conn, task.id, f"{said.get('host')} refused the worker loop (rc {said.get('rc')}); the next run "
            "leaves that host out. No failure counted.", outcome="reclaimed", infrastructure=True, release_claim=True, end_run=True,
            expected_run_id=run_id)
    settle_stops(conn)


def other_hold(cache: dict) -> Optional[str]:
    """What besides the agent start line closes this host to a new agent loop: an fwa hold or the agent pause (a recording
    is one). ``cache`` is the tick's fwa cache."""
    from hermes_cli import kanban_pause_hold
    return kanban_pause_hold.local_destination_wait(cache)


def start_hold(manual: bool, studio_loop: bool, cache: dict, *, book: bool = False) -> Optional[str]:
    """Why a start whose loop would run on this host waits, or None. Every :func:`other_hold` refuses a ``manual`` start
    (``kanban admit``), by name; its ``--studio-loop`` overrides the start line's load hold and nothing else. ``book``
    counts this start on the line, so that a burst stops inside one tick."""
    from hermes_cli import studio_agent_pause
    other = other_hold(cache) if manual else None
    if other is not None:
        return other
    held = studio_agent_pause.load_hold(book=book)
    return None if studio_loop and studio_agent_pause.is_load_wait(held) else held


def pool_host(plan: Any, name: Optional[str]) -> Any:
    """The registered pool host ``name`` names, matched without case as a resume pin is admitted; None for no such host."""
    low = str(name or "").lower()
    return next((h for h in plan.config.pool_hosts if h.name.lower() == low), None) if plan is not None and low else None


def _other_routes(conn: sqlite3.Connection, row: Any) -> Optional[list[tuple[Any, str]]]:
    """Every ``(model, provider)`` besides its own that the launch may start this card on, when its own route is capped:
    the rungs of its profile's fallback chain and a pinned sub's family pool. None when they cannot be read."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.config import load_config
    from hermes_cli.config_backend import ConfigBackendUnavailable
    from hermes_cli.fallback_config import get_fallback_chain
    from hermes_cli.kanban_db_dispatch import _worker_profile_scope
    from hermes_cli.kanban_provider_health import effective_provider
    from hermes_cli.model_policy import sub_pin_family_pool
    from hermes_cli.profiles import normalize_profile_name, resolve_profile_env
    task = kb.get_task(conn, row["id"])
    try:
        with _worker_profile_scope(resolve_profile_env(normalize_profile_name(row["assignee"]))):
            chain = get_fallback_chain(load_config())
    except (Exception, ConfigBackendUnavailable):  # health: allow BLE001 -- a chain source can raise anything, the latter is a SystemExit: neither may end the tick
        return None
    if task is None:
        return None
    routes = [(r.get("model"), r["provider"]) for r in chain if isinstance(r.get("provider"), str) and r["provider"]]
    family = sub_pin_family_pool(effective_provider(task)) if task.pin_sub_reason else None
    return routes + ([(task.model_override, family)] if family else [])


def review_start_wait(conn: sqlite3.Connection, row: Any, pin: Optional[str], plan: Any,
                      host_loop: Callable[..., bool], cache: dict) -> Optional[str]:
    """Why a review holds no start of this tick though its destination is open, or None: its loop would run on this
    host and the agent start line holds. It runs here when the review is bound to no pool host, or the host it is
    bound to (its resume ``pin``, else its origin where origins are enforced; :func:`pool_host`, as the launch
    resolves a pin) does not run it. ``host_loop`` is the dispatcher's own :func:`passes_start_line`.

    The rule is unsure = keep: only a review the launch is PROVEN to hold is dropped. The launch judges it on the
    route it starts on, which is a fallback when its own route is capped, and no provider is probed before the
    reservations. So a bound review is dropped only when its loop runs on its host on none of the routes the launch
    could pick: its own, and every one of :func:`_other_routes`. Unreadable routes keep it; the launch decides."""
    from hermes_cli import kanban_continuation, kanban_db_dispatch
    held = start_hold(False, False, cache)
    if held is None:
        return None
    enforced = kanban_continuation.mode(kanban_db_dispatch._root_kanban_cfg()) == "enforce"
    host = pool_host(plan, pin or (row["origin_host"] if enforced else None))
    if host is None:
        return held
    if host_loop(row, host, row["assignee"]):
        return None
    others = _other_routes(conn, row)
    return None if others is None or any(host_loop(row, host, row["assignee"], (r, None)) for r in others) else held


class NoLoopHost(list):
    """No host to ask the allocator for: this host's start line holds, and none that can run the card's loop is open.
    ``why`` is the card's wait, with what each of its loop hosts said."""

    def __init__(self, why: str) -> None:
        super().__init__()
        self.why = why


def closed_wait(only: Any, held: dict, pin: Any) -> Optional[str]:
    """Why a card waits before the allocator is asked: it is :class:`NoLoopHost`, or the one host it is bound to
    (``pin``) is in ``held``, the hosts a live fwa hold closes to new work."""
    low = str(pin).lower() if pin else None
    return getattr(only, "why", None) or next((why for host, why in held.items() if host.lower() == low), None)


def _closed(conn: sqlite3.Connection, row: Any, only: Any, plan: Any, silent: set, runs: Callable[[str], bool],
            assignee: Optional[str], board: Optional[str], cache: dict) -> str:
    """Why each host fit for this card's loop is not asked for it now: the first of :func:`loop_hosts`' reasons."""
    from hermes_cli import kanban_db as kb, kanban_pause_hold
    names = {str(h).lower() for h in (plan.hosts if only is None else only)}
    board = kb._normalize_board_slug(board) or kb.get_current_board()
    refused = refused_by(conn, row["id"])
    checks: tuple[Callable[[str], Any], ...] = (
        lambda n: n in refused and "refused its loop",
        lambda n: n.lower() not in names and "not a host this card can use",
        lambda n: assignee not in plan.hosts[n].profiles and f"does not serve {assignee}",
        lambda n: plan.board_refusal(n, board),
        lambda n: plan.pin_host_refusal(n, skip_admission=True),
        lambda n: kanban_pause_hold.destination_wait(n, cache),
        lambda n: n in silent and "no answer to this tick's probe",
        lambda n: not runs(n) and "its provider's door does not answer there",
    )
    said = [f"{n}: {next((why for why in (check(n) for check in checks) if why), 'open')}"
            for n in sorted(fit_hosts(row["body"])) if n in plan.hosts]
    return "; ".join(said) or "none of them is a pool host of this board"


def candidate_hosts(only: Any, plan: Any, host_loop: Callable[..., bool], row: Any, *how: Any, route: str,
                    force_host: Optional[str], studio_loop: bool, cache: dict, conn: sqlite3.Connection,
                    board: Optional[str]) -> Any:
    """The hosts the allocator is asked for: the card's routed hosts ``only`` (None = every pool host), and once one has
    refused its loop, the :func:`loop_hosts` of them until it is :func:`overdue`. The agent start line holds only a
    start whose agent loop would run on this host: while it holds, a card whose loop can go to a pool host is asked of
    the open hosts that run it and of no other, so that a pick is a start and never comes back to the line; with none
    it waits as :class:`NoLoopHost`, and nothing is booked. With the line open: while one of those
    :func:`loop_hosts` has the relay door this card's loop calls, every host that cannot run it is left out; one that
    did not answer this tick's probe does not count (a full one does). For ``kanban admit --host any``, while :func:`start_hold` holds:
    those that ``host_loop`` passes, so that a pick is a start. With none, ``only`` as it was: a loop on this host, which
    a hold refuses with :func:`held_reason`. A pin or an admit to one host is left alone. ``how``: assignee, fallback."""
    if route != "portable" or force_host not in (None, ADMIT_ANY):
        return only
    fit = fit_hosts(row["body"])
    # No load sample: an answer with a stale pressure reading is also ``reachable: False``, and allocd may still pick it.
    silent = {n for n, d in plan.detail.items() if d.get("reachable") is False and d.get("load1") is None}
    if fit and force_host is None and host_loop(row, route, *how) and start_hold(False, studio_loop, cache) is not None:
        def runs(name: str) -> bool:
            return host_loop(row, plan.hosts[name], *how)
        return [n for n in loop_hosts(conn, row, only, plan, how[0], board, cache) if n not in silent and runs(n)] \
            or NoLoopHost(f"{NO_LOOP_HOST} ({_closed(conn, row, only, plan, silent, runs, how[0], board, cache)})")
    if fit and refused_by(conn, row["id"]) and overdue(conn, row["id"]) is None:
        only = loop_hosts(conn, row, only, plan, how[0], board, cache) or only
    every_door = fit.intersection(*_also_answers().values())
    if fit and not every_door.issuperset(plan.hosts) and host_loop(row, route, *how):
        only = [n for n in loop_hosts(conn, row, only, plan, how[0], board, cache) if n not in silent
                if n in every_door or host_loop(row, plan.hosts[n], *how)] or only
    if force_host is None or start_hold(True, studio_loop, cache) is None:
        return only
    names = {str(h).lower() for h in (plan.hosts if only is None else only)}
    return [n for n, host in plan.hosts.items()
            if n.lower() in names and how[0] in host.profiles and host_loop(row, host, *how)] or only


def held_reason(held: str, host_loop: Callable[..., bool], plan: Any, row: Any, *how: Any,
                force_host: Optional[str], cache: dict, pool: tuple = ("local", None, None)) -> str:
    """Why this card did not start: this host holds (``held``) and its loop would run on this host. ``kanban admit``
    (``force_host``) also hears what would start it. ``host_loop`` is the dispatcher's own :func:`passes_start_line`.
    ``pool``: the card's route, the host the allocator gave it and the allocator's refusal. A card whose loop can go to
    a pool host waits for the pool and not for this host's line, so it says the pool's answer."""
    if force_host is None:
        route, placed, refusal = pool
        if (placed is not None or refusal) and host_loop(row, route, *how):
            return refusal or f"{NO_LOOP_HOST} ({placed.name}: booked and given back, it does not run this card's loop)"
        return held
    from hermes_cli.studio_agent_pause import is_load_wait
    if force_host == ADMIT_ANY:
        way = "no pool host eligible for this card can run its loop"
    elif any(host_loop(row, host, *how) for host in (plan.hosts.values() if plan is not None else ())):
        way = "`--host any` looks for an eligible pool host that can run its loop"
    else:
        way = "no pool host can run its loop"
    # Offered only where it would work: the load hold is all that stands in the way.
    override = (". A card that really needs the Studio now: admit again with --studio-loop"
                if is_load_wait(held) and other_hold(cache) is None else "")
    return (f"{ADMIT_FULL_LOOP}: new agent starts are held on the Studio, {held}, and this card's agent loop would run on "
            f"the Studio; {way}{override}")


# -- a run whose stub is gone -------------------------------------------------------------------------------------

_Guard = TypeVar("_Guard", bound=Callable[..., Optional[str]])


@dataclasses.dataclass
class _Ask:
    """What this process knows of asking one run's host: the open connection and when it was made, and how the last
    one that ended came out (``silent``: no answer; ``alive``: the host answered, and something of the run lives)."""
    proc: Optional[subprocess.Popen] = None
    since: float = 0.0
    last: Optional[str] = None


_asking: dict[tuple[str, int], _Ask] = {}       # (board file, run id) -> the asking of its host


def term_polls(conn: Optional[sqlite3.Connection], run_id: Optional[int]) -> int:
    """Half-second polls a worker gets between SIGTERM and SIGKILL: ten, and for the stub of a loop on a pool host
    enough for that host to end the run and prove it (``kanban_loop_stub.STOP_WAIT_SECONDS``) and two seconds more."""
    from hermes_cli.kanban_db_graph import run_has_event
    from hermes_cli.kanban_loop_stub import SENT, STOP_WAIT_SECONDS
    stub = conn is not None and run_id is not None and run_has_event(conn, run_id, SENT)
    return (STOP_WAIT_SECONDS + 2) * 2 if stub else 10


def _stub_dead_for(conn: sqlite3.Connection, run: Any) -> Optional[float]:
    """Seconds, on this host's monotonic clock, since the stub of ended ``run`` was first seen dead here; None while
    it lives (it has the host end the run itself, and the terminal reap ends it). The first sight is written on the
    run with that clock's reading and this boot's id, so a restarted dispatcher counts on. A reading of another
    boot, whose clock began again, counts for nothing: the wait starts again."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import _boot_id
    from hermes_cli.kanban_db_dispatch import _worker_alive
    from hermes_cli.kanban_db_graph import newest_run_event
    if run["worker_pid"] and str(run["claim_lock"] or "").startswith(kb._host_prefix()) \
            and _worker_alive(run["worker_pid"], run["worker_started_at"]):
        return None
    now, boot = time.monotonic(), _boot_id()
    said = newest_run_event(conn, run["id"], OWED)
    if said.get("boot") == boot and type(said.get("mono")) in (int, float) and said["mono"] <= now:
        return now - said["mono"]
    with kb.write_txn(conn, allow_nested=True):      # the guard may ask inside a caller's transaction
        kb._append_event(conn, run["task_id"], OWED, {"mono": now, "boot": boot}, run_id=run["id"])
    return 0.0


def _unsettled(conn: sqlite3.Connection, **which: Any) -> list:
    """Ended runs whose start went to a pool host and that nothing has said dead (``open_host_runs``)."""
    from hermes_cli.kanban_db_graph import open_host_runs
    from hermes_cli.kanban_loop_stub import ENDED, SENT
    return open_host_runs(conn, SENT, ENDED, **which)


def stop_wait(conn: sqlite3.Connection, task_id: str, now: int, detail: Optional[dict] = None) -> Optional[str]:
    """:data:`STOP_WAIT` while the card's last run may still have a process on a pool host: its start went there, and
    its run has no word that the host proved it dead or stayed unreachable past the loop's own end
    (:func:`settle_stops` and the stub write that). No time alone opens this. ``now``, the wall clock, only tells the
    card when the wait ends at the latest."""
    from hermes_cli import kanban_db as kb
    for run in _unsettled(conn, card=task_id):
        dead_for = _stub_dead_for(conn, run)
        if detail is not None:
            host = kb._json_dict(run["payload"]).get("host")
            latest = "" if dead_for is None else time.strftime(
                ", or until %H:%M if it cannot be reached", time.localtime(now + max(UNREACHED_SECONDS - dead_for, 0) + 60))
            detail["hold"] = f"waiting for {host} to confirm run {run['id']} is dead{latest}"
        return STOP_WAIT
    return None


def after_stop_wait(guard: _Guard) -> _Guard:
    """The respawn guard behind :func:`stop_wait`: asked before every start of a card, from every lane."""
    @functools.wraps(guard)
    def checked(conn: sqlite3.Connection, task_id: str, **how: Any) -> Optional[str]:
        return stop_wait(conn, task_id, int(time.time()), how.get("detail")) or guard(conn, task_id, **how)
    return cast(_Guard, checked)


def _ask_stop(start: dict, task_id: str) -> Optional[subprocess.Popen]:
    """Open one connection that has the host of ``start`` end that run and prove it; None when it cannot be made."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    from hermes_cli.kanban_loop_attach import FENCE
    from hermes_cli.kanban_loop_stub import boot_remote, host_ssh_argv
    from hermes_cli.kanban_worker_pool import load_pool
    fence, commit = str(start.get("fence")), str(start.get("commit"))
    host = next((h for h in load_pool(kb.kanban_home() / "fleet", kanban_cfg=_root_kanban_cfg())[0]
                 if h.name == start.get("host")), None)
    if host is None or not FENCE.fullmatch(fence) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        return None
    remote = boot_remote(commit, entry="hermes_cli.kanban_loop_attach", before=f"export HERMES_KANBAN_TASK={task_id}; ")
    try:
        proc = subprocess.Popen(host_ssh_argv(host, remote), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"fence": fence, "stop": True}).encode() + b"\n")
        proc.stdin.close()
    except OSError:
        return None
    return proc


def _answer(proc: subprocess.Popen) -> Optional[dict]:
    """The host's word, from an ended connection that asked it to end a run: ``dead`` true with the ``proof``, or
    false; None when it gave none."""
    assert proc.stdout is not None
    for line in reversed((proc.stdout.read() or b"").splitlines()):
        try:
            said = json.loads(line)
        except ValueError:
            continue
        if isinstance(said, dict) and "dead" in said:
            return said
    return None


def _drop(proc: Optional[subprocess.Popen]) -> None:
    if proc is not None and proc.poll() is None:
        proc.kill()
        proc.wait()


def settle_stops(conn: sqlite3.Connection, ask: Callable[[dict, str], Optional[subprocess.Popen]] = _ask_stop) -> None:
    """For every ended run whose stub is dead and that nothing has said dead: have its host end it and prove it, once
    a tick, without waiting (a connection is read on a later tick; the dispatcher never waits for a host). The run is
    settled, and its card's next run may start, by one of two words written on it. ``dead``, with the host's proof
    that no process of it is left. Or ``unreachable``: the last asking brought no answer at all, and
    :data:`UNREACHED_SECONDS` have passed on this host's monotonic clock since the stub was first seen dead, by when
    the loop has ended itself. A host that answers that something of the run still lives is asked again, for as long
    as it takes."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_loop_stub import ENDED
    board = conn.execute("PRAGMA database_list").fetchone()[2]
    before = {key: _asking.pop(key) for key in [k for k in _asking if k[0] == board]}
    for run in _unsettled(conn, newest=RECENT_RUNS):
        dead_for = _stub_dead_for(conn, run)
        if dead_for is None:
            continue
        state, said = before.pop((board, run["id"]), None) or _Ask(), None
        if state.proc is not None and state.proc.poll() is not None:
            said, state.proc = _answer(state.proc), None
            state.last = "silent" if said is None else "alive"
        elif state.proc is not None and time.monotonic() - state.since > STOP_TRY_SECONDS:
            _drop(state.proc)
            state.proc, state.last = None, "silent"
        word = None
        if said is not None and said.get("dead"):
            word = {"how": "dead", "proof": said.get("proof")}
        elif state.last == "silent" and dead_for > UNREACHED_SECONDS:
            word = {"how": "unreachable", "seconds": int(dead_for)}
        if word is not None:
            _drop(state.proc)
            with kb.write_txn(conn):
                kb._append_event(conn, run["task_id"], ENDED, {**word, "by": "dispatcher"}, run_id=run["id"])
            continue
        if state.proc is None:
            state.proc, state.since = ask(kb._json_dict(run["payload"]), run["task_id"]), time.monotonic()
            if state.proc is None:      # no such pool host any more, or no ssh: it cannot be asked
                state.last = "silent"
        _asking[board, run["id"]] = state
    for state in before.values():       # its run is settled, or its stub is back
        _drop(state.proc)
