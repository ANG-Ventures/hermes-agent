"""Home side of a card-event helper that runs on a pool host: one process per helper, no card of its own.

The gateway starts it (``gateway.kanban_wake_pool``) with the path of a request file, and holds nothing open to it: it
runs in its own session and outlives a gateway restart. It asks the allocator for a host, has the host run one turn
through the worker loop's machinery (``kanban_loop_stub.serve``, ``kanban_loop_attach``) and writes what came of it as
ONE record on the board (``kanban_helper_record``): the final message, or why there is none. It never acts on a card.

It claims nothing. A worker's stub is bound to a claimed run; this one is bound to a wake event, whose claim the gateway
holds already, so :class:`HelperStub` leaves out the owner grant, the heartbeat, the run's events and its exit receipt.
The host's name for the run (:meth:`HelperStub.named`) is made from the event and has no run number: a start ends every
older numbered run of the same board and card on its host, and that would be the card's own worker.

Right after a deploy the pool hosts are on two commits, the new one and the one before it, and a helper may use either
(:func:`builds`). Both ends of a run are one commit, so when the allocator picks a host on the other one this process
starts itself again at that commit (:class:`_OtherCommit`), once: same pid, same lock, and the same lease, which the
allocator hands back to the job that holds it. Its id is in ``<id>.at`` meanwhile: whoever finds it there and no run
gives it back.

The request file's directory holds, per helper: ``<id>.json`` (the request, mode 600: it holds the verdict nonce),
``<id>.lock`` (held by this process for as long as it lives, so "is it still there" needs no pid), ``<id>.at`` (host,
commit, fence, lease and start, once there is one: what :func:`clean` ends when this process was killed) and ``<id>.log``.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import random
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable, Optional

from hermes_cli import kanban_loop_stub as loop
from hermes_cli.kanban_helper_record import TOOLS, ask
from utils import atomic_json_write

logger = logging.getLogger(__name__)
LIMIT_SECONDS = 600         # from the lease on: then the helper is ended, whatever it does
HOST_SECONDS = 60           # for a host to be found
LEASE_SPARE = 120           # the lease outlives the limit by this: the end itself, and a home side that was killed
FOOTPRINT = {"ram_gb": 1.0, "threads": 1.0, "scratch_gb": 1.0, "gpu_mb": 0.0}
JOB_CLASS = "kanban-helper"
RECORD_TRIES = 8            # writes of the record, 2 to 16 s apart, while the board is busy or away
LOG_NAME = "kanban-helpers.log"
#: No helper runs at a commit without this one: a helper's credential limits, its config's too (hermes-agent 3031 and 3054).
LIMITS_COMMIT = "91bfb4d99202c43bfda52e78a6ecbf2a64742b5e"


class NoHelper(Exception):
    """No answer, and why: the words the chat is given."""


class _Over(Exception):
    """The time limit, or a signal, ended the run."""


class _OtherCommit(Exception):
    """The host this helper got runs ``commit``, not this process's: start again there. The lease is held, and on disk."""

    def __init__(self, commit: str):
        super().__init__(commit)
        self.commit = commit


def line(home: Path, what: str, **fields: Any) -> None:
    """One line of the helpers' log. One write to an appended file: lines of two processes never mix."""
    said = " ".join(f"{k}={v}" for k, v in fields.items())
    with contextlib.suppress(OSError):
        (home / "logs").mkdir(parents=True, exist_ok=True)
        with open(home / "logs" / LOG_NAME, "a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} helper {what} {said}\n")


