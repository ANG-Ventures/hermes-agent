"""Standalone one-way sender for mirrored kanban boards (store slice 2, S2-D).

A separate process (``python -m hermes_cli.kanban_mirror_sender start``), never a gateway or
watcher thread. It drains the capture table (:mod:`hermes_cli.kanban_db_capture`) of every board
the board owner enrolled for the mirror and sends the egress projection
(:mod:`hermes_cli.kanban_mirror_egress`) of each changed card, comment and link to ONE Linear
team. Workers and the CLI behave the same whether a board is mirrored or not: on the board file the
sender only reads the capture table and the card rows, and clears capture rows it delivered (the
capture module's compare-and-swap ``ack``). Its own bookkeeping lives in a separate state file.

Operator interface (the whole of it)::

    KANBAN_MIRROR_CLIENT_ID=... KANBAN_MIRROR_CLIENT_SECRET=... KANBAN_MIRROR_TEAM_ID=... \\
        python -m hermes_cli.kanban_mirror_sender start [--board SLUG ...] [--budget-share F]
    python -m hermes_cli.kanban_mirror_sender status [--json]
    python -m hermes_cli.kanban_mirror_sender pause [--board SLUG ...] [--resume] [--wait SECONDS]

Guarantees, in the order a write passes them:

* **One send owner.** ``start`` takes an exclusive lock on ``<kanban home>/kanban-mirror/sender.lock``;
  a second copy exits with rc 3.
* **Fresh gate per request.** Before every request: the kill switch file
  (``<kanban home>/kanban-mirror/KILL``) is absent, the board owner's enrollment still names this
  board and the destination team the sender was started with (egress ``enrollment_gate``, the
  approval fingerprint unchanged), the capture enrollment is the one first seen, and the board is
  not paused. Every mutation is then checked by the team pin: it is one of the approved operation
  documents (exact text), each ``teamId`` is the destination team and each issue id is one the
  sender OWNS. An issue id is owned only after a create reply returned that same id or a read-back
  showed the destination team on our caller-supplied id (the marker is that id: a UUIDv5 of the
  board's capture namespace, enrollment id and card id), never because the sender proposed it. The
  token is workspace-wide and an issue can be moved, so a write to an existing issue leaves only
  after a fresh read shows it still in the destination team. A board's ids are bound to the team
  they were written in: a sender started for another team halts that board. Redirects are never
  followed (the bearer token is never forwarded).
* **Completion fence, one write in flight.** Linear has no stale-write precondition (a late old
  write wins), so the sender has at most ONE request in flight and sends the next write for an issue
  only after the previous one is known complete: its reply was seen, or a read-back shows its
  effect. A write whose completion is unknown (timeout, dropped reply, 5xx, killed process) is kept
  as an ``inflight`` row, written BEFORE the request leaves and removed only on confirmation; it is
  resolved by read-back first and, while unconfirmed, only the SAME payload is ever re-sent (safe:
  caller ids make creates idempotent, a repeated update writes the same value), each copy only once
  the previous copy can no longer land (``inflight_horizon_s``, counted from the moment that copy
  left). An update is confirmed by read-back only past that horizon too: equal values may already
  have been there. Past its deadline it halts the board; ``start`` gives it a fresh one.
* **Coalescing and exact-revision acks.** The capture table keeps one row per key at its newest
  generation, so pending revisions coalesce to the latest. The sender acknowledges exactly the
  generation it delivered (``ack`` is a compare-and-swap): a change committed meanwhile stays dirty.
* **Pacing.** Requests and complexity points stay inside ``budget_share`` of the hourly quotas
  (defaults from the measured contract, all in :class:`SenderConfig`), the sender honours the
  rate-limit headers (it stops when ``remaining`` reaches the share it must leave to others, until
  the reset) and ``Retry-After``. A rate-limited request was not applied: it is not a write of unknown
  completion, its capture row stays dirty and goes out after the wait, however long.
* **Pause.** ``pause`` sets the capture pause flag. The sender sends no new write for a paused board,
  keeps resolving writes whose completion is unknown (read-back only), and ``status`` reports the
  board QUIESCENT only when it is paused with no write of unknown completion. Nothing is dropped.
* **Halt on ambiguity.** An auth or config failure, a refused team pin, an untrusted capture state,
  or a write whose effect cannot be confirmed by its deadline stops sending for that board, keeps
  every capture row and inflight row, and prints ONE alarm line. The board keeps running on SQLite.
  A halt is cleared only by the next ``start``.
* **Quarantine.** An item the egress projection refuses (non-synthetic text, a graph over its limits)
  is held with its code and re-checked every round, since the refusal may come from an ancestor; a
  change Linear cannot be sent safely (a comment edit, a link removal) is held until a newer
  generation of the item. Either stays dirty. ``status`` lists holds. Cards are read before links
  and comments, so rows waiting on a card never crowd it out of a batch.

No network call is made while any SQLite transaction is open; every transaction is short.
Credentials and the team id come from the environment at ``start`` and are never printed.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_mirror_egress as eg

logger = logging.getLogger(__name__)

LINEAR_API_URL = "https://api.linear.app/graphql"
LINEAR_TOKEN_URL = "https://api.linear.app/oauth/token"
ENV_CLIENT_ID = "KANBAN_MIRROR_CLIENT_ID"
ENV_CLIENT_SECRET = "KANBAN_MIRROR_CLIENT_SECRET"
ENV_TEAM_ID = "KANBAN_MIRROR_TEAM_ID"
STATE_NAMES = ("Triage", "Todo", "Ready", "Scheduled", "Running", "Blocked", "Review", "Done", "Archived")
_ID_NS = uuid.UUID("6f1c2b0e-5d3a-5c7e-9a41-2b8d0e7f4c19")

# Operation names match the provider-contract harness and its fake (tests/live/).
Q_TEAM = "query Team($id: String!) { team(id: $id) { id states(first: 100) { nodes { id name } } } }"
Q_ISSUE = ("query Issue($id: String!) { issue(id: $id) { id title description archivedAt"
           " team { id } state { id name } } }")
Q_COMMENT = "query Comment($id: String!) { comment(id: $id) { id body } }"
Q_RELATION = "query Relation($id: String!) { issueRelation(id: $id) { id type } }"
M_ISSUE_CREATE = ("mutation IssueCreate($input: IssueCreateInput!) { issueCreate(input: $input)"
                  " { success issue { id } } }")
M_ISSUE_UPDATE = ("mutation IssueUpdate($id: String!, $input: IssueUpdateInput!)"
                  " { issueUpdate(id: $id, input: $input) { success issue { id } } }")
M_ISSUE_ARCHIVE = "mutation IssueArchive($id: String!) { issueArchive(id: $id) { success } }"
M_COMMENT_CREATE = ("mutation CommentCreate($input: CommentCreateInput!) { commentCreate(input: $input)"
                    " { success comment { id } } }")
M_RELATION_CREATE = ("mutation RelationCreate($input: IssueRelationCreateInput!)"
                     " { issueRelationCreate(input: $input) { success issueRelation { id } } }")
MUTATIONS = {"IssueCreate": M_ISSUE_CREATE, "IssueUpdate": M_ISSUE_UPDATE, "IssueArchive": M_ISSUE_ARCHIVE,
             "CommentCreate": M_COMMENT_CREATE, "RelationCreate": M_RELATION_CREATE}
_ISSUE_ID_OPS = {"IssueUpdate", "IssueArchive"}
# The only (operation, document) pairs the client sends: a mutation is recognised by its approved
# name AND exact document, never by parsing the text (a leading comment cannot slip past the pin).
DOCUMENTS = {"Team": Q_TEAM, "Issue": Q_ISSUE, "Comment": Q_COMMENT, "Relation": Q_RELATION, **MUTATIONS}
_RESULT = {"IssueCreate": ("issueCreate", "issue"), "IssueUpdate": ("issueUpdate", "issue"),
           "IssueArchive": ("issueArchive", None), "CommentCreate": ("commentCreate", "comment"),
           "RelationCreate": ("issueRelationCreate", "issueRelation")}

# halt codes (one alarm line names one of these)
HALT_AUTH = "auth_failed"
HALT_CONFIG = "provider_config"
HALT_TEAM_PIN = "team_pin_refused"
HALT_CAPTURE = "capture_unsupported"
HALT_UNCONFIRMED = "effect_unconfirmed"
HALT_FOREIGN = "foreign_record"
HALT_IDENTITY = "caller_id_not_honoured"
HALT_DESTINATION = "destination_changed"


@dataclass(frozen=True)
class SenderConfig:
    """Tunables. Quota, cost and bound defaults are the operator's measured contract (provisional
    until re-measured); every one can be passed in rather than edited here."""
    budget_share: float = 0.5
    requests_per_hour: int = 5000
    complexity_per_hour: int = 2_000_000
    cost: tuple = (("IssueCreate", 4), ("IssueUpdate", 4), ("IssueArchive", 2),
                   ("CommentCreate", 2), ("RelationCreate", 2))
    max_title: int = 255
    max_description: int = 250_000
    max_comment: int = 100_000
    request_timeout_s: float = 30.0
    retry_base_s: float = 2.0
    retry_max_s: float = 300.0
    unconfirmed_deadline_s: float = 900.0
    # A request sent longer ago than this can no longer be applied by the provider. The SAME payload
    # is re-sent only past it, so a re-send never races an earlier copy that might still land after
    # the next revision.
    inflight_horizon_s: float = 300.0
    batch: int = 100
    poll_s: float = 2.0

    def cost_of(self, op: str) -> int:
        return dict(self.cost).get(op, 1)


class Clock:
    def now(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


# --- transport --------------------------------------------------------------------------------

class Uncertain(Exception):
    """The request may or may not have been applied (timeout, dropped connection, 5xx, bad body)."""


class TeamPinViolation(Exception):
    """A mutation names a team other than the destination or an issue the sender does not own."""


@dataclass
class Response:
    status: int
    data: Optional[dict]
    errors: Optional[list]
    headers: dict

    def codes(self) -> list[str]:
        return [str(((e or {}).get("extensions") or {}).get("code") or "") for e in self.errors or []]

    def text(self) -> str:
        return " ".join(str((e or {}).get("message") or "") for e in self.errors or []).lower()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is returned as its 3xx status and never followed: following it would forward the
    workspace-wide bearer token to whatever the Location names."""

    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_post(url: str, body: bytes, headers: dict, timeout: float) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoint
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()
    except Exception as exc:  # noqa: BLE001 - every transport failure is an unknown outcome
        raise Uncertain(type(exc).__name__) from None


