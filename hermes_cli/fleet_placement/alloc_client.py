# SCHEDULE: manual   (a library consumers import; never scheduled; card t_552773f1)
"""alloc_client -- the thin library every work generator calls to get a host (Router Core Card A, t_552773f1).

    import alloc_client as ac
    r = ac.admit("kanban", job_id="t_1234", ttl_s=1800)          # AdmitResult
    if r.host: spawn on r.host, then ac.release(r.reservation_id, consumer="kanban") when the job ends
               (ac.renew(r.reservation_id, ttl_s=1800, consumer="kanban") while it runs)
    else:      r.reason says why; the caller queues (a refusal is final, it never spills)

ONE scorer, ONE ledger. allocd (scripts/allocd.py) is a process on the Studio that runs ``placement.admit`` -- the merged
scorer (headroom gate -> the default_first host -> overrides) with its reserve-at-dispatch ledger
(var/placement/headroom-reservations.json + admissions.jsonl) -- for every generator, so the kanban dispatcher, ci-placement,
the Prism pool and test-gate share one reservation ledger instead of one each. allocd adds no second accounting: its
answer IS ``placement.admit``'s answer on the same files, with the P0 reserve held back for non-P0 classes.

ONE writer (FAB-A1b, t_8420afe7): this client never writes the ledger. Before it, an unreachable allocd made a
client on allocd's own host run the scorer in-process and book, renew and release in the ledger FILE; once the
allocator can be another host (the fabric role), those rows land in a file nobody reads. That fallback is deleted.
An allocd restart therefore PAUSES starts on its own host for the seconds it takes, as it always did for every other
host; it is no longer booked around.

When allocd gives no answer (the card's contract):
  * allocd UNREACHABLE (connection refused, 5xx, 503 router-off, a garbled reply, or a request timeout whose /health
    probe also fails) is a LIVENESS fault, on every host: the client logs ``allocd_unreachable_remote`` to
    var/placement/events.jsonl and answers "wait": admit -> no host, reason ``allocd_unreachable_remote`` (the answer
    a host other than allocd's always got; every consumer already reads it as "ask again", so the name stays);
    release / renew -> False, or ``Unreachable`` with ``strict=True``. Nothing is written. "Unseen != lost": a
    request allocd never answered is not a refusal, and the caller re-asks with the same ``job_id``: if allocd booked
    it before its reply was lost, allocd's reuse_job hands that row back (zero double admits).
  * allocd SLOW is not allocd down (t_0c2a33a5): a request TIMEOUT is followed by one cheap GET /health
    (HEALTH_PROBE_S, inside the same budget). When it answers ok:true, allocd is alive and queued on STATE.lock under
    load: the client logs ``allocd_slow`` and answers deferred (admit -> reason ``allocd_slow``; release/renew -> False,
    renew(strict=True) raises Unreachable).
    /health answers off STATE.lock, so ok:true proves the process, not progress (Prism 13942ef9c2c7): its monotonic
    ``admits``+``refusals`` are memoed across processes in var/placement/alloc-client-slow.json; the same pid with
    those counters frozen for > WEDGE_S is WEDGED -> ``allocd_wedged`` + the unreachable answer. Any answered
    request clears the memo.
  * a STALE or absent pressure vector stays CLOSED (fail-CLOSED) in allocd, the one scorer over
    var/fleet-pressure.json (refreshed by the host push path, t_ddd33238).
  * a 409 from allocd is the scorer's refusal: final for this tick.
  * a 400/401/403/404/422 (any 4xx but 408/409/410/429) is TERMINAL: ``Refused`` is raised. A token file that
    exists but is empty or unreadable is the same (fail-CLOSED); only a MISSING file means "no auth".
  * the whole call fits in FALLBACK_BUDGET_S (the name is kept for the consumers that read it): the request deadline
    plus the /health probe.

Transport (Ace Q3): allocd listens on 127.0.0.1 only; a Linux consumer reaches it through the control plane's existing
ssh mux (``ssh -O forward -L 18850:127.0.0.1:18850 <studio>``), never a LAN listener. ``ALLOCD_URL`` overrides the URL.
Auth: when var/alloc/tokens/<consumer> exists the client sends it as a bearer token (allocd then requires it). A
consumer that has ever had a token (``allocd.py --mint`` writes var/alloc/protected/<consumer> first; a client that
reads a token writes it too) is PROTECTED: from then on a MISSING token file is refused like an empty one (review
r3). The token is resolved FIRST, before the router-off shortcut, so an empty/unreadable token file is refused
even with allocd off. release/renew take ``consumer`` as a REQUIRED argument and send the token of the reservation's
OWNER (known from this process's admit, or the local ledger row); a consumer that is not the owner is refused
client-side, and an owner unknown here is checked by allocd against the ledger row (403 -> Refused).

Stdlib only; python3.9+.
"""
from __future__ import annotations

import dataclasses
import http.client
import json
import math
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Mapping, Optional

if not __package__:                      # hermes-home scripts/lib: siblings are top-level modules
    sys.path.insert(0, str(Path(__file__).resolve().parent))


def _sibling(name: str):
    """A sibling library module: ``<package>.<name>`` when this file is vendored inside a package (hermes-agent
    hermes_cli/fleet_placement/), else the top-level module on scripts/lib (hermes-home). Lazy, so a remote
    door-only client never imports the capacity scorer."""
    if name == "placement":
        if __package__:
            from . import placement as module
        else:
            import placement as module
    elif name == "admission_demand":
        if __package__:
            from . import admission_demand as module
        else:
            import admission_demand as module
    else:
        raise ValueError(f"unknown alloc_client sibling: {name}")
    return module


class _Placement:
    """Capacity/fallback dependencies are optional for remote door-only clients."""
    def __getattr__(self, name):
        return getattr(_sibling("placement"), name)


placement = _Placement()


def _allocation_home_env():
    """``ALLOCATION_HOME``, the fleet root override. The pre-rename ``PLACEMENT_HOME`` is no longer read (rename wave 3
    done, t_5931d620): a process that sets only the old name resolves as if neither were set."""
    return os.environ.get("ALLOCATION_HOME")


def _fleet_root(root: Optional[Path] = None) -> Path:
    if __package__ == "fleet_admission":
        from .roots import resolve_root
        return resolve_root(root, source_file=__file__, package=__package__)
    if root is not None:
        return Path(root)
    env = _allocation_home_env()
    if env:
        return Path(env)
    try:
        return placement.fleet_root()
    except ModuleNotFoundError:
        return Path(__file__).resolve().parents[2]

DEMAND_BINDINGS_REL = Path("var") / "alloc" / "demand-bindings"
DEFAULT_URL = "http://127.0.0.1:18850"
FALLBACK_BUDGET_S = 2.8              # THE budget: the whole call (request + /health probe) fits in it
HEALTH_PROBE_S = 0.5                 # the liveness read after a request timeout (slow vs wedged), inside the budget
STARTED_TIMEOUT_S = 1.0              # started(): a note about a running job, never worth holding the job up for
TIMEOUT_S = 2.0                      # request deadline
WEDGE_S = 3 * FALLBACK_BUDGET_S       # frozen /health counters this long = wedged, not slow (>= 3 timed-out calls)
SLOW_MEMO_REL = Path("var") / "placement" / "alloc-client-slow.json"   # cross-process: callers are short-lived
DEFAULT_ROUTER_HOST = "mac-studio"
PRESSURE_REL = Path("var") / "fleet-pressure.json"
EVENTS_REL = Path("var") / "placement" / "events.jsonl"
TOKENS_REL = Path("var") / "alloc" / "tokens"
ROUTER_OFF_REL = Path("var") / "alloc" / "router-off"
PROTECTED_REL = Path("var") / "alloc" / "protected"      # <consumer> marker: this consumer authenticates
P0 = "p0"
_TOKEN_SHAPE = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}")