def end_line(home: Path, req: dict, record: dict) -> None:
    """The one line at a helper's end, from its own process, or from the gateway for one that was killed."""
    def each(seconds: str, calls: str) -> str:
        n = record.get(calls) or 0
        return f"{(record.get(seconds) or 0) / n:.1f}" if n else "-"
    unsaid = "?" if record.get("started_at") else 0         # it ran, and nobody knows what it did
    waited = {"waited_on": json.dumps(record["waited_on"])} if record.get("waited_on") else {}
    line(home, "end", event=req["event_id"], card=req["task_id"], delegation=req["delegation_id"],
         host=record.get("host") or "-", model_calls=record.get("model_calls", unsaid),
         s_per_model_call=each("model_s", "model_calls"), tool_calls=record.get("tool_calls", unsaid),
         s_per_tool_call=each("tool_s", "tool_calls"), ran_s=record.get("ran_s", "-"), **waited,
         reason=json.dumps("answered" if record.get("ok") else record.get("why") or "?"))


def _done(did: Any) -> dict:
    """What a run that gave no answer had done, for its record, from its host's word (``kanban_loop_attach.did``). The
    helper's shell can write in that file, so: numbers, and short texts of one line."""
    if not isinstance(did, dict):
        return {}
    done: dict[str, Any] = {k: did[k] for k in ("model_calls", "model_s", "tool_calls", "tool_s")
                            if type(did.get(k)) in (int, float) and 0 <= did[k] < 1e9}
    if isinstance(did.get("routes"), list):
        done["routes"] = [str(route)[:200] for route in did["routes"][:20]]
    return done | {"waited_on": " ".join(str(did.get("waited_on") or "?").split())[:200]}


class HelperStub(loop.Stub):
    def __init__(self, commit: str, req: dict):
        self.req = req
        super().__init__(commit, req["task_id"])
        self.card: Optional[dict] = None
        self.said: Optional[dict] = None
        self.hello_at: Optional[float] = None
        self.side = lambda **_more: None        # keeps what a killed home side must leave behind
        self.limit = False

    def named(self) -> str:
        key = f"helper:{os.uname().nodename}:{self.req['board']}:{self.req['delegation_id']}"
        return f"{hashlib.sha256(key.encode()).hexdigest()[:12]}-{self.req['task_id']}-pid{self.req['event_id'] % 10 ** 10}"

    def die(self, signum: int) -> None:
        raise _Over("its 10 minutes were over" if self.limit else f"it was ended by signal {signum}")

    def _event(self, kind: str, **payload: Any) -> None:
        loop._log(f"{kind} {json.dumps(payload, default=str)}")     # the card gets the record, not the run's steps

    def on_hello(self, msg: dict) -> None:
        if not self.started:
            self.started, self.hello_at = True, time.time()
            self.side(started_at=self.hello_at)
            line(Path(self.req["home"]), "start", event=self.req["event_id"], card=self.req["task_id"],
                 delegation=self.req["delegation_id"], host=self.host,
                 s_to_start=round(self.hello_at - self.req["event_at"], 1))

    def on_card(self, _msg: dict) -> dict:
        """The card's state, then its text as a worker sees it: in that order (``kanban_helper_record``). A card that
        could not be read has no ``text`` but a ``why``: the helper then ends without a model call and without an answer."""
        self.card = ask("state", self.req["board"], task_id=self.task)
        if not self.card["status"]:
            return {**self.card, "text": "", "why": "the card is gone"}
        shown = json.loads(self.on_tool({"name": "kanban_show", "args": {}}))
        text = str(shown.get("worker_context") or "")
        if shown.get("error") or not text or text.startswith("worker context unavailable"):
            why = " ".join(str(shown.get("error") or text or "it came back empty").split())
            return {**self.card, "text": "", "why": f"the card could not be read: {why[:200]}"}
        return {**self.card, "text": text}

    def on_tool(self, msg: dict) -> str:
        """:data:`TOOLS`, behind the gate of this side. Every other board tool is refused HERE, whatever the helper's
        own list says; the board argument is always the event's."""
        from tools.registry import tool_error
        if msg.get("name") not in TOOLS:
            return tool_error(f"{msg.get('name')} refused: a card-event helper only reads the board")
        args = {"task_id": self.task, **dict(msg.get("args") or {}), "board": self.req["board"] or "default"}
        if msg["name"] == "kanban_attachment_read":
            args["task_id"] = self.task         # a file of another card is then refused, as for a worker
        return super().on_tool({"name": msg["name"], "args": args, "session": msg.get("session")})

    def on_tick(self, msg: dict) -> list[str]:
        return []

    def on_answer(self, msg: dict) -> None:
        self.said = msg
        self.code, self.code_at = 0, time.monotonic()

    def _nothing(self, _msg: dict) -> None:
        return None

    on_exit = on_refusal = on_absent = on_budget = _nothing     # type: ignore[assignment]

    def ended(self, rc: int, **_output: Any) -> int:
        if not self.started and 0 <= rc != 255:
            raise NoHelper(f"{self.host} refused the run (rc {rc})")
        raise NoHelper(f"the run on {self.host} was lost" + (f": {self.why or self.fault}" if self.why or self.fault else ""))