def mint_token(token_url: str, client_id: str, client_secret: str, *, timeout: float = 30.0,
               post: Callable = http_post) -> str:
    """Client-credentials token. Raises RuntimeError naming only the HTTP status."""
    form = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": client_id,
                                   "client_secret": client_secret, "scope": "read,write"}).encode()
    status, _, raw = post(token_url, form, {"Content-Type": "application/x-www-form-urlencoded"}, timeout)
    try:
        token = json.loads(raw).get("access_token")
    except (ValueError, AttributeError):
        token = None
    if status != 200 or not token:
        raise RuntimeError(f"token mint refused (HTTP {status})")
    return token


class LinearClient:
    """GraphQL over HTTPS with the team pin checked on every mutation, against a fresh owned set."""

    def __init__(self, api_url: str, token: str, team_id: str, *, owned: Callable[[], set],
                 timeout: float = 30.0, post: Callable = http_post) -> None:
        self.api_url, self._token, self.team_id = api_url, token, team_id
        self._owned, self._timeout, self._post = owned, timeout, post

    def check_team_pin(self, op: str, variables: dict) -> None:
        teams, issues = [], []

        def walk(node: Any, key: str = "") -> None:
            if isinstance(node, dict):
                for k, v in node.items():
                    walk(v, k)
            elif isinstance(node, list):
                for v in node:
                    walk(v, key)
            elif key == "teamId":
                teams.append(node)
            elif key in ("issueId", "relatedIssueId"):
                issues.append(node)

        walk(variables)
        if op in _ISSUE_ID_OPS:
            issues.append(variables.get("id"))
        owned = self._owned() if issues else set()
        foreign_team = [t for t in teams if t != self.team_id]
        foreign_issue = [i for i in issues if i not in owned]
        if op not in MUTATIONS or foreign_team or foreign_issue or not (teams or issues):
            raise TeamPinViolation(f"{op}: team off-pin={len(foreign_team)} issues not owned={len(foreign_issue)}")

    def call(self, op: str, query: str, variables: dict) -> Response:
        if DOCUMENTS.get(op) != query:
            raise TeamPinViolation(f"{op}: not an approved operation document")
        if op in MUTATIONS:
            self.check_team_pin(op, variables)
        body = json.dumps({"query": query, "variables": variables, "operationName": op}).encode()
        status, headers, raw = self._post(
            self.api_url, body,
            {"Content-Type": "application/json", "Authorization": f"Bearer {self._token}"}, self._timeout)
        if status >= 500:
            raise Uncertain(f"HTTP {status}")
        if 300 <= status < 400:  # never followed (see _NoRedirect); the caller halts on it
            return Response(status, None, None, headers)
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError
        except ValueError:
            if status in (401, 403, 429):
                payload = {}
            else:
                raise Uncertain(f"non-JSON HTTP {status}") from None
        return Response(status, payload.get("data"), payload.get("errors"), headers)


