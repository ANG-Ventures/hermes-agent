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
that exemption ends at ``kanban.worker_loop_max_stubs`` running stubs of the board: past it a start asks the line like
any other. The stub is still what starts, never a full loop in its place. An operator's ``kanban admit`` is not counted
against that number, and while the line holds it starts host loops only (:func:`held_reason`, t_80e24f69).

A native lane with ``foreign_lane.pool_host: true`` (cc-worker, t_2bdd2c0b) has no agent loop here either: its lane
runs on whatever pool host its card is placed on, from that host's skills mirror. So it is a host loop on every pool
host, whatever the card's line, the switch and the readiness table say, and counts as one stub.
"""

from __future__ import annotations

import copy
import re
import sqlite3
import time
from types import SimpleNamespace
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from hermes_cli.kanban_dispatch_defaults import ADMIT_ANY

READINESS_FILE = "loop-host-readiness.txt"
DOORS_OFF_FILE = "loop-host-doors.off"  # in the same state dir: the "Also answers" lines count for nothing
ADMIT_FULL_LOOP = "admit_full_loop"  # placement_waits prefix: `kanban admit` of a loop that would run here, during a hold
BOOKED = "loop_host_booked"         # on the run, written right before its stub starts
FALLBACK = "loop_host_fallback"     # on the run instead: a loop on this host after a refusal, with the reason
STAYED = "loop_stayed"              # on every run :func:`asked` for a pool host whose loop is here: reason, detail, hosts
MAX_STUBS_DEFAULT = 40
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


def _max_stubs() -> int:
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    value = _root_kanban_cfg().get("worker_loop_max_stubs")
    return value if type(value) is int and value >= 0 else MAX_STUBS_DEFAULT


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
    """For the wake: whether a host this tick's final route gives ``task`` is one of its loop hosts, and its pin."""
    from hermes_cli import kanban_capability_exclude
    from hermes_cli.kanban_db_dispatch import _portable_only, _root_kanban_cfg
    row = next((r for r in rows if r["id"] == task.id), None)
    route, pin = routes.get(task.id, ("local", None))
    if row is None or plan is None or route not in ("pin", "origin", "portable"):
        return False, None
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
    return f"its provider {effective_provider(task)} has no {'door on' if url else 'login that can be sent to'} any pool host"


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
    """Whether this card's start skips the agent start line: a host loop, up to the stub cap once the switch is on. It
    is judged as it will spawn: for ``assignee``, on its lane's route or the tick's ``fallback`` from a capped pool.
    Before the tick has looked for one, ``ask`` does (``(deferred, fallback)``; it probes, so only for a card that gets
    this far). A deferred card is judged on its own route: its turn says why it waits. ``capped=False`` (admit) leaves
    the stub cap out: only where the loop runs."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_graph import running_host_loops
    if not assignee or not (wanted(row["body"], host) or _lane_there(assignee, host)):
        return False
    if capped and _default_is_host() and running_host_loops(conn) >= _max_stubs():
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
    the stub's exit code as ``infra_unavailable``."""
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


def origin_review_wait(closed: Optional[str], row: Any, cache: dict, host_loop: Callable[..., bool]) -> Optional[str]:
    """Why a review bound to its origin host holds no budget this tick, or None. ``closed`` (its origin takes no new
    work) counts only when it could not start here either. On a home the board moved to, one whose loop would run
    here (``loop: studio``, or no line and the switch off) starts nowhere: it waits like a review without an origin."""
    if closed is not None and local_wait(cache) is not None:
        return closed
    return off_origin_wait(row, row["origin_host"], host_loop)


def off_origin_wait(row: Any, origin: str, host_loop: Callable[..., bool]) -> Optional[str]:
    """Why a review bound to ``origin`` (its origin host, or a resume pin) starts nowhere on a home the board moved
    to, or None: ``origin`` does not run its loop, so it would run here. ``host_loop`` is the dispatcher's own
    :func:`passes_start_line`, asked of that host as the launch asks it: a review holds budget only where it starts."""
    if guest_wait("") is None or host_loop(row, SimpleNamespace(name=origin), row["assignee"]):
        return None
    return guest_wait("its agent loop would run here")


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


def candidate_hosts(only: Any, plan: Any, host_loop: Callable[..., bool], row: Any, *how: Any, route: str,
                    force_host: Optional[str], studio_loop: bool, cache: dict, conn: sqlite3.Connection,
                    board: Optional[str]) -> Any:
    """The hosts the allocator is asked for: the card's routed hosts ``only`` (None = every pool host), and once one has
    refused its loop, the :func:`loop_hosts` of them until it is :func:`overdue`. While one of those
    :func:`loop_hosts` has the relay door this card's loop calls, every host that cannot run it is left out; one that
    did not answer this tick's probe does not count (a full one does). For ``kanban admit --host any``, while :func:`start_hold` holds:
    those that ``host_loop`` passes, so that a pick is a start. With none, ``only`` as it was: a loop on this host, which
    a hold refuses with :func:`held_reason`. A pin or an admit to one host is left alone. ``how``: assignee, fallback."""
    if route != "portable" or force_host not in (None, ADMIT_ANY):
        return only
    fit = fit_hosts(row["body"])
    if fit and refused_by(conn, row["id"]) and overdue(conn, row["id"]) is None:
        only = loop_hosts(conn, row, only, plan, how[0], board, cache) or only
    every_door = fit.intersection(*_also_answers().values())
    if fit and not every_door.issuperset(plan.hosts) and host_loop(row, route, *how):
        # No load sample: an answer with a stale pressure reading is also ``reachable: False``, and allocd may still pick it.
        silent = {n for n, d in plan.detail.items() if d.get("reachable") is False and d.get("load1") is None}
        only = [n for n in loop_hosts(conn, row, only, plan, how[0], board, cache) if n not in silent
                if n in every_door or host_loop(row, plan.hosts[n], *how)] or only
    # Also every tick on a home the board moved to: a pick that cannot run the loop starts nothing there, so the
    # allocator is asked only for hosts that can (it would pick the same unready host again each tick).
    if (guest_wait("") if force_host is None else start_hold(True, studio_loop, cache)) is None:
        return only
    names = {str(h).lower() for h in (plan.hosts if only is None else only)}
    return [n for n, host in plan.hosts.items()
            if n.lower() in names and how[0] in host.profiles and host_loop(row, host, *how)] or only


def held_reason(held: str, host_loop: Callable[..., bool], plan: Any, row: Any, *how: Any,
                force_host: Optional[str], cache: dict) -> str:
    """Why this card did not start: this host holds (``held``) and its loop would run on this host. ``kanban admit``
    (``force_host``) also hears what would start it. ``host_loop`` is the dispatcher's own :func:`passes_start_line`."""
    if force_host is None:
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