def _task(req: dict, route: dict) -> Any:
    return SimpleNamespace(id=req["task_id"], assignee=req["profile"], model_override=route["model"],
                           provider_override=route["provider"], goal_mode=False)


def builds(own: str = "") -> dict[str, str]:
    """Each green pool host a helper may run on, and the commit its loop runs: the newest deployed here or, right after
    a deploy, the one before it. A commit not proven to have :data:`LIMITS_COMMIT` is left out; ``own``, the one this
    process was started at, was asked about by the gateway."""
    from hermes_cli import kanban_loop_host as klh
    found = {h: klh.commit_on(h) for h in klh.green_hosts()}
    return {h: c for h, c in found.items() if c and (c == own or klh._has_commit(c, LIMITS_COMMIT))}


def _counts(commits: Iterable[str]) -> str:
    """``10 on c813d0d97ba5, 1 on c41a835c3a27``"""
    return ", ".join(f"{n} on {commit[:12]}" for commit, n in Counter(commits).most_common()) or "none"


def _rebuilt(req: dict, logins: dict[int, loop.Login]) -> dict[int, loop.Login]:
    """Of these lanes, by their place in the request, those a helper that is sent all of them can make the address and
    headers of: the host has nothing else to make them from. Asked again without one that cannot, whose variables are
    then not sent either."""
    while logins:
        env = {name: value for login in logins.values() for name, value in login.env.items()}
        with loop.sent_home(req["profile"], logins.values()) as sent:
            there = {n: loop.lane_login(_task(req, req["routes"][n]), (sent, env)) for n in logins}
        good = {n: login for n, login in logins.items()
                if (got := there[n]) and (got.url, got.headers) == (login.url, login.headers)}
        if len(good) == len(logins):
            break
        logins = good
    return logins


def lanes(req: dict, commit: str) -> tuple[list[dict], list[Any], dict[str, str]]:
    """The routes of the request a pool host can log in to, the active hosts of :func:`builds` that serve the first of
    them, and the commit each host was chosen with. All from what the worker loops' own placement reads."""
    from hermes_cli import kanban_db as kb, kanban_loop_host as klh
    from hermes_cli.kanban_db_dispatch import _root_kanban_cfg
    from hermes_cli.kanban_worker_pool import load_pool
    green = builds(commit)
    hosts = [h for h in load_pool(kb.kanban_home() / "fleet", kanban_cfg=_root_kanban_cfg())[0]
             if h.name in green and h.state == "active" and req["profile"] in h.profiles]
    if not hosts:
        raise NoHelper(f"no active pool host for {req['profile']} (ready hosts: {_counts(green.values())})")
    logins = {n: login for n, route in enumerate(req["routes"]) if (login := loop.lane_login(_task(req, route)))}
    doors = {n: klh._door_hosts(login.url) for n, login in logins.items()}
    made: dict[tuple[int, ...], dict[int, loop.Login]] = {}       # the lanes that open on a host -> those it can make
    on = {h.name: tuple(n for n, serves in doors.items() if serves is None or h.name in serves) for h in hosts}
    for opens in on.values():
        if opens not in made:
            made[opens] = _rebuilt(req, {n: logins[n] for n in opens})
    routes = []
    for n, route in enumerate(req["routes"]):
        here = [name for name, opens in on.items() if n in made[opens]]
        refused = [name for name, opens in on.items() if n in opens and n not in made[opens]]
        if refused:
            line(Path(req["home"]), "route refused", event=req["event_id"], card=req["task_id"], provider=route["provider"],
                 hosts=",".join(refused),
                 reason=json.dumps("a pool host cannot make its address or headers from what a helper is sent"))
        if here:
            routes.append({**route, "hosts": here})
    if not routes:
        raise NoHelper("no pool host can log in to any of the helper's model lanes")
    return routes, [h for h in hosts if h.name in routes[0]["hosts"]], green