def _transport_error(exc: BaseException, req) -> str:
    """Only structured diagnostics: exception text can contain an unlabelled credential."""
    endpoint = urllib.parse.urlsplit(req.full_url)
    message = f"{type(exc).__name__}: {req.get_method()} host={endpoint.hostname} port={endpoint.port}"
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, OSError) and type(reason.errno) is int:
        message += f" errno={reason.errno}"
    return message


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect (Prism 48a40598f8e4, t_b8d5a12b): urllib copies ordinary headers (Authorization,
    X-Admit-Capability, the venue/reservation tokens) onto the redirected request whatever its origin, so a 3xx
    from allocd would hand them to another address. Returning None leaves the 3xx as an HTTPError, which the
    callers turn into RedirectRefused before any second request is sent."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
#: the named refusal for a 3xx from allocd: a config fault (the URL does not name allocd), never a transport fault
REDIRECT_REFUSED_REASON = "redirect_refused"


@dataclasses.dataclass
class AdmitResult:
    host: Optional[str]
    reservation_id: Optional[str]
    reason: str                       # "" on a pick; the scorer's refusal otherwise
    source: str                       # allocd | deferred (allocd slow) | fallback (allocd gave no answer: no host)
    rule: str = ""
    band: Optional[str] = None
    detail: Optional[dict] = None
    consumer: str = ""                # the reservation's owner (release/renew send this consumer's token)
    job_id: Optional[str] = None       # pass back to admit(job_id=...) when retrying a deferred request


def url() -> str:
    return os.environ.get("ALLOCD_URL") or DEFAULT_URL


def pressure_path(path=None, *, root: Optional[Path] = None) -> Path:
    return Path(path) if path is not None else _fleet_root(root=root) / PRESSURE_REL


def read_samples(path=None, *, now: float, root: Optional[Path] = None):
    """The scorer's samples from var/fleet-pressure.json. A missing / unreadable document = no samples = every host
    closed (fail-CLOSED), never an exception that a caller could mistake for a liveness fault."""
    try:
        doc = json.loads(pressure_path(path, root=root).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(doc, dict):
        return {}
    try:
        return placement.samples_from_pressure(doc, now=now)
    except placement.PlacementError:
        return {}


def log_event(kind: str, *, root: Optional[Path] = None, **fields) -> None:
    """Best-effort events.jsonl line (kanban-placement-watch counts kinds there). Never raises."""
    p = _fleet_root(root=root) / EVENTS_REL
    try:
        with _sibling("admission_demand").root_directory(_fleet_root(root=root), EVENTS_REL.parent) as directory:
            with (directory / p.name).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"kind": kind, "at": time.time(), **fields}, sort_keys=True) + "\n")
    except OSError:
        pass
    sys.stderr.write(f"alloc_client: {kind} {json.dumps(fields, sort_keys=True)}\n")


class Refused(Exception):
    """A TERMINAL answer (bad request, bad/missing token, wrong owner): never retried as a liveness fault."""


class TokenUnreadable(Refused):
    """A token file exists but is empty or unreadable: fail closed, never "no auth"."""


class TokenUnavailable(TokenUnreadable):
    """The token could not be read or its protected marker recorded RIGHT NOW (an OSError: EMFILE, ENFILE, EIO, ...).
    Still fail closed (a TokenUnreadable, so no caller authenticates on it), but it says nothing about the credential:
    allocd answers it 503 (liveness), never 403 (auth), so a door never latches CONFIG FAULT on a server fd squeeze
    (t_e9b779f1, 2026-11-10 12:08)."""


#: authorize_start refusal enum (ruling p2-unknown-receipt-spent-recovery, 2026-11-05 10:15). Consumer action:
#:   spent_expired  RAISED: authorized earlier, lease gone. Run the kind's own existence check, release if absent,
#:                  then enqueue a NEW unit id. Never retry this id.
#:   auth, invalid  RAISED: config/identity/schema fault. Stop and page; never retried blind.
#:   queued_behind  returned (authorized False): an earlier unit holds the window. Wait, retry the SAME id.
#:   capacity       returned (authorized False): admission says no room. Wait, retry the SAME id.
#:   not_enqueued   returned (authorized False): id not in the door queue (withdrawn / heartbeat-expired /
#:                  never enqueued). enqueue() the SAME id again, then retry.
#: spent_live is never a refusal: it is the reused:true receipt of the live lease.
AUTHORIZE_REASONS = ("spent_expired", "auth", "invalid", "queued_behind", "capacity", "not_enqueued")
_RAISED_REASONS = ("spent_expired", "auth", "invalid")
#: token name of the operator capability that may mark a unit ASAP (mark_asap); the pair token alone never can
ASAP_OPERATOR = "asap-operator"
#: t_5950d921: token name of the capability that lets a SHARED consumer (allocd.P0_CAPABILITY_CONSUMERS: test-gate) ask
#: /admit as class p0; sent as ADMIT_CAPABILITY_HEADER. The consumer token alone never can. Minted only on the Studio
#: (`allocd.py --mint test-gate-p0`) for the deploy self-test; no pool host or worker root holds it.
TEST_GATE_P0_CAPABILITY = "test-gate-p0"
ADMIT_CAPABILITY_HEADER = "X-Admit-Capability"


class RootRefused(Refused):
    """allocd answered 503 ``reason: root_refused`` (t_1cfb3845): its provisioned fleet root or receipt no longer
    proves itself. A CONFIG fault (taxonomy class 2: refuse, latch, page once), never a transport fault: no retry
    loop or local fallback can fix it, only an operator re-proof of the root on allocd's host. A Refused, so every
    caller that already treats Refused as terminal (admit/release/renew, tg_door._classify) gets it right."""


ROOT_REFUSED_REASON = "root_refused"


class RedirectRefused(Refused):
    """allocd answered 3xx (t_b8d5a12b): the redirect is not followed and no credential leaves for its target. A
    Refused, so no retry or local fallback runs on it: only fixing ALLOCD_URL / the forwarder can."""


def _redirect_refused(exc: "urllib.error.HTTPError", path: str) -> Optional[RedirectRefused]:
    if 300 <= exc.code < 400:
        return RedirectRefused(f"{REDIRECT_REFUSED_REASON}: HTTP {exc.code} from allocd on {path} (not followed)")
    return None


def _root_refused(exc: "urllib.error.HTTPError") -> Optional[RootRefused]:
    """The typed refusal when a 503 carries allocd's root_refused body, else None (a plain 503 stays transport)."""
    if exc.code != 503:
        return None
    try:
        body = json.loads(exc.read(65537) or b"{}")
    except (OSError, ValueError, http.client.HTTPException):
        return None
    if isinstance(body, dict) and body.get("reason") == ROOT_REFUSED_REASON:
        return RootRefused(f"allocd fleet root refused: {body.get('detail') or 'unspecified'}")
    return None