def _rate_limited(resp: Response) -> bool:
    return resp.status == 429 or "RATELIMITED" in resp.codes()


def _auth_failed(resp: Response) -> bool:
    return resp.status in (401, 403) or any(
        c in ("AUTHENTICATION_ERROR", "FORBIDDEN", "UNAUTHENTICATED") for c in resp.codes())


def _duplicate(resp: Response) -> bool:
    text = resp.text()
    return any(s in text for s in ("already exists", "conflict on insert", "duplicate"))


def _issue_refs(op: str, variables: dict) -> list:
    """Existing issues a mutation writes to (an IssueCreate names only the team)."""
    if op in _ISSUE_ID_OPS:
        return [variables.get("id")]
    inp = variables.get("input") or {}
    return [inp[k] for k in ("issueId", "relatedIssueId") if k in inp]


def _lock_nb(handle) -> bool:
    """Non-blocking exclusive lock (flock on POSIX, msvcrt on Windows); False when held elsewhere."""
    from hermes_cli import kanban_db_connect as kbc

    try:
        return kbc._try_lock_nb(handle)
    except OSError:
        return False


def _unlock(handle) -> None:
    from hermes_cli import kanban_db_connect as kbc

    kbc._unlock(handle)


# --- pacing -----------------------------------------------------------------------------------

class Pacer:
    """Sliding one-hour window of sent requests and complexity, plus provider back-off."""

    def __init__(self, config: SenderConfig, clock: Clock) -> None:
        self.cfg, self.clock = config, clock
        self.sent: deque = deque()  # (t, cost)
        self.blocked_until = 0.0

    def _trim(self, now: float) -> None:
        while self.sent and self.sent[0][0] <= now - 3600:
            self.sent.popleft()

    def delay(self, cost: int) -> float:
        now = self.clock.now()
        self._trim(now)
        wait = max(0.0, self.blocked_until - now)
        req_cap = max(1, int(self.cfg.requests_per_hour * self.cfg.budget_share))
        cx_cap = max(cost, int(self.cfg.complexity_per_hour * self.cfg.budget_share))
        if len(self.sent) + 1 > req_cap or sum(c for _, c in self.sent) + cost > cx_cap:
            wait = max(wait, self.sent[0][0] + 3600 - now)
        return wait

    def note_sent(self, cost: int) -> None:
        self.sent.append((self.clock.now(), cost))

    def note_reply(self, resp: Response) -> None:
        now, h = self.clock.now(), resp.headers
        retry_after = h.get("retry-after")
        if retry_after:
            with contextlib.suppress(ValueError):
                self.blocked_until = max(self.blocked_until, now + float(retry_after))
        for kind, limit in (("requests", self.cfg.requests_per_hour), ("complexity", self.cfg.complexity_per_hour)):
            remaining, reset = h.get(f"x-ratelimit-{kind}-remaining"), h.get(f"x-ratelimit-{kind}-reset")
            with contextlib.suppress(TypeError, ValueError):
                if remaining is not None and float(remaining) <= limit * (1.0 - self.cfg.budget_share):
                    until = float(reset) / 1000.0 if reset else now + 3600
                    self.blocked_until = max(self.blocked_until, min(until, now + 3600))
        if _rate_limited(resp) and self.blocked_until <= now:
            self.blocked_until = now + 60.0


# --- sender state (a file of its own, never the board) -----------------------------------------

_STATE_SCHEMA = (
    # The capture enrollment AND the destination team the board's records were written to: the
    # sender's ownership of ids is only meaningful for that pair.
    "CREATE TABLE IF NOT EXISTS boards (board TEXT PRIMARY KEY, enrollment_id TEXT NOT NULL,"
    " team_id TEXT NOT NULL, halted TEXT, halted_at REAL)",
    # A remote record the sender owns (confirmed), and the generation it last confirmed there.
    "CREATE TABLE IF NOT EXISTS remotes (board TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,"
    " remote_id TEXT NOT NULL, generation INTEGER NOT NULL, PRIMARY KEY (board, kind, key))",
    # A write that left (or may have left) and whose completion is not yet known.
    "CREATE TABLE IF NOT EXISTS inflight (board TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,"
    " generation INTEGER NOT NULL, issue TEXT NOT NULL, remote_id TEXT NOT NULL, op TEXT NOT NULL,"
    " variables TEXT NOT NULL, expect TEXT NOT NULL, sent_at REAL NOT NULL, attempts INTEGER NOT NULL,"
    " next_at REAL NOT NULL, deadline REAL NOT NULL, PRIMARY KEY (board, kind, key))",
    # sticky=1: tied to the item's own generation (only a newer generation retries it). sticky=0: a
    # projection refusal whose inputs include OTHER rows (ancestors, their comments): re-checked
    # every round, cleared when the projection passes.
    "CREATE TABLE IF NOT EXISTS holds (board TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL,"
    " generation INTEGER NOT NULL, code TEXT NOT NULL, sticky INTEGER NOT NULL DEFAULT 1,"
    " PRIMARY KEY (board, kind, key))",
)


def state_dir() -> Path:
    from hermes_cli import kanban_db as kb

    return kb.kanban_home() / "kanban-mirror"