def lease(req: dict, hosts: list[Any], asked: str) -> tuple[Any, str]:
    """``(host, reservation id)`` from the allocator: consumer ``kanban``, the class of its own, one lease that is
    never renewed. Asked again until :data:`HOST_SECONDS` are over; ``asked``, for the refusal, is how many of the hosts
    have which commit."""
    from hermes_cli import kanban_db as kb, kanban_headroom as kh
    from hermes_cli.fleet_placement import alloc_client
    table = kh.load_table(kb.kanban_home())
    names = [h.name for h in hosts]
    until, last = time.monotonic() + HOST_SECONDS, "refused"
    job = f"helper:{req['delegation_id']}"      # one id for every try: a booking whose answer was lost is handed back
    while True:
        try:
            got = alloc_client.admit(kh.CONSUMER, job_id=job, ttl_s=LIMIT_SECONDS + LEASE_SPARE, footprint=FOOTPRINT,
                                     job={"job_class": JOB_CLASS},
                                     candidates=[(table.resolve(n) or n) if table else n for n in names])
        except Exception as exc:  # health: allow BLE001 -- the allocator's final no, or a fault of the asking
            raise NoHelper(f"the allocator refused ({type(exc).__name__}: {str(exc)[:160]})") from exc
        if got.host and got.reservation_id:
            key = kh.pool_key(table, names, got.host) if table else got.host
            host = next((h for h in hosts if h.name == key), None)
            if host is not None:
                return host, got.reservation_id
            _release(got.reservation_id)
            raise NoHelper(f"the allocator picked {got.host}, which cannot run it")
        last = got.reason or last
        pause = random.uniform(2.0, 5.0)
        if time.monotonic() + pause > until:
            raise NoHelper(f"no host was free within {HOST_SECONDS} s ({str(last)[:160]}; hosts asked: {asked})")
        time.sleep(pause)


def _release(rid: str) -> None:
    from hermes_cli import kanban_headroom as kh
    for pause in (1, 3, 0):
        try:
            kh.release_alloc(rid, strict=True)
            return
        except Exception as exc:  # health: allow BLE001 -- not run: asked again, then its time ends it
            loop._log(f"release of {rid} not run: {exc}")
            time.sleep(pause)


