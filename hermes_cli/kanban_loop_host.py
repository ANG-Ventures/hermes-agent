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
has refused it, the card is a loop on this host; when none has taken it ``kanban.loop_host_fallback_minutes`` after a
refusal (:func:`overdue`), so is a start on any host but one of those that has not refused it. Its run says why
(:data:`FALLBACK`). Every other run whose loop stays here although it was asked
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
behind. The card's next run starts (:func:`stop_wait`) only when the host has PROVEN every such run of the card dead,
every process of it gone, which :func:`settle_stops` asks of it every tick; or when the host cannot be reached, has
answered nothing at all for :data:`UNREACHED_SECONDS` of this host's monotonic clock, and as long has passed since the
stub was first seen dead: the loop ends itself after 15 minutes on its own, and its supervisor kills what is left of
the run 20 seconds later. No shorter wait opens it, and no wall clock is compared on either side. A host that answers
and cannot prove it is asked again every tick, for as long as it takes, and the run says so (:data:`UNPROVEN`). The
card does not wait in silence for that: after :data:`ASK_SECONDS` it is blocked with the question to the operator
(:func:`_ask_operator`), whose ``unblock --start-beside`` starts the next run without the proof.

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
from typing import Any, Callable, Iterator, Optional, TypeVar, cast
from urllib.parse import urlsplit

from hermes_cli.kanban_dispatch_defaults import ADMIT_ANY

READINESS_FILE = "loop-host-readiness.txt"
DOORS_OFF_FILE = "loop-host-doors.off"  # in the same state dir: the "Also answers" lines count for nothing
FLOOR_FILE = "loop-host-commit-floor"   # in the same state dir: one full sha every loop must have (:func:`_readiness`)
ADMIT_FULL_LOOP = "admit_full_loop"  # placement_waits prefix: `kanban admit` of a loop that would run here, during a hold
BOOKED = "loop_host_booked"         # on the run, written right before its stub starts
FALLBACK = "loop_host_fallback"     # on the run instead: a loop on this host after a refusal, with the reason
STAYED = "loop_stayed"              # on every run :func:`asked` for a pool host whose loop is here: reason, detail, hosts
NO_LOOP_HOST = "no_loop_host"       # placement_waits code: the line holds, and no host that runs this card's loop is open
RESOURCES_OFF_FILE = "worker-loop-resources.off"  # in the same state dir; hermes-home's allocator reads it too
OLD_MAX_STUBS = 70                  # the count that file brings back
STUB_GIB = 0.25                     # one stub here: 63 live ones measured 2026-12-27, 0.15 median, 0.22 max
OWED = "loop_host_stop_owed"        # on an ended run: its stub was first seen dead, at this reading of this boot's monotonic clock
STOP_WAIT = "loop_host_stop_unconfirmed"    # respawn-guard reason: a run of the card is not proven dead on its host
UNPROVEN = "loop_host_unproven"     # on an ended run: its host answers, and cannot prove the run dead; why, and what to do
ASK_SECONDS = 3600                  # after the stub was seen dead, when the host still cannot prove it: then the operator is asked
STOP_TRY_SECONDS = 30               # one connection that asks a host to end a run and prove it is given this long
UNREACHED_SECONDS = 16 * 60         # a host that answers nothing for this long, the stub dead as long: its loop has ended itself
STOP_ASKS = 8                       # connections of :func:`settle_stops` open at one time, over every board of this process.
#                                     All may go to one host: a stock sshd (MaxStartups 10:30:100) answered 8 at once every
#                                     time and dropped 1 in 36 of 12, 7 in 48 of 16, 25 in 96 of 32 (measured 2026-12-28)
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
        return _floored(text, read_for[1])
    return _floored(_BEHIND.sub("", text), read_for[1], behind=True) if read_for[1] == previous_commit() else ""


def _floored(table: str, commit: str, behind: bool = False) -> str:
    """``table``, which is about ``commit``, without the hosts whose commit lacks the floor: the one full sha in
    ``state/loop-host-commit-floor`` under the kanban home. A deploy leaves a host on the commit before it for up to
    half an hour, which is too long when the new commit is a security fix (Prism c545afb759f4). The operator sets it
    with ``git -C <runtime tree> rev-parse <fix> > <kanban home>/state/loop-host-commit-floor`` and removes the file to
    unset it. No file is no floor. The hosts a deploy behind go unless their commit is proven to have it, so also for
    a file that cannot be read and a sha this tree does not know; every host goes when ``commit`` is proven not to.
    ``behind``: ``commit`` is itself the one before the running one, so every host of ``table`` is a deploy behind."""
    from hermes_cli.kanban_db import kanban_home
    try:
        floor = (kanban_home() / "state" / FLOOR_FILE).read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return table
    except (OSError, UnicodeDecodeError):
        floor = ""
    line = _BEHIND.search(table)
    if line is not None and _has_commit(line[1], floor) is not True:
        table = _BEHIND.sub("", table)
    has = _has_commit(commit, floor)
    return table if has is True or (has is None and not behind) else ""