def open_state(path: Optional[Path] = None) -> sqlite3.Connection:
    path = path or state_dir() / "sender.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    from hermes_cli.sqlite_safe_read import connect_tracked

    conn = connect_tracked(path, isolation_level=None, timeout=30.0, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    for sql in _STATE_SCHEMA:
        conn.execute(sql)
    return conn


@contextlib.contextmanager
def _txn(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def mirror_boards() -> list[str]:
    """Boards named in the board owner's ``kanban.mirror.boards`` (the gate decides the rest)."""
    from hermes_cli import kanban_backend_setting as kbs

    try:
        boards = ((kbs._board_owner_kanban_section().get("mirror") or {}).get("boards") or {})
    except Exception:
        return []
    return sorted(b for b in boards if isinstance(b, str)) if isinstance(boards, dict) else []


def remote_id(namespace: str, enrollment_id: str, kind: str, key: str) -> str:
    return str(uuid.uuid5(_ID_NS, f"{namespace}/{enrollment_id}/{kind}/{key}"))


class _Halt(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Stop(Exception):
    """A fresh gate check failed: send nothing more for this board this round (not a halt)."""


@dataclass
class _Board:
    slug: str
    conn: sqlite3.Connection
    namespace: str
    enrollment_id: str
    fingerprint: str
    paused: bool = False


# --- the sender ---------------------------------------------------------------------------------

class Sender:
    def __init__(self, *, team_id: str, client: Optional[LinearClient] = None, token: str = "",
                 api_url: str = LINEAR_API_URL, config: SenderConfig = SenderConfig(),
                 clock: Optional[Clock] = None, boards: Optional[list[str]] = None,
                 state_path: Optional[Path] = None, post: Callable = http_post,
                 alarm: Optional[Callable[[str], None]] = None) -> None:
        self.team_id, self.cfg, self.clock = team_id, config, clock or Clock()
        self.only = set(boards) if boards else None
        self.state = open_state(state_path)
        self.client = client or LinearClient(api_url, token, team_id, owned=self._owned_now,
                                             timeout=config.request_timeout_s, post=post)
        self.pacer = Pacer(config, self.clock)
        self.alarm = alarm or (lambda line: print(line, file=sys.stderr, flush=True))
        self.states: dict[str, str] = {}
        self._board: Optional[_Board] = None
        self.kill_path = (state_path.parent if state_path else state_dir()) / "KILL"
        self.requests = 0
        self._moved = 0  # sends and acks: progress made by a handler
        self._skipped: dict[tuple[str, str], int] = {}  # (board, kind) -> items that made no progress

    # ----- startup
    def clear_halts(self) -> None:
        """``start`` is the operator's retry: halts are cleared and every write of unknown completion
        gets a fresh deadline (its fence stays: it is still resolved by read-back first)."""
        with _txn(self.state):
            self.state.execute("UPDATE boards SET halted = NULL, halted_at = NULL")
            self.state.execute("UPDATE inflight SET deadline = ?",
                               (self.clock.now() + self.cfg.unconfirmed_deadline_s,))

    def resolve_states(self) -> None:
        resp = self.client.call("Team", Q_TEAM, {"id": self.team_id})
        if _auth_failed(resp):
            raise _Halt(HALT_AUTH)
        team = (resp.data or {}).get("team") or {}
        by_name = {s.get("name"): s.get("id") for s in (team.get("states") or {}).get("nodes") or []}
        if team.get("id") != self.team_id or any(n not in by_name for n in STATE_NAMES):
            raise _Halt(HALT_CONFIG)
        self.states = {n: by_name[n] for n in STATE_NAMES}

    @property
    def _b(self) -> _Board:
        assert self._board is not None, "no board selected"
        return self._board

    # ----- state helpers
    def _owned_now(self) -> set:
        b = self._board
        if b is None:
            return set()
        rows = self.state.execute(
            "SELECT remote_id FROM remotes WHERE board = ? AND kind = 'card'", (b.slug,)).fetchall()
        return {r[0] for r in rows}

    def _remote(self, kind: str, key: str) -> Optional[tuple[str, int]]:
        row = self.state.execute("SELECT remote_id, generation FROM remotes WHERE board = ? AND kind = ? AND key = ?",
                                 (self._b.slug, kind, key)).fetchone()
        return (row[0], int(row[1])) if row else None

    def _halt(self, slug: str, code: str) -> None:
        with _txn(self.state):
            row = self.state.execute("SELECT halted FROM boards WHERE board = ?", (slug,)).fetchone()
            first = not (row and row[0])
            self.state.execute("UPDATE boards SET halted = ?, halted_at = ? WHERE board = ?",
                               (code, self.clock.now(), slug))
        if first:
            line = (f"ALARM kanban-mirror board={slug} halted code={code}: sending stopped, "
                    f"all work kept, the board continues on SQLite")
            logger.error(line)
            self.alarm(line)

    def _hold(self, kind: str, key: str, generation: int, code: str, *, sticky: bool = True) -> None:
        with _txn(self.state):
            self.state.execute("INSERT OR REPLACE INTO holds VALUES (?, ?, ?, ?, ?, ?)",
                               (self._b.slug, kind, key, generation, code, int(sticky)))

    def _held(self, kind: str, key: str, generation: int) -> bool:
        return self.state.execute(
            "SELECT 1 FROM holds WHERE board = ? AND kind = ? AND key = ? AND generation = ? AND sticky = 1",
            (self._b.slug, kind, key, generation)).fetchone() is not None

    def _unhold_projection(self, kind: str, key: str) -> None:
        with _txn(self.state):
            self.state.execute("DELETE FROM holds WHERE board = ? AND kind = ? AND key = ? AND sticky = 0",
                               (self._b.slug, kind, key))

    def _ack(self, kind: str, key: str, generation: int) -> None:
        b = self._b
        cap.ack(b.conn, [(kind, key, generation)], namespace=b.namespace, enrollment_id=b.enrollment_id)
        self._moved += 1
        with _txn(self.state):
            self.state.execute("DELETE FROM holds WHERE board = ? AND kind = ? AND key = ? AND generation <= ?",
                               (b.slug, kind, key, generation))

    # ----- the gate, checked fresh before every request
    def _fresh_gate(self) -> None:
        b = self._b
        if self.kill_path.exists():
            raise _Stop("kill")
        enr, outcome = eg.enrollment_gate(b.slug, designated_destination=self.team_id)
        if enr is None or enr.fingerprint != b.fingerprint:
            raise _Stop("gate")
        meta = cap.enrollment(b.conn)
        if meta is None or (meta.namespace, meta.enrollment_id) != (b.namespace, b.enrollment_id):
            raise _Halt(HALT_CAPTURE)
        b.paused = meta.paused
        row = self.state.execute("SELECT halted FROM boards WHERE board = ?", (b.slug,)).fetchone()
        if row and row[0]:
            raise _Stop("halted")

    def _pace(self, cost: int) -> None:
        while True:
            wait = self.pacer.delay(cost)
            if wait <= 0:
                return
            self.clock.sleep(min(wait, self.cfg.poll_s))

    def _request(self, op: str, query: str, variables: dict, *, write: bool,
                 on_wire: Optional[Callable[[], None]] = None) -> Response:
        """One request: gate, pacing, team pin, no transaction open anywhere. ``on_wire`` runs after
        every wait, immediately before the request leaves."""
        b = self._b
        if write:
            # The token is workspace-wide and an issue can be moved to another team: a write to an
            # existing issue leaves only after a fresh read shows it still in the destination team.
            for iid in _issue_refs(op, variables):
                resp = self._request("Issue", Q_ISSUE, {"id": iid}, write=False)
                if _rate_limited(resp):
                    return resp
                got = (resp.data or {}).get("issue")
                if not got or (got.get("team") or {}).get("id") != self.team_id:
                    raise _Halt(HALT_FOREIGN)
        cost = self.cfg.cost_of(op) if write else 1
        self._pace(cost)
        self._fresh_gate()
        if write and b.paused:
            raise _Stop("paused")
        assert not b.conn.in_transaction and not self.state.in_transaction
        if on_wire is not None:
            on_wire()
        self.pacer.note_sent(cost)
        self.requests += 1
        try:
            resp = self.client.call(op, query, variables)
        except TeamPinViolation:
            raise _Halt(HALT_TEAM_PIN) from None
        self.pacer.note_reply(resp)
        if _auth_failed(resp):
            raise _Halt(HALT_AUTH)
        if 300 <= resp.status < 400:
            raise _Halt(HALT_CONFIG)
        return resp

    # ----- read-back
    def _read(self, op: str, rid: str) -> Optional[dict]:
        query, field_ = {"IssueCreate": (Q_ISSUE, "issue"), "IssueUpdate": (Q_ISSUE, "issue"),
                         "IssueArchive": (Q_ISSUE, "issue"), "CommentCreate": (Q_COMMENT, "comment"),
                         "RelationCreate": (Q_RELATION, "issueRelation")}[op]
        name = {"issue": "Issue", "comment": "Comment", "issueRelation": "Relation"}[field_]
        resp = self._request(name, query, {"id": rid}, write=False)
        if _rate_limited(resp):
            return None
        return (resp.data or {}).get(field_)

    def _matches(self, op: str, got: Optional[dict], expect: dict) -> Optional[bool]:
        """True: the expected effect is visible. False: not (yet). None: a record that is not ours."""
        if not got:
            return False
        if op.startswith("Issue"):
            if (got.get("team") or {}).get("id") != self.team_id:
                return None
            if expect.get("archived"):
                return bool(got.get("archivedAt"))
            return (got.get("title") == expect["title"] and (got.get("description") or "") == expect["description"]
                    and (got.get("state") or {}).get("name") == expect["state"])
        if op == "CommentCreate":
            return got.get("body") == expect["body"]
        return got.get("id") == expect["id"]

    # ----- one write through the fence
    def _send(self, item: cap.Item, issue: str, rid: str, op: str, variables: dict, expect: dict) -> None:
        b = self._b
        self._pace(self.cfg.cost_of(op))  # wait BEFORE the write is recorded as possibly sent
        self._fresh_gate()
        if b.paused:
            raise _Stop("paused")
        now = self.clock.now()
        with _txn(self.state):
            self.state.execute(
                "INSERT INTO inflight VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (b.slug, item.kind, item.key, item.generation, issue, rid, op, json.dumps(variables),
                 json.dumps(expect), now, now, now + self.cfg.unconfirmed_deadline_s))
        self._moved += 1
        self._attempt(item.kind, item.key)

    def _attempt(self, kind: str, key: str) -> None:
        """Send (or re-send the SAME payload of) an inflight write, then settle it if possible."""
        b = self._b
        row = self.state.execute(
            "SELECT generation, remote_id, op, variables FROM inflight"
            " WHERE board = ? AND kind = ? AND key = ?", (b.slug, kind, key)).fetchone()
        generation, rid, op, variables = row

        def on_wire() -> None:  # the horizon counts from the moment THIS copy leaves (after any wait)
            with _txn(self.state):
                self.state.execute("UPDATE inflight SET sent_at = ? WHERE board = ? AND kind = ? AND key = ?",
                                   (self.clock.now(), b.slug, kind, key))

        try:
            resp = self._request(op, MUTATIONS[op], json.loads(variables), write=True, on_wire=on_wire)
        except Uncertain:
            return self._resolve(kind, key, just_sent=True)
        if _rate_limited(resp):
            # Refused before it was applied (or never sent). A copy is only re-sent once any earlier
            # copy can no longer land, so nothing of this write is outstanding: it stops being a write
            # of unknown completion, and its capture row, still dirty, goes out after the pacer's wait.
            with _txn(self.state):
                self.state.execute("DELETE FROM inflight WHERE board = ? AND kind = ? AND key = ?",
                                   (b.slug, kind, key))
            return None
        top, field_ = _RESULT[op]
        node = (resp.data or {}).get(top) or {}
        if not resp.errors and node.get("success"):
            if field_ is not None and (node.get(field_) or {}).get("id") != rid:
                raise _Halt(HALT_IDENTITY)  # the provider did not keep our id: nothing is ours yet
            return self._settle(kind, key, generation, rid)
        if (op in ("IssueCreate", "CommentCreate", "RelationCreate") and _duplicate(resp)) or (
                op == "IssueArchive" and "already archived" in resp.text()):
            return self._resolve(kind, key, just_sent=True, after_duplicate=True)
        raise _Halt(HALT_CONFIG)

    def _unsettled(self, kind: str, key: str, attempts: int) -> None:
        delay = min(self.cfg.retry_max_s, self.cfg.retry_base_s * (2 ** attempts))
        with _txn(self.state):
            self.state.execute("UPDATE inflight SET attempts = attempts + 1, next_at = ?"
                               " WHERE board = ? AND kind = ? AND key = ?",
                               (self.clock.now() + delay, self._b.slug, kind, key))

    def _settle(self, kind: str, key: str, generation: int, rid: str) -> None:
        b = self._b
        with _txn(self.state):
            self.state.execute("DELETE FROM inflight WHERE board = ? AND kind = ? AND key = ?", (b.slug, kind, key))
            self.state.execute("INSERT OR REPLACE INTO remotes VALUES (?, ?, ?, ?, ?)",
                               (b.slug, kind, key, rid, generation))
        self._ack(kind, key, generation)

    def _resolve(self, kind: str, key: str, *, just_sent: bool = False, after_duplicate: bool = False) -> None:
        """Settle an inflight write by read-back when its retry is due; otherwise re-send the same
        payload (never a newer one) on an exponential back-off, or halt past the deadline."""
        b = self._b
        row = self.state.execute(
            "SELECT generation, remote_id, op, expect, attempts, next_at, deadline, sent_at FROM inflight"
            " WHERE board = ? AND kind = ? AND key = ?", (b.slug, kind, key)).fetchone()
        if row is None:
            return
        generation, rid, op, expect, attempts, next_at, deadline, sent_at = row
        now = self.clock.now()
        if not just_sent and now < next_at and now < deadline:
            return
        if op == "IssueUpdate" and now < sent_at + self.cfg.inflight_horizon_s:
            # A read-back cannot tell this update from the same values already being there (a
            # coalesced revision can equal the remote), so it is confirmed only once it can no
            # longer land; until then the issue stays fenced.
            with _txn(self.state):
                self.state.execute("UPDATE inflight SET next_at = ? WHERE board = ? AND kind = ? AND key = ?",
                                   (sent_at + self.cfg.inflight_horizon_s, b.slug, kind, key))
            return None
        try:
            got = self._read(op, rid)
        except Uncertain:
            got = None
        verdict = self._matches(op, got, json.loads(expect))
        if verdict is None:
            raise _Halt(HALT_FOREIGN)
        if verdict:
            return self._settle(kind, key, generation, rid)
        if after_duplicate and got and op != "IssueArchive":
            # Ours (team and caller id checked) but holding other content: the record is confirmed
            # ours; the current content goes out as an update on the next round.
            with _txn(self.state):
                self.state.execute("DELETE FROM inflight WHERE board = ? AND kind = ? AND key = ?",
                                   (b.slug, kind, key))
                self.state.execute("INSERT OR REPLACE INTO remotes VALUES (?, ?, ?, ?, 0)",
                                   (b.slug, kind, key, rid))
            return
        if now >= deadline:
            raise _Halt(HALT_UNCONFIRMED)
        if just_sent or b.paused or now < sent_at + self.cfg.inflight_horizon_s:
            return self._unsettled(kind, key, attempts)
        self._attempt(kind, key)

    # ----- items
    def _closure(self, card: str) -> list[str]:
        from hermes_cli import kanban_db as kb

        out, todo = [], [card]
        while todo and len(out) <= eg.MAX_CARDS:
            cid = todo.pop(0)
            if cid in out:
                continue
            out.append(cid)
            todo += [p for p, _ in kb.parent_links(self._b.conn, cid)]
        return out

    def _project(self, card: str, item: cap.Item) -> Optional[dict]:
        b = self._b
        req, outcome = eg.prepare(b.conn, b.slug, self._closure(card), designated_destination=self.team_id)
        if req is None:
            if outcome.code in (eg.APPROVAL_REVOKED, eg.BOARD_NOT_ENROLLED, eg.TARGET_UNAUTHORIZED,
                                eg.CONFIG_UNKNOWN, eg.NAMESPACE_NOT_SANDBOX, eg.BOARD_MISMATCH):
                raise _Stop("gate")
            self._hold(item.kind, item.key, item.generation, outcome.code or eg.WIRE_SHAPE, sticky=False)
            return None
        self._unhold_projection(item.kind, item.key)
        delivered: list[bytes] = []
        if not eg.deliver(req, delivered.append, designated_destination=self.team_id).ok:
            raise _Stop("gate")
        wire = json.loads(delivered[0])
        return next(c for c in wire["cards"] if c["id"] == card)

    def _bounded(self, item: cap.Item, **fields: tuple[str, int]) -> bool:
        if any(len(v) > n for v, n in fields.values()):
            self._hold(item.kind, item.key, item.generation, "field_over_bound")
            return False
        return True

    def _card(self, item: cap.Item) -> None:
        b = self._b
        rid = remote_id(b.namespace, b.enrollment_id, "card", item.key)
        remote = self._remote("card", item.key)
        if remote is not None and remote[1] == item.generation:
            return self._ack("card", item.key, item.generation)  # confirmed, ack lost (killed)
        if item.state is None:  # tombstone: archive what we own, nothing else
            if remote is None:
                return self._ack("card", item.key, item.generation)
            return self._send(item, item.key, rid, "IssueArchive", {"id": rid}, {"archived": True})
        card = self._project(item.key, item)
        if card is None:
            return
        if not self._bounded(item, title=(card["title"], self.cfg.max_title),
                             body=(card["body"], self.cfg.max_description)):
            return
        state = card["status"].capitalize()
        fields_ = {"title": card["title"], "description": card["body"], "stateId": self.states[state]}
        expect = {"title": card["title"], "description": card["body"], "state": state}
        if remote is None:
            self._send(item, item.key, rid, "IssueCreate", {"input": {"id": rid, "teamId": self.team_id, **fields_}},
                       expect)
        else:
            self._send(item, item.key, rid, "IssueUpdate", {"id": rid, "input": fields_}, expect)

    def _comment(self, item: cap.Item) -> None:
        from hermes_cli import kanban_db as kb

        b = self._b
        remote = self._remote("comment", item.key)
        if item.state is None:  # its card is gone (archived with the card) or never existed
            return self._ack("comment", item.key, item.generation)
        if remote is not None:
            if remote[1] == item.generation:
                return self._ack("comment", item.key, item.generation)
            return self._hold("comment", item.key, item.generation, "comment_change_unsupported")
        card_id = item.state["task_id"]
        card_remote = self._remote("card", card_id)
        if card_remote is None:
            return  # waits until its card's issue is confirmed
        if item.state.get("retained"):
            return self._hold("comment", item.key, item.generation, "comment_retained")
        card = self._project(card_id, item)
        if card is None:
            return
        ids = [c.id for c in kb.list_comments(b.conn, card_id)]
        seq = ids.index(int(item.key)) if int(item.key) in ids else -1
        if seq < 0 or seq >= len(card["comments"]) or card["comments"][seq]["body"] != item.state["body"]:
            return  # changed under us; the newer generation is read next round
        body = card["comments"][seq]["body"]
        if not self._bounded(item, body=(body, self.cfg.max_comment)):
            return
        rid = remote_id(b.namespace, b.enrollment_id, "comment", item.key)
        self._send(item, card_id, rid, "CommentCreate",
                   {"input": {"id": rid, "issueId": card_remote[0], "body": body}}, {"body": body})

    def _link(self, item: cap.Item) -> None:
        b = self._b
        remote = self._remote("link", item.key)
        parent, _, child = item.key.partition(">")
        if item.state is None:
            if remote is not None and self._card_exists(parent) and self._card_exists(child):
                return self._hold("link", item.key, item.generation, "link_removal_unsupported")
            return self._ack("link", item.key, item.generation)
        if remote is not None:
            if remote[1] == item.generation:
                return self._ack("link", item.key, item.generation)
            return self._hold("link", item.key, item.generation, "link_change_unsupported")
        p, c = self._remote("card", parent), self._remote("card", child)
        if p is None or c is None:
            return  # waits until both issues are confirmed
        card = self._project(child, item)
        if card is None:
            return
        if not any(l["parent"] == parent and l["kind"] == item.state["kind"] for l in card["links"]):
            return
        rid = remote_id(b.namespace, b.enrollment_id, "link", item.key)
        rtype = "blocks" if item.state["kind"] == "blocks" else "related"
        self._send(item, child, rid, "RelationCreate",
                   {"input": {"id": rid, "issueId": p[0], "relatedIssueId": c[0], "type": rtype}}, {"id": rid})

    def _card_exists(self, card_id: str) -> bool:
        return self._b.conn.execute("SELECT 1 FROM tasks WHERE id = ?", (card_id,)).fetchone() is not None

    # ----- a round
    def _open(self, slug: str) -> Optional[_Board]:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        enr, _ = eg.enrollment_gate(slug, designated_destination=self.team_id)
        if enr is None or not kb.kanban_db_path(slug).exists():
            return None  # not (or no longer) enrolled: its capture rows wait, untouched
        conn = kbc.connect(board=slug)
        meta = cap.enrollment(conn)
        if meta is None:
            conn.close()
            return None
        board = _Board(slug, conn, meta.namespace, meta.enrollment_id, enr.fingerprint, meta.paused)
        with _txn(self.state):
            self.state.execute("INSERT OR IGNORE INTO boards (board, enrollment_id, team_id) VALUES (?, ?, ?)",
                               (slug, meta.enrollment_id, self.team_id))
            pinned = self.state.execute("SELECT enrollment_id, halted, team_id FROM boards WHERE board = ?",
                                        (slug,)).fetchone()
        if pinned[1]:
            conn.close()
            return None
        if pinned[2] != self.team_id:  # its records live in another team: none of its ids are ours here
            conn.close()
            self._halt(slug, HALT_DESTINATION)
            return None
        if pinned[0] != meta.enrollment_id or meta.namespace != enr.namespace:
            conn.close()
            self._halt(slug, HALT_CAPTURE)
            return None
        return board

    def run_round(self) -> None:
        """One pass over every enrolled board."""
        if self.kill_path.exists():
            return
        for slug in mirror_boards():
            if self.only is not None and slug not in self.only:
                continue
            board = self._open(slug)
            if board is None:
                continue
            self._board = board
            try:
                self._board_round()
            except _Stop:
                pass
            except cap.CaptureUnsupported:
                self._halt(slug, HALT_CAPTURE)
            except _Halt as h:
                self._halt(slug, h.code)
            finally:
                self._board = None
                board.conn.close()

    def _board_round(self) -> None:
        b = self._b
        # 1. writes of unknown completion first (read-back is allowed while paused)
        for kind, key in self.state.execute("SELECT kind, key FROM inflight WHERE board = ? ORDER BY sent_at",
                                            (b.slug,)).fetchall():
            self._resolve(kind, key)
        busy = {r[0] for r in self.state.execute("SELECT issue FROM inflight WHERE board = ?", (b.slug,))}
        if b.paused:
            return
        # 2. dirty keys at their newest generation (coalesced). Each kind is read on its own, cards
        # first, so rows waiting on a card never crowd the card out of the batch; a kind's batch grows
        # by the rows that made no progress last round (held, fenced, waiting), so they never starve
        # the rest.
        handlers = {"card": self._card, "link": self._link, "comment": self._comment}
        for kind, handler in handlers.items():
            _, items = cap.read_batch(b.conn, namespace=b.namespace, enrollment_id=b.enrollment_id,
                                      limit=self.cfg.batch + self._skipped.get((b.slug, kind), 0), kind=kind)
            skipped = 0
            for item in items:
                moved = self._moved
                issue = item.key if kind == "card" else (
                    (item.state or {}).get("task_id") if kind == "comment" else item.key.partition(">")[2])
                # issue in busy: the fence, this issue has a write of unknown completion
                if not self._held(kind, item.key, item.generation) and issue not in busy:
                    handler(item)
                    busy |= {r[0] for r in self.state.execute("SELECT issue FROM inflight WHERE board = ?",
                                                              (b.slug,))}
                skipped += self._moved == moved
            self._skipped[(b.slug, kind)] = skipped

    def run(self, *, stop: Callable[[], bool] = lambda: False, rounds: Optional[int] = None) -> None:
        n = 0
        while not stop() and (rounds is None or n < rounds):
            self.run_round()
            n += 1
            if rounds is None or n < rounds:
                self.clock.sleep(self.cfg.poll_s)


# --- status / pause --------------------------------------------------------------------------

def status(state_path: Optional[Path] = None, boards: Optional[list[str]] = None) -> dict:
    """Every board configured for the mirror, named in ``boards``, or holding sender state (a board
    removed from the config still shows its uncertain writes)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    st = open_state(state_path)
    out: dict = {"sender_running": _lock_held(), "kill_switch": (state_dir() / "KILL").exists(), "boards": {}}
    try:
        known = {r[0] for t in ("boards", "inflight", "holds") for r in st.execute(f"SELECT board FROM {t}")}
        for slug in sorted(set(mirror_boards()) | set(boards or []) | known):
            row = st.execute("SELECT halted FROM boards WHERE board = ?", (slug,)).fetchone()
            inflight = [f"{k}:{key}@{g}" for k, key, g in st.execute(
                "SELECT kind, key, generation FROM inflight WHERE board = ? ORDER BY sent_at", (slug,))]
            holds = {f"{k}:{key}@{g}": c for k, key, g, c in st.execute(
                "SELECT kind, key, generation, code FROM holds WHERE board = ?", (slug,))}
            pending, paused, enrolled = None, None, False
            if kb.kanban_db_path(slug).exists():
                with contextlib.closing(kbc.connect(board=slug, readonly=True)) as conn:
                    meta = cap.enrollment(conn)
                    if meta is not None:
                        enrolled, paused = True, meta.paused
                        pending = conn.execute("SELECT count(*) FROM kanban_capture_dirty").fetchone()[0]
            out["boards"][slug] = {
                "capture_enrolled": enrolled, "paused": paused, "halted": row[0] if row else None,
                "outstanding": pending, "uncertain": inflight, "held": holds,
                "quiescent": bool(paused) and not inflight,
            }
    finally:
        st.close()
    return out


def _lock_held() -> bool:
    path = state_dir() / "sender.lock"
    if not path.exists():
        return False
    with open(path, "a+", encoding="utf-8") as fh:
        if not _lock_nb(fh):
            return True
        _unlock(fh)
    return False


def pause(boards: list[str], *, resume: bool = False) -> list[str]:
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc

    done = []
    for slug in boards or mirror_boards():
        if not kb.kanban_db_path(slug).exists():
            continue
        with contextlib.closing(kbc.connect(board=slug)) as conn:
            meta = cap.enrollment(conn)
            if meta is None:
                continue
            cap.set_paused(conn, not resume, namespace=meta.namespace, enrollment_id=meta.enrollment_id)
            done.append(slug)
    return done


# --- CLI -----------------------------------------------------------------------------------------

def _render_status(st: dict) -> str:
    lines = [f"sender: {'running' if st['sender_running'] else 'not running'}"
             f"{'  KILL SWITCH SET' if st['kill_switch'] else ''}"]
    for slug, b in st["boards"].items():
        lines.append(
            f"board {slug}: capture={'yes' if b['capture_enrolled'] else 'no'} paused={b['paused']} "
            f"halted={b['halted'] or 'no'} outstanding={b['outstanding']} uncertain={len(b['uncertain'])} "
            f"held={len(b['held'])} {'QUIESCENT' if b['quiescent'] else 'not quiescent'}")
        lines += [f"  uncertain {u}" for u in b["uncertain"]]
        lines += [f"  held {k} {c}" for k, c in sorted(b["held"].items())]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None, *, api_url: str = LINEAR_API_URL,
         token_url: str = LINEAR_TOKEN_URL, clock: Optional[Clock] = None,
         rounds: Optional[int] = None, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(prog="python -m hermes_cli.kanban_mirror_sender",
                                 description="One-way kanban mirror sender (store slice 2).",
                                 epilog=f"start reads {ENV_CLIENT_ID}, {ENV_CLIENT_SECRET} and {ENV_TEAM_ID} "
                                        "from the environment. Kill switch: create <kanban home>/kanban-mirror/KILL.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("start", help="run the sender in the foreground (one per kanban home)")
    sp.add_argument("--board", action="append", default=[], help="only these boards (default: every enrolled one)")
    sp.add_argument("--budget-share", type=float, default=SenderConfig.budget_share,
                    help="share of the hourly request and complexity quotas to use (default 0.5)")
    sp.add_argument("--once", action="store_true", help="one round, then exit")
    st = sub.add_parser("status", help="outstanding, uncertain, held, halted and quiescence per board")
    st.add_argument("--json", action="store_true")
    pp = sub.add_parser("pause", help="stop new writes for boards; nothing is dropped")
    pp.add_argument("--board", action="append", default=[])
    pp.add_argument("--resume", action="store_true", help="clear the pause flag instead")
    pp.add_argument("--wait", type=float, default=0.0, metavar="SECONDS",
                    help="wait until every paused board is quiescent (rc 1 if not within SECONDS)")
    args = ap.parse_args(argv)

    if args.cmd == "status":
        s = status()
        print(json.dumps(s, indent=2, sort_keys=True) if args.json else _render_status(s), file=out)
        return 0
    if args.cmd == "pause":
        done = pause(args.board, resume=args.resume)
        print(f"{'resumed' if args.resume else 'paused'}: {', '.join(done) or 'none'}", file=out)
        deadline = time.monotonic() + args.wait
        while True:
            s = status(boards=done)
            quiet = all(s["boards"][b]["quiescent"] for b in done)
            if args.resume or quiet or time.monotonic() >= deadline:
                break
            time.sleep(1.0)
        if not args.resume:
            print(_render_status(s), file=out)
        return 0 if args.resume or quiet else 1

    env = {k: os.environ.get(k, "") for k in (ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_TEAM_ID)}
    missing = [k for k, v in env.items() if not v]
    if missing:
        print(f"refused: missing environment {', '.join(missing)}", file=out)
        return 2
    if not 0.0 < args.budget_share <= 1.0:
        print("refused: --budget-share must be in (0, 1]", file=out)
        return 2
    lock_path = state_dir() / "sender.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "a+", encoding="utf-8")
    if not _lock_nb(lock):
        print(f"refused: another sender owns {lock_path}", file=out)
        lock.close()
        return 3
    try:
        cfg = SenderConfig(budget_share=args.budget_share)
        try:
            token = mint_token(token_url, env[ENV_CLIENT_ID], env[ENV_CLIENT_SECRET], timeout=cfg.request_timeout_s)
        except (RuntimeError, Uncertain) as exc:
            print(f"ALARM kanban-mirror halted code={HALT_AUTH}: {exc}", file=sys.stderr)
            return 4
        sender = Sender(team_id=env[ENV_TEAM_ID], token=token, api_url=api_url, config=cfg, clock=clock,
                        boards=args.board or None)
        sender.clear_halts()
        try:
            sender.resolve_states()
        except (_Halt, Uncertain) as exc:
            code = exc.code if isinstance(exc, _Halt) else HALT_CONFIG
            print(f"ALARM kanban-mirror halted code={code}: destination team not usable", file=sys.stderr)
            return 4
        print(f"sender started: boards={','.join(args.board) or 'all enrolled'} "
              f"budget_share={cfg.budget_share}", file=out, flush=True)
        try:
            sender.run(rounds=1 if args.once else rounds)
        except KeyboardInterrupt:
            pass
        return 0
    finally:
        _unlock(lock)
        lock.close()


if __name__ == "__main__":
    sys.exit(main())