class AuthorizeRefused(Refused):
    """A terminal, TYPED authorize_start refusal; ``reason`` is one of spent_expired | auth | invalid."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


def _protected(consumer: str, *, root: Optional[Path] = None) -> bool:
    """True once ``consumer`` has had a token (minted, or read by any client/allocd): var/alloc/protected/<consumer>.
    A stat error other than "missing" counts as protected (fail closed)."""
    try:
        os.stat(_fleet_root(root=root) / PROTECTED_REL / consumer)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def mark_protected(consumer: str, *, root: Optional[Path] = None) -> None:
    """Record that ``consumer`` uses a token, so a later MISSING token file is refused, never "no auth"."""
    dm = _sibling("admission_demand")
    with dm.root_directory(_fleet_root(root=root), PROTECTED_REL) as directory:
        marker = directory / consumer
        with marker.open("a") as fh:
            os.fsync(fh.fileno())
        os.fsync(directory.fd)
        directory.validate()


def _token(consumer: str, *, root: Optional[Path] = None) -> Optional[str]:
    """The consumer's bearer token. None ONLY when the file is missing AND the consumer was never protected (no
    token ever minted or read for it); empty / unreadable / missing-for-a-protected-consumer raises TokenUnreadable.
    The name is never the credential (review r3, Prism 092aba2d5cc6). An empty or non-plain consumer name is
    refused outright."""
    if not isinstance(consumer, str) or not consumer or consumer in (".", "..") or "/" in consumer or "\x00" in consumer:
        raise Refused(f"consumer name required (got {consumer!r})")
    p = _fleet_root(root=root) / TOKENS_REL / consumer
    try:
        tok = p.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        if _protected(consumer, root=root):
            raise TokenUnreadable(f"{p}: missing for a protected consumer") from None
        return None
    except UnicodeError:
        tok = None
    except OSError as exc:                 # EMFILE / ENFILE / EIO ...: this read failed; it says nothing of the token
        raise TokenUnavailable(f"{p}: unreadable now: {exc}") from exc
    except ValueError as exc:
        raise TokenUnreadable(f"{p}: unreadable: {exc}") from exc
    if tok is None:
        # UnicodeDecodeError retains the file bytes; do not retain it as __context__.
        raise TokenUnreadable(f"{p}: malformed")
    if not tok:
        raise TokenUnreadable(f"{p}: empty")
    if not _TOKEN_SHAPE.fullmatch(tok):
        raise TokenUnreadable(f"{p}: malformed")
    try:
        mark_protected(consumer, root=root)  # root generation checked even for warm clients
    except OSError as exc:
        raise TokenUnavailable(f"{p}: cannot record protected marker: {exc}") from exc
    return tok


class Unreachable(Exception):
    """allocd did not give an answer this client can act on (a liveness fault, not a refusal)."""


class TimedOut(Unreachable):
    """The request timed out: allocd may be SLOW (alive, queued) rather than down; /health tells them apart."""


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, (socket.timeout, TimeoutError)) or (
        isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, (socket.timeout, TimeoutError)))


def _health(timeout: float):
    """GET /health: allocd's doc when it answers ok:true within ``timeout``, else None (down or wedged)."""
    try:
        with _OPENER.open(url().rstrip("/") + "/health", timeout=timeout) as resp:     # noqa: S310
            doc = json.loads(resp.read() or b"{}")
    except Exception:                      # noqa: BLE001 -- any failure here means "not provably alive"
        return None
    return doc if isinstance(doc, dict) and doc.get("ok") is True else None


def _clear_slow_memo(*, root: Optional[Path] = None) -> None:
    try:
        (_fleet_root(root=root) / SLOW_MEMO_REL).unlink()
    except OSError:
        pass


def _frozen_for(pid, progress: list, *, root: Optional[Path] = None) -> float:
    """Seconds this allocd (pid) has shown the SAME progress counters across timed-out calls (0.0 = first sighting
    or moved); records the sighting in the cross-process memo (atomic tmp+rename, best effort)."""
    p, now = _fleet_root(root=root) / SLOW_MEMO_REL, time.time()
    try:
        memo = json.loads(p.read_text())
    except (OSError, ValueError):
        memo = None
    admits, refusals = progress
    if not (isinstance(memo, dict) and (memo.get("pid"), memo.get("admits"), memo.get("refusals")) == (
            pid, admits, refusals) and isinstance(memo.get("first_seen_at"), (int, float))):
        memo = {"pid": pid, "admits": admits, "refusals": refusals, "first_seen_at": now}
    memo["last_seen_at"] = now
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(memo, sort_keys=True))
        os.replace(tmp, p)
    except OSError:
        pass
    return max(0.0, now - memo["first_seen_at"])


def _allocd_slow(exc: BaseException, t0: float, op: str, consumer: str, *, root: Optional[Path] = None, **ids) -> bool:
    """A request timeout on an allocd that still answers /health AND still makes progress: log ``allocd_slow``,
    True = slow. Counters frozen > WEDGE_S on the same pid: log ``allocd_wedged``, False = treat as unreachable."""
    if not isinstance(exc, TimedOut):
        return False
    doc = _health(HEALTH_PROBE_S)          # never clamped to the budget left: a 0.05 s probe would read slow as down
    if doc is None:
        return False
    pid, progress = doc.get("pid", 0), [doc.get("admits"), doc.get("refusals")]
    frozen = _frozen_for(pid, progress, root=root)
    if frozen > WEDGE_S:
        log_event("allocd_wedged", consumer=consumer, op=op, pid=pid, admits=progress[0], refusals=progress[1],
                  frozen_s=round(frozen, 1), error=str(exc), url=url(), root=root, **ids)
        return False
    log_event("allocd_slow", consumer=consumer, op=op, waited_s=round(time.monotonic() - t0, 3), pid=pid,
              error=str(exc), url=url(), root=root, **ids)
    return True


_PUBLISHED_UNITS = {}


def _unit_request(workload, host, unit_id, op, *, need_cpu=None, need_mem_gb=None, ordered=None,
                  timeout=TIMEOUT_S, root: Optional[Path] = None):
    admission_demand = _sibling("admission_demand")
    body = {"schema": 1, "workload": workload, "host": host, "id": unit_id, "op": op}
    if op == "enqueue":
        body.update(need_cpu=need_cpu, need_mem_gb=need_mem_gb, **({} if ordered is None else {"ordered": ordered}))
    admission_demand.validate_door(body, admission_demand.load_priority(root=root))
    identity = f"{workload}@{host}"
    token = _token(identity, root=root)
    if not token or not _protected(identity, root=root):
        raise Refused("provisioned demand publisher token required")
    code, result = _door_call(body, timeout=timeout, token=token, root=root)
    if (code != 200 or result.get("schema") != 1 or result.get("host") != host
            or result.get("workload") != workload or result.get("ok") is not True):
        raise Unreachable("invalid unit receipt")
    return result


def _door_call(body, *, timeout, token, headers=None, base_url=None, root: Optional[Path] = None):
    """POST /demand/publish. A 403 is TYPED: AuthorizeRefused("auth") (bad pair token, missing operator capability,
    or a live unit another pair owns: t_810c9012 round 4), never a bare Refused a caller must string-match."""
    try:
        code, result = _call("/demand/publish", body, timeout=timeout, token=token, headers=headers, base_url=base_url, root=root)
        if code != 200:
            raise AuthorizeRefused(result.get("reason", "invalid"), result.get("error", "door refused"))
        return code, result
    except Refused as exc:
        if isinstance(exc, AuthorizeRefused):
            raise
        if "HTTP 403" in str(exc):
            raise AuthorizeRefused("auth", str(exc)) from None
        if "HTTP 400" in str(exc):
            raise AuthorizeRefused("invalid", str(exc)) from None
        raise


def publish_queue(workload, host, queued, unit, *, unified, timeout=TIMEOUT_S, root: Optional[Path] = None):
    """Publish the class's aggregate queue (``queued`` units of ``unit`` = {cpus, ram_gb, gpu_mib}) for ``host``
    through the pair door; ``unified`` = the publisher's <WORKLOAD>_UNIFIED_ADMIT switch. The server stamps ``at``.
    Replaces the deleted local admission_demand.publish (t_810c9012 round 4: one code path, one owner model)."""
    admission_demand = _sibling("admission_demand")
    body = {"schema": 1, "workload": workload, "host": host, "op": "queue", "queued": int(queued),
            "unified": bool(unified), "unit": {k: float(unit[k]) for k in ("cpus", "ram_gb", "gpu_mib")}}
    admission_demand.validate_door(body, admission_demand.load_priority(root=root))
    identity = f"{workload}@{host}"
    token = _token(identity, root=root)
    if not token or not _protected(identity, root=root):
        raise Refused("provisioned demand publisher token required")
    code, result = _door_call(body, timeout=timeout, token=token, root=root)
    if (code != 200 or result.get("schema") != 1 or result.get("host") != host
            or result.get("workload") != workload or result.get("ok") is not True):
        raise Unreachable("invalid queue receipt")
    return result