_CONTAINS: dict[tuple[str, str], tuple[Optional[bool], float]] = {}    # asked for every card of a tick, about two commits


def _has_commit(commit: str, floor: str) -> Optional[bool]:
    """Whether ``commit`` contains ``floor``; None when this process's tree cannot say (no sha, an unknown one). A
    None is asked again after a minute: git may only have failed this once (Prism a76ad4da8cd9)."""
    known = _CONTAINS.get((commit, floor))
    if known is None or (known[0] is None and time.monotonic() - known[1] >= 60):
        if len(_CONTAINS) >= 8:
            _CONTAINS.clear()
        known = _CONTAINS[commit, floor] = (_contains(commit, floor), time.monotonic())
    return known[0]


def _contains(commit: str, floor: str) -> Optional[bool]:
    from hermes_cli.kanban_loop_stub import ROOT
    if not re.fullmatch(r"[0-9a-f]{40}", floor):
        return None
    if commit == floor:
        return True
    try:
        code = subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", floor, commit],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=30).returncode
    except (OSError, subprocess.TimeoutExpired):
        return None
    return {0: True, 1: False}.get(code)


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
    """What the stub of a loop on ``host`` is told beyond the worker's environment: the commit to run, and that the
    dispatcher that starts it holds the card's next run behind :func:`stop_wait`. A dispatcher that still runs the
    code from before that wait (its process outlives a deploy) does not say so, and the stub then lets the loop end
    with its connection, as it did then."""
    from hermes_cli.kanban_loop_stub import COMMIT_ENV, WAITS_ENV
    return {COMMIT_ENV: commit_on(host.name) or "", WAITS_ENV: "1"}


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
    hosts = green_hosts().union(_HOLDS.findall(_readiness()) if lines else ())
    # A home the board moved to runs no agent loop, also not as a host of its own pool.
    from hermes_cli import kanban_coordinator as kco
    own = kco.own_pool_host() if hosts and kco.guest_home() else ""
    return frozenset(h for h in hosts if h.lower() != own)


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
    """Why the card is no longer asked of its :func:`loop_hosts` alone, or None: ``loop_host_fallback_minutes`` have
    passed since its last refusal and no host has started its loop since. The allocator is then asked for every host the
    card can use, and a pick that refused it or is not ready is a loop on this host. So a wrong :func:`loop_hosts` costs
    minutes. A pick that has not refused it still runs the loop (:func:`stays`)."""
    from hermes_cli.kanban_db_graph import events_of_kind
    from hermes_cli.kanban_loop_stub import STARTED
    said, minutes = _refusals(conn, task_id), _fallback_minutes()
    if not said or time.time() - said[-1].created_at < minutes * 60 or any(
            e.id > said[-1].id for e in events_of_kind(conn, task_id, STARTED, said[-1].created_at)):
        return None
    return f"no host took it within {minutes} min after a refusal by {', '.join(sorted({e.payload['host'] for e in said}))}"


def untaken(conn: sqlite3.Connection, row: Any, route: str, force_host: Optional[str], held: Any, refusal: str) -> str:
    """The wait of a card no pool host gave a place: ``refusal``, the pool's. For an :func:`overdue` card while the
    start line holds (``held``) it is the line's: with no host left to take it, the card is a loop of this host again
    and waits as one, so its wake goes out."""
    return held if held and force_host is None and route == "portable" and overdue(conn, row["id"]) else refusal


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
    """Whether ``assignee`` is a native lane that runs on ``host``, a pool host or a route to one. Not on this
    computer's own pool entry when the board is here by a move: that lane would run on the board's home."""
    from hermes_cli import kanban_coordinator as kco
    from hermes_cli.kanban_native_worker import lane_on_pool
    name = _pool_name(host)
    if name is None or not lane_on_pool(assignee):
        return False
    return not (kco.guest_home() and str(name).lower() == kco.own_pool_host())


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


def _door_hosts(url: Optional[str], unnamed: Optional[frozenset[str]] = None) -> Optional[frozenset[str]]:
    """The pool hosts that serve the provider at ``url``; None is all of them. A loopback one is a relay door each host
    runs itself: green covers the door every green host was asked for, and another door only where it answered. ``unnamed``: the answer
    for a loopback one when the table does not name the door it asked for."""
    if not url:
        return frozenset()
    parts, door = urlsplit(url), _DOOR.search(_readiness())
    if parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return None
    if door is None:
        return unnamed
    if parts.port == int(door[1]):
        return None
    return _also_answers().get(parts.port or 0, frozenset())


def _unreadable(url: str) -> bool:
    """Whether ``url`` is what a provider plugin answers for a lane it has no address for
    (``http://127.0.0.1:1/unrouted-<lane>``, where nothing listens, so that no client falls back to the
    vendor's). It says nothing about a door (t_c448fc53). A reason never quotes the URL: a
    configured one can carry a password, and a reason goes to the model and the board."""
    parts = urlsplit(url)
    return parts.hostname == "127.0.0.1" and parts.port == 1 and parts.path.startswith("/unrouted-")