def _start(req: dict, stub: HelperStub, routes: list[dict], home: Path) -> dict:
    """The start line's content: the worker loop's, with the helper's route and chain in place of the profile's, and of
    the profile's ``.env`` only what logs in to those: a helper reads text people outside the fleet wrote. Its config
    holds no other credential either and no MCP server (its tools are the host's and three board reads), and it has no
    memory store."""
    from agent.redact_home_files import masks_for_loop
    from hermes_cli.kanban_provider_health import _usage_registry_path
    from hermes_cli.model_registry import model_meta_view, plugin_views_to_send, slot_view
    from hermes_constants import hermes_home_key
    own = {"HERMES_PROFILE": req["profile"], "HERMES_SESSION_SOURCE": "kanban", "HERMES_GATEWAY_INSTALL_DISABLED": "1",
           "GH_CALLER": f"card:{req['task_id']}:helper"}
    first, *rest = routes
    rest = [r for r in rest if stub.host in r["hosts"]]
    over = {"fallback_providers": [{"provider": r["provider"], "model": r["model"]} for r in rest], "fallback_model": None,
            "memory": {"provider": "", "memory_enabled": False, "user_profile_enabled": False},    # no key for its store is sent
            "mcp_servers": {}, "dashboard": {}}     # servers and a login page it does not run, with their credentials
    logins = [login for route in (first, *rest) if (login := loop.lane_login(_task(req, route)))]
    secrets = {name: value for login in logins for name, value in login.env.items()}
    registry = _usage_registry_path()
    return {"commit": stub.commit, "task": req["task_id"], "env": secrets | own,
            "secret_names": sorted(secrets.keys() - own.keys()), "masks": masks_for_loop(hermes_home_key(home)),
            "profile": req["profile"], "home": base64.b64encode(loop.home_tar(home, over, logins)).decode(),
            "slots": slot_view(), "meta": model_meta_view(), "plugin_views": plugin_views_to_send(),
            "registry": registry.read_text(encoding="utf-8-sig") if registry.is_file() else "",
            "helper": {"goal": req["goal"], "model": first["model"], "provider": first["provider"],
                       "effort": req.get("effort"), "seconds": LIMIT_SECONDS}}


def connection(commit: str, task_id: str, reservation: str) -> subprocess.Popen:
    """One connection to the placed host, under its lease; its far end is the worker loop's attach."""
    from terminal_backends.local import build_subprocess_env
    # The ssh client, as the worker loop starts it: this process's own environment, and the lease.
    env = build_subprocess_env(inherit_profile_home=False, scrub_secrets=False, extra={"ALLOC_RESERVATION": reservation})
    # detached-spawn: ok — as the worker loop's: ssh must live long enough past a SIGTERM to carry the stop to the host
    return subprocess.Popen(loop.ssh_argv(commit, task_id), stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, start_new_session=True)


def _run(req: dict, commit: str, at: Path) -> dict:
    """The helper from the allocator to its answer. Every way out gives the lease back, but for :class:`_OtherCommit`,
    which leaves it in ``at`` for the process that takes this one's place, and a way out before the allocator answered:
    :func:`main` then gives back what is there."""
    from hermes_cli.kanban_worker_hosts import apply_placement
    home = Path(os.environ["HERMES_HOME"])
    again = at.exists()         # this process was started again already
    routes, hosts, on = lanes(req, commit)
    host, rid = lease(req, hosts, _counts(on[h.name] for h in hosts))
    began, timer, held = time.monotonic(), None, False

    def ended(**more: Any) -> dict:
        return {"host": host.name, "ran_s": round(time.monotonic() - began, 1), "started_at": stub.hello_at, **more}

    def side(**more: Any) -> None:
        left.update(more)
        atomic_json_write(at, left)
    left = {"host": host.name, "commit": commit, "rid": rid}
    try:
        if on[host.name] != commit and again:
            raise NoHelper(f"{host.name} changed its build while the helper was started there")
        side()
        if on[host.name] != commit:
            held = True
            raise _OtherCommit(on[host.name])
        apply_placement(os.environ, host, str(home))       # type: ignore[arg-type]
        stub = HelperStub(commit, req)
        stub.side = side
        side(fence=stub.fence)

        def over() -> None:
            stub.limit = True
            os.kill(os.getpid(), signal.SIGTERM)  # windows-footgun: ok — a board host with pool hosts is POSIX
        timer = threading.Timer(LIMIT_SECONDS, over)
        timer.daemon = True
        timer.start()
        try:
            loop.serve(lambda: connection(commit, req["task_id"], rid), _start(req, stub, routes, home), stub)
        except (_Over, NoHelper) as exc:
            if stub.said is None:       # an answer that arrived stands, whatever ended the run after it
                return ended(ok=False, why=str(exc), **_done(stub.did))
        said, card = stub.said or {}, stub.card or {}
        times = {k: said.get(k) for k in ("model_calls", "model_s", "tool_calls", "tool_s", "routes")}
        final = str(said.get("final") or "")
        if not final.strip():
            return ended(ok=False, why=str(said.get("error") or "its final message was empty"), **times)
        return ended(ok=True, final=final, **times, **{k: card.get(k) for k in ("as_of", "status", "pr", "head")})
    finally:
        if timer is not None:
            timer.cancel()
        if not held:
            _release(rid)
            at.unlink(missing_ok=True)