def enqueue(workload, host, unit_id, need_cpu, need_mem_gb, *, ordered: Optional[bool] = None, timeout=TIMEOUT_S,
            root: Optional[Path] = None):
    """Assert one globally unique per-attempt ID; repeat preserves server arrival. ``ordered`` True: no later unit of
    the workload starts while this one waits (admission_demand.unit_ordered). None = not said."""
    return _unit_request(workload, host, unit_id, "enqueue", need_cpu=need_cpu,
                         need_mem_gb=need_mem_gb, ordered=ordered, timeout=timeout, root=root)


def withdraw(workload, host, unit_id, *, timeout=TIMEOUT_S, root: Optional[Path] = None):
    """Idempotently withdraw only this caller's stable unit ID."""
    return _unit_request(workload, host, unit_id, "withdraw", timeout=timeout, root=root)


def mark_asap(workload, host, unit_id, *, timeout=TIMEOUT_S, root: Optional[Path] = None):
    """Mark ONE already-enqueued unit urgent; its arrival is kept. Operator only: sends the pair token AND the
    ``asap-operator`` capability; without it allocd answers 403 -> Refused. 409 (``not_enqueued`` / ``asap_cap``)
    -> Refused. Urgency is never inherited and never carried by enqueue (ruling p4-trusted-asap-unit-merge)."""
    admission_demand = _sibling("admission_demand")
    body = {"schema": 1, "workload": workload, "host": host, "id": unit_id, "op": "mark_asap"}
    admission_demand.validate_door(body, admission_demand.load_priority(root=root))
    identity = f"{workload}@{host}"
    token = _token(identity, root=root)
    if not token or not _protected(identity, root=root):
        raise Refused("provisioned demand publisher token required")
    op_token = _token(ASAP_OPERATOR, root=root)
    if not op_token:
        raise Refused("asap operator capability required")
    code, result = _door_call(body, timeout=timeout, token=token,
                              headers={"X-Operator-Authorization": f"Bearer {op_token}"}, root=root)
    if code == 409:
        raise Refused(f"mark_asap refused: {result.get('reason', 'conflict')}")
    if code != 200 or result.get("ok") is not True or result.get("host") != host:
        raise Unreachable("invalid mark_asap receipt")
    return result


def lookup_unit(workload, host, unit_id, *, timeout=TIMEOUT_S, root: Optional[Path] = None) -> dict:
    """Where is this unit now? Call it after a lost authorize_start reply, BEFORE any retry.
    Returns {state, ...}: ``waiting`` (+position, arrival, asap) | ``authorized`` (+reservation_id, until: the live
    lease, adopt it, never start twice) | ``spent_expired`` (reconcile as in AUTHORIZE_REASONS) | ``unknown``.
    Read-only on the server. Refused on auth/schema, Unreachable on transport."""
    identity = f"{workload}@{host}"
    token = _token(identity, root=root)
    if not token or not _protected(identity, root=root):
        raise Refused("provisioned demand publisher token required")
    code, result = _call("/demand/lookup", {"schema": 1, "workload": workload, "host": host, "id": unit_id},
                         timeout=timeout, token=token, root=root)
    if (code != 200 or result.get("schema") != 1 or result.get("id") != unit_id
            or result.get("state") not in ("waiting", "authorized", "spent_expired", "unknown")):
        raise Unreachable("invalid unit lookup receipt")
    rid = result.get("reservation_id")
    if result["state"] == "authorized" and isinstance(rid, str) and rid:
        # allocd's answer is the owner proof: an authorized unit's lease belongs to the pair, even when an
        # authorize_start that upgraded this process's own booking lost its reply (t_b18b346e). Without this the
        # cancel release is Refused on the stale base owner and the lease is stranded until its TTL.
        _OWNER[_state_key(rid, root)] = identity
    return result