def loops_on_host(conn: sqlite3.Connection, task: Any, host: Any) -> bool:
    """Whether ``task``, on the route it carries, runs its agent loop on ``host`` (see :func:`wanted`): no reason in
    :func:`stays` keeps it here."""
    return stays(conn, task, host) is None


def stays(conn: sqlite3.Connection, task: Any, host: Any) -> Optional[tuple[str, str]]:
    """Why ``task``'s agent loop runs on this host and not on ``host``, as (code, detail); None when it runs there. A card
    that stays here for its line or the table imports no loop code. A host that refused it is out, also once the card is
    :func:`overdue`: a host that has not refused it still runs its loop then. A delegation unit is a runner of its own,
    never this loop."""
    from hermes_cli.kanban_delegations_board import work_policy
    unit = work_policy(task).unit_runner
    if _lane_there(task.assignee, host):
        return ("delegation", "a delegation unit is no agent loop") if unit else None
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
    if not among(left):
        return "refused", overdue(conn, task.id) or f"refused by {', '.join(sorted(refused))}"
    if unit:
        return "delegation", "a delegation unit is no agent loop"
    if not opted_in(task):
        return "no_stub", "a goal-loop card, or a profile that runs a native lane or does not resolve"
    url = login_url(task)
    if not url:
        return "no_login", "its provider has no login that can be sent to a pool host"
    served = _door_hosts(url)
    if served is None or among(left & served):
        return None
    if _unreadable(url):
        return "no_door", "its provider's door is unreadable: this process has no address for it"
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
    if _unreadable(url):
        return f"the door of its provider {name} is unreadable: this process has no address for it"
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
    the stub's room out: only where the loop runs. So does a home the board moved to: the room is for stubs beside
    loops that run here, and none runs there."""
    from hermes_cli import kanban_db as kb
    if not assignee or not (wanted(row["body"], host) or _lane_there(assignee, host)):
        return False
    if capped and guest_wait("") is None and _default_is_host() and not _stub_fits(conn):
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
    from hermes_cli.kanban_records import count_failure
    from hermes_cli.kanban_loop_stub import REFUSED
    for task in kb.list_tasks(conn, status="running"):
        run_id = task.current_run_id
        if not (task.worker_pid and run_id and str(task.claim_lock).startswith(kb._host_prefix())):
            continue
        refused = kb._latest_event(conn, task.id, REFUSED, run_id)
        if refused is None or kb._recorded_worker_alive(conn, task.id, task.worker_pid, run_id):
            continue
        said = kb._json_dict(refused["payload"])
        count_failure(
            conn, task.id, f"{said.get('host')} refused the worker loop (rc {said.get('rc')}); the next run "
            "leaves that host out. No failure counted.", outcome="reclaimed", infrastructure=True, release_claim=True, end_run=True,
            expected_run_id=run_id)
    _waited_over.clear()
    settle_stops(conn)


def infra_exit(conn: sqlite3.Connection, task_id: str, run_id: Optional[int], pid: int, code: Optional[int]) -> tuple[str, dict]:
    """What the board says of a worker that exited 126 or 127, and what its event carries besides. A stub exits 126
    itself when its loop on a pool host is lost, and has said so on the run: that is no CLI that could not be executed,
    and the end of the run log, all the board had before, shows a reader its first lines, not the last (t_9b53ab91)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_loop_stub import ENDED, LOST
    lost = kb._latest_event(conn, task_id, LOST, run_id) if run_id else None
    if lost is None:
        what, more = "the worker CLI could not be executed", {}
    else:
        said, ended = kb._json_dict(lost["payload"]), kb._latest_event(conn, task_id, ENDED, run_id)
        end = kb._json_dict(ended["payload"]) if ended else {}
        why = said.get("fault") or said.get("why") or (
            f"no connection to it for {end.get('seconds')} s" if end.get("how") == "unreachable"
            else f"its connection ended with rc {said.get('rc')}")
        what, more = f"its worker loop on {said.get('host')} was lost: {why}", {"loop_host_lost": {**said, "reason": why}}
    return f"pid {pid} exited {code} — {what} (infrastructure, not this task); requeued without counting a failure", more


def around_crash_sweep(sweep: _Sweep) -> _Sweep:
    """The crash sweep, between the two looks at stubs: :func:`requeue_refused` before it, and after it
    :func:`settle_stops` once more. A stub the sweep has just found dead left a run on its host: that host is asked
    in this tick, not in the next one, and :func:`stop_wait` takes its answer when the tick comes to the card. Then
    the transcripts that killed runs left on their hosts (``kanban_loop_transcript``)."""
    from hermes_cli.kanban_loop_transcript import bring_home

    @functools.wraps(sweep)
    def swept(conn: sqlite3.Connection, *args: Any, **how: Any) -> list[str]:
        requeue_refused(conn)
        crashed = sweep(conn, *args, **how)
        settle_stops(conn)
        bring_home(conn)
        return crashed
    return cast(_Sweep, swept)