def record(req: dict, result: dict) -> bool:
    """Write the one record; asked again while the board is busy or away. False: the event has one already."""
    result = {**result, "delegation_id": req["delegation_id"]}
    for n in range(RECORD_TRIES):
        try:
            return bool(ask("write", req["board"], task_id=req["task_id"], event_id=req["event_id"], record=result))
        except Exception as exc:  # health: allow BLE001 -- a busy or moving board: again, then the gateway says it is lost
            loop._log(f"record not written (try {n + 1}): {type(exc).__name__}: {exc}")
            time.sleep(min(2 ** (n + 1), 16))
    return False


def clean(side: dict, task_id: str) -> None:
    """End what a killed home side left: its run on the host, then its lease. A host that cannot be asked ends the run
    itself at the time limit, and the lease lapses by then."""
    from hermes_cli import kanban_loop_host as klh
    if side.get("fence"):
        proc = klh._ask_stop(side, task_id)
        if proc is None:
            return                  # nobody was asked, so it may run there: the lease stays until its time is over
        try:
            proc.wait(klh.STOP_TRY_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        word, _said = klh._answer(proc)
        if not (word or {}).get("dead"):
            return                  # as above
    if side.get("rid"):
        _release(side["rid"])


def _signalled(signum: int, _frame: Any) -> None:
    raise _Over(f"it was ended by signal {signum}")


def main() -> int:
    """``argv``: the checkout, the commit every import comes from, and the request file. This process holds
    ``<id>.lock`` for as long as it lives: it inherited the descriptor."""
    commit, path = sys.argv[2], Path(sys.argv[3])
    at = path.with_suffix(".at")
    req = json.loads(path.read_text(encoding="utf-8-sig"))
    started_with = dict(os.environ)     # before the profile's secrets are loaded into it
    signal.signal(signal.SIGTERM, _signalled)
    from hermes_cli.config import load_config_readonly
    from hermes_cli.env_loader import load_hermes_dotenv
    from hermes_cli.process_env_files import apply_process_env_files
    load_hermes_dotenv(hermes_home=Path(os.environ["HERMES_HOME"]))
    apply_process_env_files(load_config_readonly())
    try:
        try:
            result = _run(req, commit, at)
        except _OtherCommit as other:
            loop._log(f"its host runs {other.commit[:12]}, not {commit[:12]}: started again there")
            os.execve(sys.orig_argv[0], [*sys.orig_argv[:-2], other.commit, str(path)], started_with)
    except (_Over, NoHelper) as exc:
        result = {"ok": False, "why": str(exc)}
    except Exception as exc:  # health: allow BLE001 -- any fault here is one event with no helper, said to the chat
        logger.exception("helper failed")
        result = {"ok": False, "why": f"{type(exc).__name__}: {str(exc)[:200]}"}
    signal.signal(signal.SIGTERM, signal.SIG_IGN)       # what is left is the lease and the record
    if at.exists():             # held for a start at the other build that never got as far as a run
        _release(json.loads(at.read_text(encoding="utf-8-sig"))["rid"])
        at.unlink()
    record(req, result)
    end_line(Path(req["home"]), req, result)
    return 0