def publish_demand(workload: str, host: str, waiting: list, verdict: Mapping, *,
                   base_url: Optional[str] = None, timeout_s: float = TIMEOUT_S, root: Optional[Path] = None) -> dict:
    """Merge this process's pending IDs and LWW verdict; never replace a sibling queue.

    waiting contains stable id, need_cpu, need_mem_gb, asap:false; verdict contains
    admittable:bool, binding:str, deficit_cpu:float. Server stamps every clock.
    Refused covers authentication/validation; Unreachable covers transport/bad replies.
    """
    admission_demand = _sibling("admission_demand")
    req = {"schema": 1, "workload": workload, "host": host, "waiting": waiting, "verdict": dict(verdict)}
    admission_demand.validate_door(req, admission_demand.load_priority(root=root))
    identity = f"{workload}@{host}"
    token = _token(identity, root=root)
    if not token or not _protected(identity, root=root):
        raise Refused("provisioned demand publisher token required")
    data = json.dumps(req, allow_nan=False).encode()
    if len(data) > 65536:
        raise Refused("demand publication exceeds 64 KiB")
    request = urllib.request.Request((base_url or url()).rstrip("/") + "/demand/publish", data=data,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with _OPENER.open(request, timeout=timeout_s) as response:
            result = json.loads(response.read(65537))
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            error = _redirect_refused(exc, "/demand/publish")
        elif exc.code == 403:
            error = AuthorizeRefused("auth", "demand publication refused HTTP 403")
        elif 400 <= exc.code < 500:
            error = Refused(f"demand publication refused HTTP {exc.code}")
        else:
            error = _root_refused(exc) or Unreachable(f"demand publication HTTP {exc.code}")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        error = Unreachable(_transport_error(exc, request))
    else:
        error = None
    if error is not None:
        raise error
    if not (isinstance(result, dict) and result.get("schema") == 1 and result.get("host") == host
            and result.get("workload") == workload and isinstance(result.get("door"), dict)
            and admission_demand._num(result["door"].get("at"))):
        raise Unreachable("invalid demand receipt")
    key = (workload, host, base_url or url(), str(_fleet_root(root).resolve()))
    current = {u["id"] for u in waiting}
    acknowledged = _PUBLISHED_UNITS.setdefault(key, set())
    acknowledged.update(current)  # publication succeeded, independently of later withdrawals
    for unit_id in acknowledged - current:
        # Only this process's acknowledged IDs, never a whole-pair replacement.
        # The same endpoint is used even when the caller provided an explicit URL.
        body = {"schema": 1, "workload": workload, "host": host, "id": unit_id, "op": "withdraw"}
        code, reply = _door_call(body, timeout=timeout_s, token=token, base_url=base_url, root=root)
        if code != 200 or reply.get("ok") is not True:
            raise Unreachable("withdraw unavailable")
        acknowledged.remove(unit_id)  # retain failed/unattempted withdrawals for the next publication
    return result


def authorize_start(workload: str, host: str, unit_id: str, *, ttl_s: float = 90,
                    timeout: float = TIMEOUT_S, existing_reservation_id: Optional[str] = None,
                    existing_consumer: Optional[str] = None, local_venue_override: bool = False, root: Optional[Path] = None,
                    job_class: Optional[str] = None, capability: Optional[str] = None) -> dict:
    """Consume ONE unit at the actual start boundary. No fallback; retry is idempotent.

    Return authorized, reservation_id, until, reused. A wait answer is {authorized: False, reason, detail} with
    reason queued_behind | capacity | not_enqueued; spent_expired / auth / invalid RAISE AuthorizeRefused (a Refused)
    with ``.reason`` set. See AUTHORIZE_REASONS for each consumer action. After a lost reply, lookup_unit() first.
    A reused true receipt never permits a second spawn: caller reconciles the original attempt.
    renew/release use consumer=f'{workload}@{host}', with existing lease lifecycle.
    ``job_class``: the measured class the lease is estimated and recorded under (t_7e60c0e7; a class of the workload's
    family, else allocd answers invalid); None = the workload's base class.
    ``capability``: the TEST_GATE_P0_CAPABILITY token (t_5950d921), sent as ADMIT_CAPABILITY_HEADER: the door ranks
    this one start as asap; a wrong one is ``auth``.
    """
    identity = f"{workload}@{host}"
    try:
        tok = _token(identity, root=root)
    except Refused as exc:
        raise AuthorizeRefused("auth", str(exc)) from None
    if not tok or not _protected(identity, root=root):
        raise AuthorizeRefused("auth", "provisioned demand publisher token required")
    body = {"schema": 1, "workload": workload, "host": host, "id": unit_id, "ttl_s": ttl_s,
            "local_venue_override": local_venue_override}
    if job_class is not None:
        body["job_class"] = job_class
    headers = {}
    # Every refusal below is typed (round 2, finding 6): a bad argument is ``invalid``, a missing/empty/unreadable
    # capability credential is ``auth``; never a bare Refused a caller would have to string-match.
    if local_venue_override:
        try:
            local_token = _token("test-gate-local-venue", root=root)
        except Refused as exc:
            raise AuthorizeRefused("auth", str(exc)) from None
        if not local_token:
            raise AuthorizeRefused("auth", "trusted local venue capability required")
        headers["X-Local-Venue-Authorization"] = f"Bearer {local_token}"
    if existing_reservation_id is not None or existing_consumer is not None:
        if (not isinstance(existing_reservation_id, str) or not existing_reservation_id
                or not isinstance(existing_consumer, str) or not existing_consumer):
            raise AuthorizeRefused("invalid", "existing reservation and owner required together")
        try:
            owner_token = _token(existing_consumer, root=root)
        except TokenUnreadable as exc:
            raise AuthorizeRefused("auth", str(exc)) from None
        except Refused as exc:             # a malformed owner name
            raise AuthorizeRefused("invalid", str(exc)) from None
        if not owner_token:
            raise AuthorizeRefused("auth", "protected existing reservation owner required")
        body.update(existing_reservation_id=existing_reservation_id, existing_consumer=existing_consumer)
        headers["X-Reservation-Authorization"] = f"Bearer {owner_token}"
    if capability:
        headers[ADMIT_CAPABILITY_HEADER] = f"Bearer {capability}"
    try:
        code, result = _call("/demand/authorize", body, timeout=timeout, token=tok, headers=headers, root=root)
    except Refused as exc:                 # 400 / 403: schema or identity, never a wait
        raise AuthorizeRefused("invalid" if "HTTP 400" in str(exc) else "auth", str(exc)) from None
    if code in (409, 410):
        reason = result.get("reason")
        if code == 410:                    # a pre-enum allocd: a spent id
            reason = "spent_expired"
        if reason not in AUTHORIZE_REASONS:
            raise Unreachable(f"untyped authorize refusal {reason!r}")
        if reason in _RAISED_REASONS:
            raise AuthorizeRefused(reason, str(result.get("detail") or ""))
        return {"authorized": False, "reason": reason, "detail": str(result.get("detail") or "")}
    if (code != 200 or result.get("schema") != 1 or result.get("host") != host
            or result.get("workload") != workload or result.get("id") != unit_id
            or not isinstance(result.get("reservation_id"), str) or not result["reservation_id"]
            or type(result.get("reused")) is not bool):
        raise Unreachable("invalid authorization receipt")
    _OWNER[_state_key(result["reservation_id"], root)] = identity
    return {**result, "authorized": True}


class RecoveryRefused(Refused):
    """Typed terminal accounting refusal; never retry as a new start."""
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


@dataclasses.dataclass(frozen=True)
class AccountingReceipt:
    workload: str
    host: str
    unit_id: str
    reservation_id: str
    container_id: str
    container_name: str
    until: float
    reused: bool


#: t_ffdc1bd8: the reasons POST /demand/growth answers with 409 (placement.GrowthRefused); anything else is invalid/auth
GROWTH_REASONS = ("not_enabled", "stale", "superseded")


def publish_growth(host: str, report: Mapping, *, workload: str = "ci", timeout: float = TIMEOUT_S,
                   root: Optional[Path] = None) -> dict:
    """t_ffdc1bd8: publish this host's CI growth obligations (POST /demand/growth) with the start door's pair token
    (``<workload>@<host>``, provisioned like authorize_start's). ``report`` = {sent_now, avail_at, prev_recv_at,
    total_gb, credited_gb, per_start_gb, items}. -> {published: True, recv_at, a_lo, a_hi, ...} | {published: False,
    reason} for a typed 409 (not_enabled | stale | superseded). Refused for auth/invalid, Unreachable for transport:
    the caller treats both as "not published" (allocd then refuses VM claims once the last report ages out)."""
    identity = f"{workload}@{host}"
    tok = _token(identity, root=root)
    if not tok or not _protected(identity, root=root):
        raise Refused("provisioned demand publisher token required")
    body = {"schema": 1, "workload": workload, "host": host, **dict(report)}
    code, result = _call("/demand/growth", body, timeout=timeout, token=tok, root=root)
    if code == 409:
        reason = result.get("reason") if isinstance(result, dict) else None
        if reason not in GROWTH_REASONS:
            raise Unreachable(f"untyped growth refusal {reason!r}")
        return {"published": False, "reason": reason, "detail": str(result.get("error") or "")}
    recv = result.get("recv_at") if isinstance(result, dict) else None
    if (code != 200 or not isinstance(result, dict) or result.get("host") != host or isinstance(recv, bool)
            or not isinstance(recv, (int, float)) or not math.isfinite(recv)):
        raise Unreachable(f"invalid growth receipt (HTTP {code})")
    return {**result, "published": True}


def recover_existing(workload, host, unit_id, reservation_id, *, container_id,
                     container_name, observed_age_s, ttl_s=300, timeout=TIMEOUT_S, root: Optional[Path] = None) -> AccountingReceipt:
    """Restore accounting only, NOT authorization to spawn.

    Caller is the trusted host supervisor: persist unit/RID/container identity first,
    freshly inspect existence, then send age since that observation (<=30s). The
    server authenticates this assertion; it does not independently inspect Docker.
    Lost reply: inspect again and retry SAME identities. No fallback or /admit.
    """
    dm = _sibling('admission_demand')
    if (workload != 'ci' or not dm._name(host) or not isinstance(unit_id, str)
            or not 0 < len(unit_id) <= 256 or not isinstance(reservation_id, str) or not reservation_id
            or not dm._num(observed_age_s) or not 0 <= observed_age_s <= 30
            or not dm._num(ttl_s) or not 1 <= ttl_s <= 1800
            or not dm._num(timeout) or not 0 < timeout <= 30):
        raise RecoveryRefused('invalid')
    identity = f'{workload}@{host}'
    try:
        token = _token(identity, root=root)
        if not token or not _protected(identity, root=root):
            raise Refused()
    except Refused:
        raise RecoveryRefused('auth') from None
    body = {'schema': 1, 'workload': workload, 'host': host, 'id': unit_id,
            'reservation_id': reservation_id, 'container_id': container_id,
            'container_name': container_name, 'observed_age_s': observed_age_s, 'ttl_s': ttl_s}
    try:
        code, out = _call('/demand/recover-existing', body, token=token, timeout=timeout, root=root)
    except Refused as exc:
        if 'HTTP 404' in str(exc):
            raise RecoveryRefused('unsupported') from None
        raise RecoveryRefused('invalid' if 'HTTP 400' in str(exc) else 'auth') from None
    if code in (409, 410):
        reason = out.get('reason')
        if reason not in ('not_consumed', 'manual_recovery', 'identity', 'released', 'stale_observation'):
            raise Unreachable('untyped accounting refusal')
        raise RecoveryRefused(reason)
    if (code != 200 or not isinstance(out, dict) or out.get('schema') != 1
            or any(out.get(k) != body[k] for k in ('workload', 'host', 'id', 'reservation_id',
                                                  'container_id', 'container_name'))
            or out.get('accounted') is not True or type(out.get('reused')) is not bool
            or not dm._num(out.get('until')) or out['until'] <= time.time()):
        raise Unreachable('invalid accounting receipt')
    _OWNER[_state_key(reservation_id, root)] = identity
    return AccountingReceipt(workload, host, unit_id, reservation_id, container_id,
                             container_name, float(out['until']), out['reused'])


def _router_host(*, root: Optional[Path] = None) -> str:
    try:
        doc = json.loads((_fleet_root(root=root) / placement.TABLE_REL).read_text(encoding="utf-8-sig"))
        r = doc.get("router") if isinstance(doc, dict) else None
        h = r.get("host") if isinstance(r, dict) else None
        return h if isinstance(h, str) and h else DEFAULT_ROUTER_HOST
    except (OSError, ValueError):
        return DEFAULT_ROUTER_HOST


def ledger_is_local(table=None, *, root: Optional[Path] = None) -> bool:
    """True when this process runs on allocd's host (``router.host``), i.e. the ledger file under this fleet root is
    allocd's. Nothing here WRITES on it any more (FAB-A1b); it only says whether that file may be READ as allocd's
    (_owner below; hermes-agent kanban_headroom.confirm_class until card A1a)."""
    me = os.environ.get("ALLOC_CLIENT_HOST") or socket.gethostname()
    want = _router_host(root=root)
    try:
        table = table or placement.load_hosts(root=root)
    except placement.PlacementError:
        return False
    names = {me, me.split(".")[0]}
    mine = {table.resolve(n) or n for n in names}
    return (table.resolve(want) or want) in mine


# old rid -> the rid that replaced it. Nothing fills it since the fallback's re-admit went (FAB-A1b); kept, with
# _current, until hermes-agent stops reading it (kanban_headroom._alloc_current, card A1a).
_REPLACED: dict = {}
_OWNER: dict = {}                     # rid -> the consumer that booked it (from this process's AdmitResults)


def _state_key(rid, root):
    """Legacy source callers retain their keys; explicit roots never share recovery state."""
    return (str(_fleet_root(root).resolve()), rid) if root is not None or __package__ == "fleet_admission" else rid


def _current(rid: str, *, root: Optional[Path] = None) -> str:
    seen = set()
    while _state_key(rid, root) in _REPLACED and rid not in seen:
        seen.add(rid)
        rid = _REPLACED[_state_key(rid, root)]
    return rid


def _owner(rid: str, consumer: str, *, root: Optional[Path] = None) -> str:
    """The reservation's owner: this process's AdmitResult, else the local ledger row (router host), else the caller's
    ``consumer`` (allocd then checks the row's owner token). A known owner that is not ``consumer`` is Refused."""
    _token(consumer, root=root)                       # validates the name (empty -> Refused) and the caller's own token file
    owner = _OWNER.get(_state_key(rid, root))
    if owner is None and "@" not in consumer and ledger_is_local(root=root):   # only the router host's ledger is allocd's (split-ledger rule)
        try:
            for row in placement._read_ledger(placement.reservations_path(root=root))["rows"]:
                if row.get("id") == rid:
                    owner = row.get("consumer")
                    break
        except Exception:                  # noqa: BLE001 -- unreadable/absent local ledger: allocd decides
            owner = None
    if owner and owner != consumer:
        raise Refused(f"reservation {rid} belongs to {owner!r}, not {consumer!r}")
    return owner or consumer


_UNSET = object()


def _error_text(exc) -> str:
    """': <allocd's error field>' of a refusal body, or '' (t_411175f1: the 400's reason was dropped)."""
    try:
        doc = json.loads(exc.read() or b"{}")
    except (ValueError, OSError, http.client.HTTPException):
        return ""
    err = doc.get("error") if isinstance(doc, dict) else None
    return ": " + str(err)[:200] if err else ""


def _call(path: str, body: dict, *, timeout: float, token=_UNSET, headers=None, base_url=None, root: Optional[Path] = None) -> tuple:
    data = json.dumps(body, sort_keys=True).encode()
    req = urllib.request.Request((base_url or url()).rstrip("/") + path, data=data, method="POST", headers={"Content-Type": "application/json"})
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    tok = _token(str(body.get("consumer") or ""), root=root) if token is _UNSET else token
    if tok is not None and (not isinstance(tok, str) or not _TOKEN_SHAPE.fullmatch(tok)):
        raise TokenUnreadable("explicit token: malformed")
    if tok:
        req.add_header("Authorization", f"Bearer {tok}")
    try:
        # no proxy: allocd is loopback / mux-forwarded, and an http_proxy env must never capture it
        with _OPENER.open(req, timeout=timeout) as resp:          # noqa: S310
            answer = resp.status, json.loads(resp.read() or b"{}")
        _clear_slow_memo(root=root)                 # allocd answered: whatever was frozen moved
        return answer
    except urllib.error.HTTPError as exc:
        _clear_slow_memo(root=root)                 # an HTTP status is an answer too: allocd's handler ran
        if 300 <= exc.code < 400:
            error = _redirect_refused(exc, path)
        elif exc.code in (409, 410):
            try:
                return exc.code, json.loads(exc.read() or b"{}")
            except ValueError:
                if exc.code == 409:
                    # A malformed 409 remains a refusal, never a liveness fault.
                    return 409, {"reason": "refused (unparseable 409 body)"}
                error = Unreachable(f"HTTP {exc.code} with an unparseable body")
            except (OSError, http.client.HTTPException) as read_exc:
                if exc.code == 409:
                    # allocd answered 409: an unreadable body is still a refusal, never Unreachable.
                    return 409, {"reason": "refused (unreadable 409 body)"}
                error = Unreachable(_transport_error(read_exc, req))
        elif 400 <= exc.code < 500 and exc.code not in (408, 429):
            # TERMINAL: an authentication/ownership refusal is allocd's answer.
            error = Refused(f"HTTP {exc.code} from allocd on {path}{_error_text(exc)}")
        else:
            error = _root_refused(exc) or Unreachable(f"HTTP {exc.code}")
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        error = (TimedOut if _is_timeout(exc) else Unreachable)(_transport_error(exc, req))
    # Raising outside the handler avoids retaining the credential-bearing exception on
    # __context__, even for consumers that explicitly walk suppressed exception chains.
    raise error


def _receipt(code: int, out, field: str) -> bool:
    """A lifecycle reply: 200 must carry a boolean ``field`` (else Unreachable, so the not-run handling runs,
    never "gone" and never AttributeError: t_430834ff); any other code allocd answered (410 gone, 409) is False."""
    if code == 200:
        if not isinstance(out, dict) or type(out.get(field)) is not bool:
            raise Unreachable(f"invalid {field} receipt")
        return out[field]
    return False


def _no_answer(op: str, consumer: str, why: str, *, root: Optional[Path] = None, **ids) -> None:
    """allocd gave no answer: say so, write nothing. One event kind on every host (the module docstring says why)."""
    log_event("allocd_unreachable_remote", consumer=consumer, op=op, error=why, url=url(), root=root, **ids)


def _book_unsupported(consumer: str, job_id: str, rid: str, out: Mapping, timeout: float,
                      root: Optional[Path]) -> AdmitResult:
    """An allocd that predates ``book`` ignores the field and SCORES the request, so the row it answered with may be
    on any host. That is never the booking the caller asked for: answer "wait", and end the row this request made
    (best effort; it lapses with its TTL otherwise). A row answered as ``reuse`` was there before this request (the
    job's own scored lease, maybe a running start's): it is left alone (Prism 6a4b579f0dbd). Seen between the two
    deploys (this library ahead of the running allocd) and after an allocd rollback."""
    if out.get("rule") != "reuse":
        try:
            release(rid, consumer=consumer, timeout=timeout, root=root)
        except (Refused, Unreachable):
            pass
    log_event("allocd_book_unsupported", consumer=consumer, job_id=job_id, reservation=rid, host=out.get("host"),
              rule=out.get("rule"), url=url(), root=root)
    return AdmitResult(None, None, "allocd_book_unsupported", "allocd", consumer=consumer, job_id=job_id)


def admit(consumer: str, *, job_id: Optional[str] = None, ttl_s: float = 1800.0, klass: Optional[str] = None,
          footprint: Optional[Mapping] = None, job: Optional[Mapping] = None, previous: Optional[str] = None,
          timeout: float = TIMEOUT_S, fallback: bool = True, candidates: Optional[list] = None,
          unified: bool = False, stale_after_s: Optional[float] = None, root: Optional[Path] = None,
          capability: Optional[str] = None, book: Optional[Mapping] = None) -> AdmitResult:
    """Ask allocd for a host. On a liveness fault nothing is booked anywhere: the result has no host and reason
    ``allocd_unreachable_remote`` (or ``allocd_slow``), and the caller waits and re-asks (``fallback=False`` raises
    Unreachable instead; the name is from when a fallback existed). ``job`` = placement.Job fields (affinity,
    continuity, priority, core_class, footprint, profile).
    ``klass`` = "p0" for the reserve-entitled class (main/merge-queue CI, lander), else None.
    ``candidates`` = restrict the scorer to these hosts.
    ``book`` = {host, check: false, declared: false} (FAB-A1b): the caller already holds the decision (a Studio-local
    start its load gate admitted, a pinned start, test-gate's own probe); allocd books the row on ``host`` with no
    scorer and answers rule ``book`` (``reuse`` for a repeated job_id). ``check`` = the ONE class rule runs under the
    ledger lock (a refusal is a 409 ``unified_admission: ...``, nothing booked); ``declared`` = book the declared
    footprint as given, not the class estimate. Rules: allocd.do_book. An allocd too old to know ``book`` is
    answered as no host, reason ``allocd_book_unsupported`` (the row it scored for this ask is released), never as a
    booking: a booking is a 200 that carries ``book: {host: <as asked>}``.
    ``unified`` = ask allocd to run the ONE rule (admit_class) on its own ledger for the booked row; a grant that ran it
    carries ``unified: true`` in its detail (Prism 11efd32500fc). ``stale_after_s`` = the caller's sample freshness.
    Retry a deferred result with ``job_id=result.job_id``: allocd may have committed the timed-out request.
    Raises ``Refused`` on a terminal answer (4xx, empty/unreadable token file).
    ``capability`` = the TEST_GATE_P0_CAPABILITY token, sent as ADMIT_CAPABILITY_HEADER (t_5950d921)."""
    t0 = time.monotonic()
    tok = _token(consumer, root=root)                 # FIRST: an unreadable token refuses even with the router off
    job_id = job_id or f"anon-{uuid.uuid4().hex[:12]}"
    body = {"consumer": consumer, "job_id": job_id, "ttl_s": ttl_s, "class": klass, "footprint": footprint,
            "job": dict(job or {}), "previous": previous}
    if candidates is not None:
        body["candidates"] = list(candidates)
    if unified:
        body["unified"] = True
        if stale_after_s is not None:
            body["stale_after_s"] = float(stale_after_s)
    if book is not None:
        body["book"] = dict(book)
        if stale_after_s is not None:
            body["stale_after_s"] = float(stale_after_s)
    try:
        if (_fleet_root(root=root) / ROUTER_OFF_REL).exists():
            raise Unreachable("router-off file present")
        code, out = _call("/admit", body, timeout=timeout, token=tok, root=root,
                          headers={ADMIT_CAPABILITY_HEADER: f"Bearer {capability}"} if capability else None)
        if code == 200 and isinstance(out, dict) and out.get("host") and out.get("reservation_id"):
            rid = out["reservation_id"]          # both non-empty (Prism 5f29877ec7ef): a 200 missing either is garbled
            _OWNER[_state_key(rid, root)] = consumer
            # the booking's own receipt: do_book echoes the host as asked. An older allocd never sends it, whatever
            # rule it answers (its ``reuse`` is a scored lease, on any host).
            receipt = out.get("book")
            if book is not None and not (isinstance(receipt, dict) and receipt.get("host") == book.get("host")):
                return _book_unsupported(consumer, job_id, rid, out, timeout, root)
            return AdmitResult(out["host"], rid, "", "allocd", out.get("rule") or "", out.get("band"), out, consumer, job_id)
        if code == 409:                    # final whatever the body shape (Prism 5bebc530350f)
            out = out if isinstance(out, dict) else {}
            return AdmitResult(None, None, str(out.get("reason") or "refused"), "allocd", "", None, out, consumer, job_id)
        raise Unreachable(f"unexpected reply {code}")
    except Unreachable as exc:
        if not fallback:
            raise
        if _allocd_slow(exc, t0, "admit", consumer, job_id=job_id, root=root):
            return AdmitResult(None, None, "allocd_slow", "deferred", consumer=consumer, job_id=job_id)
        _no_answer("admit", consumer, str(exc), job_id=job_id, root=root)
        return AdmitResult(None, None, "allocd_unreachable_remote", "fallback", consumer=consumer, job_id=job_id)


def shadow_admit(consumer: str, *, job_id: Optional[str] = None, klass: Optional[str] = None,
                 footprint: Optional[Mapping] = None, job: Optional[Mapping] = None, previous: Optional[str] = None,
                 timeout: float = TIMEOUT_S, candidates: Optional[list] = None, root: Optional[Path] = None) -> dict:
    """Card B SHADOW stage: ask allocd what it WOULD pick for this job (``shadow: true``: scored against the live
    ledger, nothing reserved, nothing logged there). Returns allocd's reply ``{shadow, host, reason, rule, reasons}``.
    Never scored in-process: a shadow score exists only to be compared with the old path's decision. Raises ``Unreachable`` (allocd off / down /
    garbled) or ``Refused`` (4xx, token) instead; the consumer logs that as a disagreement with a reason."""
    tok = _token(consumer, root=root)
    body = {"consumer": consumer, "job_id": job_id or f"shadow-{uuid.uuid4().hex[:12]}", "ttl_s": 1.0, "class": klass,
            "footprint": footprint, "job": dict(job or {}), "previous": previous, "shadow": True}
    if candidates is not None:
        body["candidates"] = list(candidates)
    if (_fleet_root(root=root) / ROUTER_OFF_REL).exists():
        raise Unreachable("router-off file present")
    code, out = _call("/admit", body, timeout=timeout, token=tok, root=root)
    if code == 200 and isinstance(out, dict) and out.get("shadow") is True:
        # A shadow reply is PROMOTION EVIDENCE for the consumer (old vs new host). A reply missing the decision
        # fields would compare as host=None and record a false "agree" against an old refusal; fail loud instead.
        for field, types in (("host", (str, type(None))), ("reason", (str,)), ("rule", (str, type(None)))):
            if field not in out:
                raise Unreachable(f"malformed shadow reply: missing {field}")
            if not isinstance(out[field], types):
                raise Unreachable(f"malformed shadow reply: bad {field} type {type(out[field]).__name__}")
        return out
    raise Unreachable(f"unexpected shadow reply {code}")


def release(reservation_id: str, *, consumer: str, timeout: float = TIMEOUT_S, actual: Optional[Mapping] = None,
            actual_source: Optional[str] = None, strict: bool = False, root: Optional[Path] = None) -> bool:
    """End a reservation through allocd. Idempotent. ``consumer`` is required and must be the reservation's owner.
    Raises ``Refused`` on a terminal answer. ``actual`` + ``actual_source`` (FWA spec I-9): the job's measured use and
    who measured it; a source the allow-list refuses still ends the lease, unrecorded.
    False is allocd's 410 (the row is gone) OR a release NOT RUN (allocd unreachable or slow: the row then lapses
    with its TTL unless the caller retries). ``strict=True`` (renew's contract, t_e1babc4a): the not-run case raises
    ``Unreachable``, so False is only allocd's own answer."""
    t0 = time.monotonic()
    rid = _current(reservation_id, root=root)
    owner = _owner(rid, consumer, root=root)
    tok = _token(owner, root=root)
    body: dict = {"reservation_id": rid, "consumer": owner}
    if actual is not None:
        body.update(actual=dict(actual), actual_source=actual_source)
    refused = None
    try:
        code, out = _call("/release", body, timeout=timeout, token=tok, root=root)
        ok = _receipt(code, out, "released")
        refused = out.get("actual_refused") if isinstance(out, dict) else None
    except Unreachable as exc:
        if not _allocd_slow(exc, t0, "release", consumer, reservation=rid, root=root):
            _no_answer("release", consumer, str(exc), reservation=rid, root=root)
        if strict:
            raise                     # not run: the caller keeps the reservation id and retries
        return False                  # not run: the row stands until its TTL
    if ok:
        _OWNER.pop(_state_key(rid, root), None)
    if refused:
        log_event("actual_refused", consumer=owner, reservation=rid, reason=refused, root=root)
        raise Refused(f"actual refused after lease release: {refused}")
    return ok


def renew(reservation_id: str, *, ttl_s: float, consumer: str, timeout: float = TIMEOUT_S,
          strict: bool = False, root: Optional[Path] = None) -> bool:
    """Extend a reservation through allocd. ``consumer`` is required and must be the reservation's owner. Raises
    ``Refused`` on a terminal answer.

    False means the row is GONE (allocd 410) EXCEPT when the renew was NOT RUN at all (allocd unreachable or slow):
    by default that is also False ("the row stands until its TTL"). A lease loop that must tell the two apart passes
    ``strict=True``: the not-run case then raises ``Unreachable`` so the caller retries instead of giving the lease
    up (Prism 8a88d52a0e47).

    For the row of a job only. Renew the router's lock with POST /lease: while allocd cannot read its lock file, this
    is False for the id of a live lock too (Prism 00899b2366cd, by design)."""
    t0 = time.monotonic()
    rid = _current(reservation_id, root=root)
    owner = _owner(rid, consumer, root=root)
    tok = _token(owner, root=root)
    try:
        code, out = _call("/renew", {"reservation_id": rid, "ttl_s": ttl_s, "consumer": owner}, timeout=timeout,
                          token=tok, root=root)
        return _receipt(code, out, "renewed")
    except Unreachable as exc:
        if not _allocd_slow(exc, t0, "renew", consumer, reservation=rid, root=root):
            _no_answer("renew", consumer, str(exc), reservation=rid, root=root)
        if strict:
            raise                     # not run: the caller keeps the lease and retries
        return False                  # not run: the row stands until its TTL


def started(reservation_id: str, start_ref: str, *, consumer: Optional[str] = None,
            timeout: float = STARTED_TIMEOUT_S, root: Optional[Path] = None) -> bool:
    """t_bc0b70f2: tell allocd this reservation's job now runs as ``start_ref`` (container id, unit name or run id).
    True when allocd recorded it, else False. One try, no fallback, never raises: the job runs either way, and nothing
    decides on the answer. ``consumer`` = the row's owner; None = the one this process booked it under."""
    try:
        rid = _current(reservation_id, root=root)
        owner = consumer or _OWNER.get(_state_key(rid, root))
        code, out = _call("/started", {"reservation_id": rid, "start_ref": start_ref}, timeout=timeout,
                          token=_token(owner, root=root) if owner else None, root=root)
        return code == 200 and out.get("phase") == "started"
    except Exception:                     # noqa: BLE001 -- whatever failed, the running job must not notice
        return False


def commit(consumer: str, *, host: str, job_id: str, commit_gb: float, ttl_s: float = 900.0,
           timeout: float = TIMEOUT_S, root: Optional[Path] = None) -> dict:
    """t_e1babc4a: claim ``commit_gb`` GiB on ``host`` for a delayed VM start (POST /commit, allocd's
    placement.commit_claim; the producer protocol is in placement.py). -> {reservation_id, host, commit_gb, reason} |
    {refused: True, reason} for allocd's 409. A claim is allocd's decision alone, so an
    allocd that does not answer is Unreachable (a garbled 200 too) and a 4xx (403 unminted consumer, 400) is Refused.
    The claim is the caller's to renew(), observe() and release() under the same ``consumer``."""
    tok = _token(consumer, root=root)
    body = {"consumer": consumer, "host": host, "job_id": job_id, "commit_gb": commit_gb, "ttl_s": ttl_s}
    if (_fleet_root(root=root) / ROUTER_OFF_REL).exists():
        raise Unreachable("router-off file present")
    code, out = _call("/commit", body, timeout=timeout, token=tok, root=root)
    if code == 409:
        return {"refused": True, "reason": str((out if isinstance(out, dict) else {}).get("reason") or "refused")}
    rid = out.get("reservation_id") if isinstance(out, dict) else None
    gb = out.get("commit_gb") if isinstance(out, dict) else None
    if code != 200 or not isinstance(rid, str) or not rid or out.get("host") != host:
        raise Unreachable(f"invalid commit receipt (HTTP {code})")
    # a grant is the amount asked: a 200 whose commit_gb is missing or short is no grant (865bfbe56166)
    if not isinstance(gb, (int, float)) or isinstance(gb, bool) or gb < commit_gb:
        raise Unreachable(f"invalid commit receipt (HTTP {code}): commit_gb {gb!r}, asked {commit_gb!r}")
    _OWNER[_state_key(rid, root)] = consumer
    return {"reservation_id": rid, "host": host, "commit_gb": gb, "reason": out.get("reason") or ""}


def observe(reservation_id: str, *, consumer: str, resident_gb: float, at: Optional[float] = None,
            timeout: float = TIMEOUT_S, root: Optional[Path] = None) -> dict:
    """t_e1babc4a: one reading of a claim's committed guests' resident GiB (POST /commit/observe). -> {balance_gb,
    readings, until}. A claim that is gone (expired or released) is allocd's 400 "no live commitment": Refused, with
    that text in the message (the producer must then cancel its guests). Unreachable for transport or a garbled 200."""
    rid = _current(reservation_id, root=root)
    owner = _owner(rid, consumer, root=root)
    code, out = _call("/commit/observe", {"reservation_id": rid, "consumer": owner, "resident_gb": resident_gb,
                                          "at": time.time() if at is None else at},
                      timeout=timeout, token=_token(owner, root=root), root=root)
    if code != 200 or not isinstance(out, dict) or not isinstance(out.get("balance_gb"), (int, float)):
        raise Unreachable(f"invalid observe receipt (HTTP {code})")
    return out