def other_hold(cache: dict) -> Optional[str]:
    """What besides the agent start line closes this host to a new agent loop: an fwa hold or the agent pause (a recording
    is one). ``cache`` is the tick's fwa cache."""
    from hermes_cli import kanban_pause_hold
    return kanban_pause_hold.local_destination_wait(cache)


def guest_wait(what: str) -> Optional[str]:
    """Why ``what`` does not start on this host whatever its load, or None: the board is here by a move
    (``kanban_coordinator.guest_home``), and a home the board moved to runs no agent loop of its own."""
    from hermes_cli.kanban_coordinator import guest_home
    guest = guest_home()
    return f"board_home_not_studio ({what}; {guest})" if guest else None


def local_wait(cache: dict) -> Optional[str]:
    """Why a review run with no pool host of its own does not start this tick: :func:`guest_wait`, else
    :func:`other_hold`. Asked before the review lane leaves budget to such a row, so one that cannot start holds none."""
    return guest_wait("a review run starts on the board's home") or other_hold(cache)


def origin_bound(conn: sqlite3.Connection, row: Any, plan: Any, caps: Any, cache: dict) -> bool:
    """Whether the launch binds this review to its origin host: origins are enforced, and ``origin_route`` does not
    send it on as a start on this host (its origin's workspace is empty). What the launch asks, without its writes: a
    review that will start here is judged by :func:`local_wait` before the reservations, not by its origin's door.
    The fleet pause hold decides first (``cache`` is the tick's): a review it holds or pins stays with its origin and
    ``origin_route`` is not asked about it."""
    from hermes_cli import kanban_continuation, kanban_db_dispatch, kanban_pause_hold
    config = kanban_db_dispatch._root_kanban_cfg()
    if not row["origin_host"] or kanban_continuation.mode(config) != "enforce":
        return False
    held = kanban_pause_hold.enabled() and kanban_pause_hold.decide(row["origin_host"], row["id"], cache, conn=conn)
    if held:
        return True
    return plan is None or kanban_continuation.origin_route(
        conn, row, plan.config, config=config, states=plan.continuation_states, caps=caps, dry_run=True) is not None


def local_full(budget: Optional[int], spawned: int) -> bool:
    """Whether the review loop ends at a row that would start here: this host's allowance for the tick is used. Not
    on a home the board moved to, where the allowance is always 0: there each such row waits with :func:`local_wait`
    and the reviews behind it that go to a pool host still start."""
    from hermes_cli.kanban_coordinator import guest_home
    return budget is not None and spawned >= budget and not guest_home()


def start_hold(manual: bool, studio_loop: bool, cache: dict, *, book: bool = False) -> Optional[str]:
    """Why a start whose loop would run on this host waits, or None. :func:`guest_wait` refuses every one. Every
    :func:`other_hold` refuses a ``manual`` start (``kanban admit``), by name; its ``--studio-loop`` overrides the start
    line's load hold and nothing else. ``book`` counts this start on the line, so that a burst stops inside one tick."""
    from hermes_cli import studio_agent_pause
    other = guest_wait("its agent loop would run here") or (other_hold(cache) if manual else None)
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
            assignee: Optional[str], board: Optional[str], cache: dict, left_out: Callable[[str], str]) -> str:
    """Why each host fit for this card's loop is not asked for it now: the first of :func:`loop_hosts`' reasons. Then the
    hosts the card is limited to that run no loops: they are why none is left (t_f1b1a9c8). ``left_out`` says which line
    of the card leaves a host out."""
    from hermes_cli import kanban_db as kb, kanban_pause_hold
    names = {str(h).lower() for h in (plan.hosts if only is None else only)}
    board = kb._normalize_board_slug(board) or kb.get_current_board()
    refused = refused_by(conn, row["id"])
    checks: tuple[Callable[[str], Any], ...] = (
        lambda n: n in refused and "refused its loop",
        lambda n: n.lower() not in names and left_out(n),
        lambda n: assignee not in plan.hosts[n].profiles and f"does not serve {assignee}",
        lambda n: plan.board_refusal(n, board),
        lambda n: plan.pin_host_refusal(n, skip_admission=True),
        lambda n: kanban_pause_hold.destination_wait(n, cache),
        lambda n: n in silent and "no answer to this tick's probe",
        lambda n: not runs(n) and "its provider's door does not answer there",
    )
    fit = fit_hosts(row["body"])
    said = [f"{n}: {next((why for why in (check(n) for check in checks) if why), 'open')}"
            for n in sorted(fit) if n in plan.hosts]
    if only is not None:
        said += [f"{n}: the card can use it, but it is not ready for worker loops"
                 for n in sorted(plan.hosts) if n.lower() in names and n not in fit]
    return "; ".join(said) or "none of them is a pool host of this board"


def candidate_hosts(only: Any, plan: Any, host_loop: Callable[..., bool], row: Any, *how: Any, route: str,
                    force_host: Optional[str], studio_loop: bool, cache: dict, conn: sqlite3.Connection,
                    board: Optional[str], left_out: Callable[[str], str], first: list) -> Any:
    """The hosts the allocator is asked for: the card's routed hosts ``only`` (None = every pool host), and once one has
    refused its loop, the :func:`loop_hosts` of them until it is :func:`overdue`. The agent start line holds only a
    start whose agent loop would run on this host: while it holds, a card whose loop can go to a pool host is asked of
    the open hosts that run it and of no other, so that a pick is a start and never comes back to the line; with none
    it waits as :class:`NoLoopHost`, and nothing is booked. With the line open: while one of those
    :func:`loop_hosts` has the relay door this card's loop calls, every host that cannot run it is left out; one that
    did not answer this tick's probe does not count (a full one does). For ``kanban admit --host any``, while :func:`start_hold` holds:
    those that ``host_loop`` passes, so that a pick is a start. With none, ``only`` as it was: a loop on this host, which
    a hold refuses with :func:`held_reason`. A pin or an admit to one host is left alone. ``how``: assignee, fallback.
    ``left_out``: why a host is not in ``only``, for the wait. ``first``: filled with the hosts to ask before the rest
    of ``only``, those that run the loop of an :func:`overdue` card."""
    if route != "portable" or force_host not in (None, ADMIT_ANY):
        return only
    fit = fit_hosts(row["body"])
    # No load sample: an answer with a stale pressure reading is also ``reachable: False``, and allocd may still pick it.
    silent = {n for n, d in plan.detail.items() if d.get("reachable") is False and d.get("load1") is None}
    if fit and force_host is None and host_loop(row, route, *how) and start_hold(False, studio_loop, cache) is not None:
        def runs(name: str) -> bool:
            return host_loop(row, plan.hosts[name], *how)
        return [n for n in loop_hosts(conn, row, only, plan, how[0], board, cache) if n not in silent and runs(n)] \
            or NoLoopHost(f"{NO_LOOP_HOST} ({_closed(conn, row, only, plan, silent, runs, how[0], board, cache, left_out)})")
    late = overdue(conn, row["id"])
    if fit and refused_by(conn, row["id"]) and late is None:
        # One that did not answer this tick's probe is no host left (Prism 096d1d43ef3f): the card waited on it alone.
        only = [n for n in loop_hosts(conn, row, only, plan, how[0], board, cache) if n not in silent] or only
    every_door = fit.intersection(*_also_answers().values())
    if fit and not every_door.issuperset(plan.hosts) and host_loop(row, route, *how):
        door = [n for n in loop_hosts(conn, row, only, plan, how[0], board, cache) if n not in silent
                if n in every_door or host_loop(row, plan.hosts[n], *how)]
        # An overdue card is asked of them first and never of them alone (Prism edbae2fa481c, 71ba93a5c46c): only the
        # take knows whether one has room, and with none any routed host takes the work, the loop here.
        if late:
            first.extend(door)
        else:
            only = door or only
    # Also every tick on a home the board moved to: a pick that cannot run the loop starts nothing there, so the
    # allocator is asked only for hosts that can (it would pick the same unready host again each tick).
    if (guest_wait("") if force_host is None else start_hold(True, studio_loop, cache)) is None:
        return only
    names = {str(h).lower() for h in (plan.hosts if only is None else only)}
    return [n for n, host in plan.hosts.items()
            if n.lower() in names and how[0] in host.profiles and host_loop(row, host, *how)] or only


def asked_first(first: list, prefer: Any, any_host: bool) -> dict:
    """``take()``'s words for the hosts asked before the rest: ``first`` of :func:`candidate_hosts`, then the card's
    prose preference ``prefer`` and its wider sets (an emptied one keeps its place). None for ``kanban admit --host any``."""
    tiers = [tuple(first)] * bool(first) + ([] if prefer is None else [tuple(prefer), *prefer.wider])
    return {"prefer": tiers[0], "prefer_wider": tuple(tiers[1:])} if tiers and not any_host else {}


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
_Sweep = TypeVar("_Sweep", bound=Callable[..., list[str]])


@dataclasses.dataclass
class _Ask:
    """What this process knows of asking one run's host: the open connection and when it was made; since when every
    asking has ended without one word from the host (None: the last one brought some, or none has ended yet); how
    often the host had no code generation for the commit it was asked under; and the last thing written on the run
    about a host that answers and cannot prove."""
    proc: Optional[subprocess.Popen] = None
    since: float = 0.0
    silent_since: Optional[float] = None
    absent: int = 0
    told: str = ""


_asking: dict[tuple[str, int], _Ask] = {}       # (board file, run id) -> the asking of its host
_settled_below: dict[str, int] = {}             # board file -> the run id below which every run is settled
_waited_over: list[int] = []                    # this tick's half-second polls of stubs past the ten of any worker


def term_polls(conn: Optional[sqlite3.Connection], run_id: Optional[int]) -> int:
    """Half-second polls a worker gets between SIGTERM and SIGKILL: ten, and for the stub of a loop on a pool host
    enough for that host to end the run and prove it (``kanban_loop_stub.STOP_WAIT_SECONDS``) and two seconds more,
    less what other stubs of this tick have used of those (:func:`term_waits`)."""
    from hermes_cli.kanban_db_graph import run_has_event
    from hermes_cli.kanban_loop_stub import SENT, STOP_WAIT_SECONDS
    stub = conn is not None and run_id is not None and run_has_event(conn, run_id, SENT)
    return 10 + max((STOP_WAIT_SECONDS + 2) * 2 - 10 - len(_waited_over), 0) if stub else 10


def term_waits(conn: Optional[sqlite3.Connection], run_id: Optional[int]) -> Iterator[int]:
    """:func:`term_polls`, one by one. What stubs wait past the ten that every worker gets is one sum for all the
    reclaims between two calls of :func:`requeue_refused`, one a tick: a host that fell silent under many runs held the
    dispatcher for 17 seconds each, and nothing else of the board was started meanwhile. A stub that is killed before
    its host answered costs its card no safety: the next ticks ask that host themselves, without waiting for it."""
    for n in range(term_polls(conn, run_id)):
        if n >= 10:
            _waited_over.append(n)
        yield n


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
    """:data:`STOP_WAIT` while any run of the card may still have a process on a pool host: its start went there, and
    the run has no word that the host proved it dead or stayed unreachable past the loop's own end
    (:func:`settle_stops` and the stub write that). Every run of the card is looked at, not its last: a block or a
    schedule by the operator adds a run row after the one that may live. No time alone opens this. ``now``, the wall
    clock, only tells the card when the wait ends at the earliest for a host that cannot be reached. A proof that has
    come in since this tick asked for it counts here and now (:func:`_proven_since`)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_graph import newest_run_event
    for run in _unsettled(conn, card=task_id):
        dead_for = _stub_dead_for(conn, run)
        if dead_for is not None and _proven_since(conn, run):
            continue
        if detail is not None:
            host, unproven = kb._json_dict(run["payload"]).get("host"), newest_run_event(conn, run["id"], UNPROVEN)
            if unproven:
                latest = f"; it answers and cannot prove it: {unproven.get('said')}. {unproven.get('by_hand')}"
            else:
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


def pool_host_named(name: Any) -> Any:
    """The ``PoolHost`` of that name; None when the pool has none."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    from hermes_cli.kanban_worker_pool import load_pool
    hosts = load_pool(kb.kanban_home() / "fleet", kanban_cfg=_root_kanban_cfg())[0]
    return next((h for h in hosts if h.name == name), None)


def _ask_stop(start: dict, task_id: str) -> Optional[subprocess.Popen]:
    """Open one connection that has the host of ``start`` end that run and prove it; None when it cannot be made."""
    from hermes_cli.kanban_loop_attach import FENCE
    from hermes_cli.kanban_loop_stub import boot_remote, host_ssh_argv
    fence, commit = str(start.get("fence")), str(start.get("commit"))
    host = pool_host_named(start.get("host"))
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


def _answer(proc: subprocess.Popen) -> tuple[Optional[dict], str]:
    """From a connection that asked a host to end a run, once it has ended or was dropped: the host's word (``dead``
    true with the ``proof``, or false), and what the host said instead when it gave none. Both empty: the host said
    nothing at all, the connection never reached it."""
    from hermes_cli.kanban_loop_stub import NO_GENERATION
    assert proc.stdout is not None
    out, rc = proc.stdout.read() or b"", proc.returncode
    for line in reversed(out.splitlines()):
        try:
            said = json.loads(line)
        except ValueError:
            continue
        if isinstance(said, dict) and "dead" in said:
            return said, "" if said["dead"] else "something of the run still lives there after its kill"
    if rc == NO_GENERATION:
        return None, "it has no code generation to check with"
    if rc < 0 and out.strip():          # dropped here after STOP_TRY_SECONDS
        return None, f"it was there and did not finish its check within {STOP_TRY_SECONDS} s"
    if 0 <= rc != 255 or out.strip():   # 255 is ssh's own: no connection, or one that broke
        return None, f"its check ended with exit code {rc} and no word on the run"
    return None, ""


def _drop(proc: Optional[subprocess.Popen]) -> None:
    if proc is not None and proc.poll() is None:
        proc.kill()
        proc.wait()


def _hear(conn: sqlite3.Connection, run: Any, start: dict, state: _Ask) -> Optional[dict]:
    """End the run's open asking and book how it ended (:func:`_heard`); the host's word, if it gave one."""
    from hermes_cli.kanban_loop_stub import NO_GENERATION
    proc, state.proc = state.proc, None
    assert proc is not None, "only an open asking is heard"
    _drop(proc)
    said, why = _answer(proc)
    _heard(conn, run, start, state, since=None if said is not None or why else state.since, why=why,
           absent=proc.returncode == NO_GENERATION)
    return said


def _proven_since(conn: sqlite3.Connection, run: Any) -> bool:
    """Whether the asking :func:`settle_stops` opened for ``run`` has ended since with the host's proof that it is
    dead; the word is then on the run. So the tick that asked starts the card when it comes to it, and not the one
    after: a host answers in seconds, and two ticks of a loaded board were five minutes apart (t_08afc3b5). Nothing
    is waited for here, and an asking that has not ended is left to the next tick. So is a card that is blocked with
    the question about the run: :func:`settle_stops` answers that."""
    from hermes_cli import kanban_db as kb
    key = conn.execute("PRAGMA database_list").fetchone()[2], run["id"]
    state = _asking.get(key)
    if state is None or state.proc is None or state.proc.poll() is None or question_block(conn, run["task_id"], run["id"]):
        return False
    said = _hear(conn, run, kb._json_dict(run["payload"]), state)
    if not (said and said.get("dead")):
        return False
    del _asking[key]
    _settle(conn, run, {"how": "dead", "proof": said.get("proof")})
    return True


def _by_hand(start: dict) -> str:
    """What an operator can do about a run its host answers for and cannot prove dead."""
    return (f"By hand, on {start.get('host')}: list what is left of the run with `grep -lsa "
            f"'HERMES_KANBAN_LOOP_FENCE=.*/{start.get('fence')}' /proc/[0-9]*/environ`, kill those pids, and repair "
            "what the answer names (no code generation: deploy the fleet's current one there). The next tick asks "
            f"again with a new scan and takes its proof; {ASK_SECONDS // 60} minutes after its stub died the card is "
            "blocked with this question, and only your answer to it then starts its next run without a proof")


def _question(run_id: int) -> str:
    """How the reason of the block that asks the operator about the run begins: the block is the record of the question."""
    return f"Run {run_id} of this card is not proven dead on "


def question_block(conn: sqlite3.Connection, task_id: str, run_id: int) -> int:
    """Id of the card's newest block with the question about the run; 0 (no event's id) when it was never asked."""
    from hermes_cli.kanban_db_graph import block_that_says
    return block_that_says(conn, task_id, _question(run_id))[0] or 0


def _ask_operator(conn: sqlite3.Connection, run: Any, start: dict, why: str) -> bool:
    """The host of ``run`` answers and could not prove it dead for :data:`ASK_SECONDS`. Block the card with that
    question as soon as it is waiting for its next run; the pager for such blocks carries it to the card's chat. True
    once the operator has ended THAT block with ``unblock --start-beside`` and this run: only this word starts the next
    run without a proof. A block that ended any other way (a plain unblock, which the gateway, the dashboard and other
    machines make too, or the wake of a card that was scheduled) is no answer, and the question is asked again."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_graph import block_that_says
    from hermes_cli.kanban_records import one_card
    tid = run["task_id"]
    ended = block_that_says(conn, tid, _question(run["id"]))[1]
    if ended is not None and (ended.payload or {}).get("start_beside") == run["id"]:
        return True
    task = kb.get_task(conn, tid)
    if task is not None and task.status in ("ready", "review") and not task.claim_lock:
        with one_card(conn, tid, "unproven stop"):
            kb.block_task(conn, tid, kind="needs_input", loop_breaker=False, reason=(
                f"{_question(run['id'])}{start.get('host')}, so the next run waits.\n"
                f"Need: end what is left of run {run['id']} on {start.get('host')}, or say that the next run may start beside it.\n"
                f"Why: the host answers and cannot prove it: {why}. {_by_hand(start)}.\n"
                f"How to reply: `hermes kanban unblock --start-beside {run['id']} {tid}` starts the next run without the "
                "proof; any other unblock does not, and the question comes back. If the host proves the run dead first, "
                "the card unblocks itself."))
    return False


def _settle(conn: sqlite3.Connection, run: Any, word: dict) -> None:
    """Write ``word`` on the run: its card's next run may start. A card still blocked with the question about this
    run (:func:`_ask_operator`), and by nothing since, is unblocked: it is answered. That goes first: a dispatcher
    that ends between the two finds the run unsettled and does the rest, while the run without its word holds the card.
    Its stub died before it could say whether the transcript came home: it is fetched, which changes nothing if it did."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_graph import newest_run_event
    from hermes_cli.kanban_loop_stub import ENDED, STARTED
    from hermes_cli.kanban_loop_transcript import OWED
    if block := question_block(conn, run["task_id"], run["id"]):
        kb.unblock_task(conn, run["task_id"], expect_block_event=block, comment=(
            "dispatcher", f"Run {run['id']} is over on its host now ({word['how']}): the question above is answered.", None, None))
    started = newest_run_event(conn, run["id"], STARTED)
    with kb.write_txn(conn, allow_nested=True):     # the guard may settle inside a caller's transaction
        if started:
            kb._append_event(conn, run["task_id"], OWED, {k: started[k] for k in ("host", "commit", "transcript")},
                             run_id=run["id"])
        kb._append_event(conn, run["task_id"], ENDED, {**word, "by": "dispatcher"}, run_id=run["id"])


def settle_stops(conn: sqlite3.Connection, ask: Callable[[dict, str], Optional[subprocess.Popen]] = _ask_stop) -> None:
    """For every ended run whose stub is dead and that nothing has said dead: have its host end it and prove it,
    before and after a tick's crash sweep (:func:`around_crash_sweep`), without waiting: a connection is read when the
    tick comes to the run's card (:func:`stop_wait`) or on a later tick; the dispatcher never waits for a host. Each
    asking is a new connection and a new scan there. The run is settled, and its card's next run may start, by one of
    three words written on it. ``dead``, with the host's proof that no process of it is left. Or ``unreachable``: for
    :data:`UNREACHED_SECONDS` of this host's monotonic clock every asking has ended without one word from the host,
    and as long has passed since the stub was first seen dead, by when the loop has ended itself. Or ``operator``:
    the card was blocked with the question, and he let the next run start beside this one (:func:`_ask_operator`).

    No answer is not unreachable. A host that answers and cannot prove the run dead (something of it still lives,
    its check failed or took too long, it has no code generation for the run's commit) is asked again every tick,
    for as long as it takes, and never given up: the run gets an :data:`UNPROVEN` event that says what the host
    answered and what an operator can do, and the card's wait quotes it. A host without the run's code generation is
    asked under this host's own commit next, then the one before it: any generation can make the proof.

    Every unsettled run of the board is looked at, however old; what this process remembers is only the run id
    below which none is left. At most :data:`STOP_ASKS` connections are open at one time: after an hour that lost
    many stubs a tick opens the free ones, for the runs asked longest ago, and the rest wait for a later tick."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_graph import host_runs_settled_below
    from hermes_cli.kanban_loop_stub import ENDED, SENT, previous_commit, runtime_commit
    from hermes_cli.kanban_records import one_card
    board = conn.execute("PRAGMA database_list").fetchone()[2]
    before = {key: _asking.pop(key) for key in [k for k in _asking if k[0] == board]}
    _settled_below[board] = host_runs_settled_below(conn, SENT, ENDED, _settled_below.get(board, 0), int(time.time()))
    idle = []
    for run in _unsettled(conn, since=_settled_below[board]):
        dead_for = _stub_dead_for(conn, run)
        if dead_for is None:
            continue
        state, said, start = before.pop((board, run["id"]), None) or _Ask(), None, kb._json_dict(run["payload"])
        if state.proc is not None and (state.proc.poll() is not None or time.monotonic() - state.since > STOP_TRY_SECONDS):
            said = _hear(conn, run, start, state)
        word = None
        if said is not None and said.get("dead"):
            word = {"how": "dead", "proof": said.get("proof")}
        elif (state.silent_since is not None and dead_for > UNREACHED_SECONDS
              and time.monotonic() - state.silent_since > UNREACHED_SECONDS):
            word = {"how": "unreachable", "seconds": int(dead_for)}
        elif state.told and dead_for > ASK_SECONDS and _ask_operator(conn, run, start, state.told):
            word = {"how": "operator"}
        if word is not None:
            with one_card(conn, run["task_id"], "ended loop"):
                _settle(conn, run, word)
            continue
        if state.proc is None:
            idle.append((run, start, state))
        _asking[board, run["id"]] = state
    for state in before.values():       # its run is settled, or its stub is back
        _drop(state.proc)
    free = max(STOP_ASKS - sum(a.proc is not None for a in _asking.values()), 0)
    for run, start, state in sorted(idle, key=lambda waits: waits[2].since)[:free]:
        if state.absent:                # the host has no generation for the run's commit: under another one
            commits = [c for c in dict.fromkeys((start.get("commit"), runtime_commit(), previous_commit())) if c]
            start = {**start, "commit": commits[state.absent % len(commits)]}
        state.proc, state.since = ask(start, run["task_id"]), time.monotonic()
        if state.proc is None:          # no such pool host any more, or no ssh: it cannot be asked
            _heard(conn, run, start, state, since=state.since)


def _heard(conn: sqlite3.Connection, run: Any, start: dict, state: _Ask, *, since: Optional[float], why: str = "",
           absent: bool = False) -> None:
    """Book how one asking of a run's host ended. ``since``: when it was made, if it brought no word from the host
    at all; a row of those keeps its first. ``why``: what a host that did answer said instead of a proof, written on
    the run each time it changes."""
    from hermes_cli import kanban_db as kb
    state.silent_since = None if since is None else state.silent_since if state.silent_since is not None else since
    state.absent += absent
    if why and why != state.told:
        state.told = why
        with kb.write_txn(conn, allow_nested=True):
            kb._append_event(conn, run["task_id"], UNPROVEN,
                             {"host": start.get("host"), "said": why, "by_hand": _by_hand(start)}, run_id=run["id"])
