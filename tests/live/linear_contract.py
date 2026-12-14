"""Live provider-contract harness for Linear (kanban mirror, slice 2).

Measures what Linear's GraphQL API actually guarantees before any mirror sender
is written: caller-supplied identity, lost responses, write ordering, idempotent
update/archive, size bounds, workflow-state mapping, quotas and cleanup. Every
measurement is one named check that reads PASS, FAIL or BLOCK with its evidence.
A missing capability is BLOCK, never a silent pass.

The operator runs it against a sandbox team; CI proves it against the local fake
in ``tests/live/fake_linear.py``. Every identifier comes from the environment:

    KANBAN_MIRROR_CLIENT_ID      OAuth app client id (client-credentials grant)
    KANBAN_MIRROR_CLIENT_SECRET  OAuth app client secret
    KANBAN_MIRROR_TEAM_ID        the ONE team every mutation is pinned to

Only synthetic text (``VOCAB``) is ever sent. The app token is workspace-wide,
so ``LinearClient.check_team_pin`` refuses any mutation that does not carry the
pinned team id or an issue id created by this run.

Ordering protocol this harness documents (``CompletionFence``): Linear writes
are last-writer-wins unless the schema offers a precondition. A sender must
serialise writes per issue, give each a sequence number, and advance the fence
only once the write is confirmed (by its reply, or by read-back when the reply
is lost). A write whose sequence is at or below the fence is stale and is never
sent, so a delayed old mutation cannot override newer data.

Observation rule: every request goes through ``LinearClient.call``, which counts
any request that did not end in a seen, successful reply (a transport error or
timeout, an HTTP error, a GraphQL error, a mutation with ``success: false``).
The caller names the error that IS the measurement (not found on a read-back, a
duplicate rejection, a size rejection) with ``expect=``; a reply dropped on
purpose by the local proxy is not counted. ``Harness.record`` turns any check
that saw a counted request into BLOCK: it did not observe what it would claim.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

LINEAR_API_URL = "https://api.linear.app/graphql"
LINEAR_TOKEN_URL = "https://api.linear.app/oauth/token"
ENV_CLIENT_ID = "KANBAN_MIRROR_CLIENT_ID"
ENV_CLIENT_SECRET = "KANBAN_MIRROR_CLIENT_SECRET"
ENV_TEAM_ID = "KANBAN_MIRROR_TEAM_ID"
REQUIRED_STATES = (
    "Triage",
    "Todo",
    "Ready",
    "Scheduled",
    "Running",
    "Blocked",
    "Review",
    "Done",
    "Archived",
)
BODY_PROBES = (10_000, 60_000, 100_000, 250_000)
TITLE_PROBES = (255, 1_000, 10_000)
READBACK_DELAYS = (0.0, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0)
VOCAB = (
    "amber",
    "birch",
    "cobalt",
    "dune",
    "ember",
    "fjord",
    "garnet",
    "harbor",
    "indigo",
    "juniper",
    "kestrel",
    "lagoon",
    "meadow",
    "nimbus",
    "orchid",
    "pebble",
    "quartz",
    "rowan",
    "sierra",
    "tundra",
    "umber",
    "violet",
    "willow",
    "xenon",
    "yarrow",
    "zephyr",
    "anchor",
    "beacon",
    "canyon",
    "delta",
)
PASS, FAIL, BLOCK = "PASS", "FAIL", "BLOCK"
STALE_HINT = re.compile(
    r"version|updatedat|precondition|ifunmodified|ifmatch|expected|etag|revision", re.I
)
METER_HEADER = re.compile(r"ratelimit|complexity", re.I)
# A provider error that is about the size of the input, as opposed to a rate
# limit, auth or service error (live: "Argument Validation Error", INVALID_INPUT).
SIZE_REJECTION = re.compile(r"validation|too long|too large|\blength\b", re.I)
NOT_FOUND = re.compile(r"not found", re.I)
# live: "conflict on insert of Issue"; the fake: "Entity already exists".
DUPLICATE = re.compile(r"conflict on insert|already exists", re.I)
ALREADY_ARCHIVED = re.compile(r"already archived", re.I)
SECRET_SHAPES = re.compile(
    r"(bearer\s+|access_token\W{1,4}|client_secret\W{1,4})[A-Za-z0-9._~+/=-]+", re.I
)

# Operation names are part of the contract with tests/live/fake_linear.py.
Q_TEAM = "query Team($id: String!) { team(id: $id) { id states(first: 100) { nodes { id name } } } }"
Q_ISSUE = (
    "query Issue($id: String!) { issue(id: $id) { id title description updatedAt archivedAt"
    " team { id } state { id name } } }"
)
Q_ISSUES_BY_TOKEN = (
    "query IssuesByToken($team: ID!, $tok: String!) { issues(first: 50, includeArchived: true,"
    " filter: { team: { id: { eq: $team } }, title: { contains: $tok } }) { nodes { id } } }"
)
Q_ISSUE_COMMENTS = "query IssueComments($id: String!) { issue(id: $id) { comments(first: 250) { nodes { id body } } } }"
Q_ISSUE_RELATIONS = (
    "query IssueRelations($id: String!) { issue(id: $id) { relations(first: 100)"
    " { nodes { id type relatedIssue { id } } } } }"
)
Q_COMMENT = "query Comment($id: String!) { comment(id: $id) { id body } }"
Q_RELATION = "query Relation($id: String!) { issueRelation(id: $id) { id type } }"
Q_UPDATE_INPUT = (
    'query UpdateInputShape { input: __type(name: "IssueUpdateInput") { inputFields { name } }'
    ' mutation: __type(name: "Mutation") { fields { name args { name } } } }'
)
M_ISSUE_CREATE = (
    "mutation IssueCreate($input: IssueCreateInput!) { issueCreate(input: $input)"
    " { success issue { id title updatedAt state { name } } } }"
)
M_ISSUE_UPDATE = (
    "mutation IssueUpdate($id: String!, $input: IssueUpdateInput!) { issueUpdate(id: $id, input: $input)"
    " { success issue { id title updatedAt state { name } } } }"
)
M_ISSUE_ARCHIVE = (
    "mutation IssueArchive($id: String!) { issueArchive(id: $id) { success } }"
)
M_COMMENT_CREATE = "mutation CommentCreate($input: CommentCreateInput!) { commentCreate(input: $input) { success comment { id } } }"
M_RELATION_CREATE = (
    "mutation RelationCreate($input: IssueRelationCreateInput!) { issueRelationCreate(input: $input)"
    " { success issueRelation { id } } }"
)
# Mutations whose top-level ``id`` variable names an issue.
ISSUE_ID_OPS = {"IssueUpdate", "IssueArchive"}
MUTATION_OPS = {
    "IssueCreate",
    "IssueUpdate",
    "IssueArchive",
    "CommentCreate",
    "RelationCreate",
}


class Blocked(Exception):
    """A capability the check needs is absent: the check reads BLOCK."""


class TeamPinViolation(Exception):
    """A mutation would touch a team or issue outside this run's pin."""


class LostResponse(Exception):
    """The local drop proxy discarded the reply; the request reached the provider."""


@dataclass
class Response:
    op: str
    status: int
    data: dict | None
    errors: list | None
    headers: dict[str, str]
    latency_s: float

    def error_excerpt(self) -> str:
        return json.dumps(self.errors)[:300] if self.errors else ""


def succeeded(r: Response, field_: str) -> bool:
    """A mutation counts as applied only on a ``success: true`` reply with no errors."""
    return not r.errors and bool(((r.data or {}).get(field_) or {}).get("success"))


@dataclass
class Check:
    name: str
    status: str
    evidence: dict = field(default_factory=dict)


def synthetic_text(n: int, seed: int = 0) -> str:
    """Exactly ``n`` chars of VOCAB words; never ends in whitespace."""
    out, size, i = [], 0, seed
    while size <= n:
        w = VOCAB[i % len(VOCAB)]
        out.append(w)
        size += len(w) + 1
        i += 1
    words = " ".join(out)[:n]
    return words[:-1] + "x" if words.endswith(" ") else words


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is returned as its own 3xx reply, never followed: following one would send
    the bearer token (or the client secret) to whatever host the redirect names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def http_post(
    url: str, body: bytes, headers: dict[str, str], timeout: float = 60.0
) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as resp:  # noqa: S310 - fixed https endpoint or loopback fake
            return (
                resp.status,
                {k.lower(): v for k, v in resp.headers.items()},
                resp.read(),
            )
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()


def mint_token(token_url: str, client_id: str, client_secret: str) -> str:
    form = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": "read,write",
    }).encode()
    status, _, raw = http_post(
        token_url, form, {"Content-Type": "application/x-www-form-urlencoded"}
    )
    try:
        token = json.loads(raw).get("access_token")
    except ValueError:
        token = None
    if status != 200 or not token:
        # Status only: the body of an odd reply may carry a token.
        raise Blocked(f"token mint returned HTTP {status} (body not shown)")
    return token


class LinearClient:
    def __init__(self, api_url: str, token: str, team_id: str):
        self.api_url, self._token, self.team_id = api_url, token, team_id
        # An issue id is owned only once a create is CONFIRMED (a success reply,
        # or a read-back by Harness.adopt showing the pinned team and this run's
        # marker). A supplied id whose reply was lost or rejected is a candidate.
        self.owned_issue_ids: list[str] = []
        self.candidate_issue_ids: list[str] = []
        self.secrets: list[str] = [token] if token else []
        self.meter: list[Response] = []
        # One line per request that did not end in a seen, successful reply (the rule).
        self.unexpected: list[str] = []

    def check_team_pin(self, op: str, variables: dict) -> None:
        """Refuse a mutation unless every team is the pinned one and every issue is ours."""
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
        if op in ISSUE_ID_OPS:
            issues.append(variables.get("id"))
        foreign_team = [t for t in teams if t != self.team_id]
        foreign_issue = [i for i in issues if i not in self.owned_issue_ids]
        if foreign_team or foreign_issue or not (teams or issues):
            raise TeamPinViolation(
                f"{op}: refused (teams off-pin={len(foreign_team)}, issues not created by this run="
                f"{len(foreign_issue)}, anchored={bool(teams or issues)})"
            )

    def call(
        self,
        op: str,
        query: str,
        variables: dict | None = None,
        drop_reply: bool = False,
        expect: re.Pattern | None = None,
    ) -> Response:
        variables = variables or {}
        # Fail closed: anything that is not plainly a query is pinned (a leading comment or
        # an anonymous operation must not slip a mutation past the team pin).
        mutation = not query.lstrip().startswith("query")
        if mutation:
            self.check_team_pin(op, variables)
            supplied = variables["input"].get("id") if op == "IssueCreate" else None
            if supplied and supplied not in self.candidate_issue_ids:
                self.candidate_issue_ids.append(supplied)
        body = json.dumps({
            "query": query,
            "variables": variables,
            "operationName": op,
        }).encode()
        t0 = time.monotonic()
        try:
            status, headers, raw = http_post(
                self.api_url,
                body,
                {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self._token}",
                },
            )
        except Exception as exc:
            self.unexpected.append(f"{op}: no reply ({type(exc).__name__})")
            raise
        latency = time.monotonic() - t0
        if drop_reply:
            raise LostResponse(op)
        try:
            payload = json.loads(raw)
        except ValueError:
            # Scrub the whole body before slicing: a cut through a secret defeats redaction.
            text = self.scrub(raw.decode(errors="replace"))
            payload = {"errors": [{"message": f"non-JSON HTTP {status}: {text[:200]}"}]}
        errors = payload.get("errors")
        if errors:  # redact before anything truncates or renders the error text
            errors = json.loads(self.scrub(json.dumps(errors)))
        resp = Response(op, status, payload.get("data"), errors, headers, latency)
        if resp.errors:
            miss = None if expect and expect.search(resp.error_excerpt()) else resp.error_excerpt()[:160]
        elif status != 200:
            miss = f"HTTP {status}"
        elif mutation and not any(
            isinstance(v, dict) and v.get("success") for v in (resp.data or {}).values()
        ):
            miss = "success=false"
        else:
            miss = None
        if miss:
            self.unexpected.append(f"{op}: {miss}")
        if op == "IssueCreate" and not resp.errors:
            created = (resp.data or {}).get("issueCreate") or {}
            got = created.get("issue") or {}
            if created.get("success") and got.get("id") and got["id"] not in self.owned_issue_ids:
                self.owned_issue_ids.append(got["id"])
        self.meter.append(resp)
        return resp

    def scrub(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, "<redacted>")
        return SECRET_SHAPES.sub(lambda m: m.group(1) + "<redacted>", text)


class CompletionFence:
    """Per-issue serialisation with a sequence fence advanced only on confirmed completion."""

    def __init__(self, client: LinearClient, readback: Callable):
        self.client, self.readback = client, readback
        self._locks: dict[str, threading.Lock] = {}
        self.fence: dict[str, int] = {}
        # The write whose outcome is unknown (reply lost, read-back inconclusive): (seq, title).
        # It may still land at any time, so the issue takes no other write until a read-back
        # shows it applied; only a retry of that same write may be sent meanwhile.
        self.pending: dict[str, tuple[int, str]] = {}

    def write(
        self, issue_id: str, seq: int, title: str, drop_reply: bool = False
    ) -> str:
        lock = self._locks.setdefault(issue_id, threading.Lock())
        with lock:
            if seq <= self.fence.get(issue_id, 0):
                return "refused-stale"
            held = self.pending.get(issue_id)
            if held and (seq, title) != held:
                if seq < held[0]:
                    return "refused-stale"
                if self.readback(issue_id, lambda i: i and i.get("title") == held[1])[0] is None:
                    return "refused-pending"  # the uncertain write could still overwrite this one
                self.fence[issue_id] = held[0]
                self.pending.pop(issue_id)
            try:
                r = self.client.call(
                    "IssueUpdate",
                    M_ISSUE_UPDATE,
                    {"id": issue_id, "input": {"title": title}},
                    drop_reply=drop_reply,
                )
                if not succeeded(r, "issueUpdate"):
                    return "provider-error"  # not confirmed: the fence does not move
                how = "reply"
            except (LostResponse, OSError):  # dropped reply or transport timeout: outcome unknown
                if (
                    self.readback(issue_id, lambda i: i and i.get("title") == title)[0]
                    is None
                ):
                    self.pending[issue_id] = (seq, title)
                    return "unconfirmed"
                how = "read-back"
            self.fence[issue_id] = seq
            self.pending.pop(issue_id, None)
            return f"applied-{how}"


class Harness:
    def __init__(
        self,
        client: LinearClient,
        *,
        readback_delays=READBACK_DELAYS,
        latency_samples: int = 50,
        sleep: Callable = time.sleep,
    ):
        self.c, self.delays, self.samples, self.sleep = (
            client,
            readback_delays,
            latency_samples,
            sleep,
        )
        self.run_tag = uuid.uuid4().hex[:8]
        self.checks: list[Check] = []
        self.states: dict[str, str] = {}
        self._n = 0
        # Markers of creates sent with no reply (timeout): the issue may exist with no known id.
        self.unresolved_tokens: set[str] = set()

    # ---------------------------------------------------------------- helpers
    def _title(self) -> tuple[str, str]:
        self._n += 1
        tok = f"[{self.run_tag}-{self._n}]"
        return (
            f"{VOCAB[self._n % len(VOCAB)]} {VOCAB[(self._n * 7) % len(VOCAB)]} {tok}",
            tok,
        )

    def create_issue(self) -> str:
        title, tok = self._title()
        inp = {
            "teamId": self.c.team_id,
            "title": title,
            "stateId": self.states["Todo"],
            "description": synthetic_text(80, self._n),
        }
        self.unresolved_tokens.add(tok)
        r = self.c.call("IssueCreate", M_ISSUE_CREATE, {"input": inp})
        self.unresolved_tokens.discard(tok)  # a reply arrived: a confirmed id or a rejection
        if r.errors or not (r.data or {}).get("issueCreate", {}).get("success"):
            raise RuntimeError(f"issueCreate failed: {r.error_excerpt()}")
        iid = r.data["issueCreate"]["issue"]["id"]
        if (
            self.readback(iid, bool)[0] is None
        ):  # later checks read it back; wait out any visibility lag
            raise RuntimeError(f"created issue {iid} never became readable")
        return iid

    def _nodes_by_token(self, tok: str) -> list | None:
        """Issues in the pinned team whose title holds ``tok``; None when the lookup errored."""
        r = self.c.call("IssuesByToken", Q_ISSUES_BY_TOKEN, {"team": self.c.team_id, "tok": tok})
        issues = (r.data or {}).get("issues")
        return None if r.errors or issues is None else issues.get("nodes") or []

    def read_issue(self, issue_id: str) -> dict | None:
        return (self.c.call("Issue", Q_ISSUE, {"id": issue_id}, expect=NOT_FOUND).data or {}).get(
            "issue"
        )

    def classify(self, issue_id: str) -> str:
        """ours | foreign | absent | unresolved. Owns the id only when it reads back as ours."""
        r = self.c.call("Issue", Q_ISSUE, {"id": issue_id}, expect=NOT_FOUND)
        got = (r.data or {}).get("issue")
        if not got:
            # Only a not-found reply is absence; a rate-limit or service error proves nothing.
            return "absent" if not r.errors or NOT_FOUND.search(r.error_excerpt()) else "unresolved"
        ours = (got.get("team") or {}).get("id") == self.c.team_id and (
            f"[{self.run_tag}-" in (got.get("title") or "")
        )
        if ours and issue_id not in self.c.owned_issue_ids:
            self.c.owned_issue_ids.append(issue_id)
        return "ours" if ours else "foreign"

    def adopt(self, issue_id: str) -> bool:
        """Own a candidate id only if a read-back shows the pinned team AND this run's marker."""
        return self.classify(issue_id) == "ours"

    def readback(
        self, key: str, ok: Callable, reader: Callable | None = None
    ) -> tuple[Any, float | None]:
        """Re-read until ``ok`` holds; returns (value, seconds waited) or (None, None)."""
        reader = reader or self.read_issue
        waited = 0.0
        for d in self.delays:
            self.sleep(d)
            waited += d
            val = reader(key)
            if ok(val):
                return val, waited
        return None, None

    def read_when(self, issue_id: str, ok: Callable) -> dict:
        """The issue once ``ok`` holds, else its last read. Live: a read straight after a
        confirmed write can still return the row from before it, so one read proves nothing."""
        got, _ = self.readback(issue_id, lambda g: bool(g) and ok(g))
        return got or self.read_issue(issue_id) or {}

    def record(
        self, name: str, fn: Callable[[], tuple[str, dict]], since: int | None = None
    ) -> Check:
        mark = len(self.c.unexpected) if since is None else since
        try:
            status, ev = fn()
        except Blocked as exc:
            status, ev = BLOCK, {"reason": self.c.scrub(str(exc))}
        except Exception as exc:  # noqa: BLE001 - one broken check must not hide the others
            status, ev = (
                FAIL,
                {"error": self.c.scrub(f"{type(exc).__name__}: {exc}")[:400]},
            )
        missed = self.c.unexpected[mark:]
        if missed:  # the rule: a request this check made was not answered, so it concludes nothing
            status, ev = BLOCK, {**ev, "not_observed": missed[:5], "requests_not_observed": len(missed)}
        chk = Check(name, status, json.loads(self.c.scrub(json.dumps(ev))))
        self.checks.append(chk)
        return chk

    def status(self, name: str) -> str | None:
        return next((c.status for c in self.checks if c.name == name), None)

    # ------------------------------------------------------------------ setup
    def setup(self) -> bool:
        def run():
            team = (self.c.call("Team", Q_TEAM, {"id": self.c.team_id}).data or {}).get(
                "team"
            )
            if not team:
                raise Blocked("pinned team not readable with this token")
            by_name = {s["name"]: s["id"] for s in team["states"]["nodes"]}
            missing = [s for s in REQUIRED_STATES if s not in by_name]
            if missing:
                return FAIL, {"missing_states": missing}
            self.states = {s: by_name[s] for s in REQUIRED_STATES}
            return PASS, {"states_resolved": len(self.states), "run_tag": self.run_tag}

        return self.record("setup.states", run).status == PASS

    # -------------------------------------------------- 1+2 identity / lost
    def _identity(self, kind: str, lost: bool) -> tuple[str, dict]:
        if lost and self.status(f"identity.{kind}") != PASS:
            # Without a proven caller id a dropped reply leaves an untraceable record: do not send.
            raise Blocked(
                f"needs caller-supplied ids (identity.{kind} is {self.status(f'identity.{kind}')})"
            )
        sid = str(uuid.uuid4())
        ev: dict = {"supplied_id": sid, "reply_dropped": lost}
        tok = None
        if kind == "issue":
            title, tok = self._title()
            inp = {
                "id": sid,
                "teamId": self.c.team_id,
                "title": title,
                "stateId": self.states["Todo"],
            }
            op, q, var, reader, field_ = (
                "IssueCreate",
                M_ISSUE_CREATE,
                {"input": inp},
                self.read_issue,
                "issueCreate",
            )

            def count():
                return len(self._nodes_by_token(tok) or [])

        else:
            parent = self.create_issue()
            if kind == "comment":
                marker = f"{VOCAB[3]} {self.run_tag} {sid[:8]}"
                var = {"input": {"id": sid, "issueId": parent, "body": marker}}
                op, q, field_ = "CommentCreate", M_COMMENT_CREATE, "commentCreate"

                def reader(i):
                    return (
                        self.c.call("Comment", Q_COMMENT, {"id": i}, expect=NOT_FOUND).data or {}
                    ).get("comment")

                def count():  # an errored lookup is counted by the client: BLOCK
                    r = self.c.call("IssueComments", Q_ISSUE_COMMENTS, {"id": parent})
                    nodes = (((r.data or {}).get("issue") or {}).get("comments") or {}).get("nodes")
                    return sum(marker in (n.get("body") or "") for n in nodes or [])

            else:
                other = self.create_issue()
                var = {
                    "input": {
                        "id": sid,
                        "issueId": parent,
                        "relatedIssueId": other,
                        "type": "related",
                    }
                }
                op, q, field_ = (
                    "RelationCreate",
                    M_RELATION_CREATE,
                    "issueRelationCreate",
                )

                def reader(i):
                    return (
                        self.c.call("Relation", Q_RELATION, {"id": i}, expect=NOT_FOUND).data or {}
                    ).get("issueRelation")

                def count():
                    r = self.c.call("IssueRelations", Q_ISSUE_RELATIONS, {"id": parent})
                    nodes = (((r.data or {}).get("issue") or {}).get("relations") or {}).get("nodes")
                    return sum((n.get("relatedIssue") or {}).get("id") == other for n in nodes or [])

        if tok:
            self.unresolved_tokens.add(tok)
        try:
            first = self.c.call(op, q, var, drop_reply=lost)
            self.unresolved_tokens.discard(tok)  # a reply arrived
            if first.errors:
                raise Blocked(
                    f"{op} with caller id rejected: {first.error_excerpt()}"
                )
            node = next(
                (
                    v
                    for v in ((first.data or {}).get(field_) or {}).values()
                    if isinstance(v, dict)
                ),
                {},
            )
            if node.get("id") != sid:
                raise Blocked(f"{op} ignored the caller id (returned {node.get('id')})")
            ev["first"] = "applied (reply seen)"
        except LostResponse:
            ev["first"] = "reply dropped by local proxy"
        found, waited = self.readback(
            sid, lambda v: bool(v and v.get("id") == sid), reader
        )
        if found is None:
            if lost:
                return FAIL, {
                    **ev,
                    "readback": f"absent after {sum(self.delays)}s; absence is not evidence of"
                    " non-application",
                }
            raise Blocked(f"{op}: record not readable by the caller id")
        ev["readback_delay_s"] = round(waited, 3)
        if kind == "issue" and lost:
            if not self.adopt(sid):
                return FAIL, {**ev, "adopt": "read-back lacks the pinned team or this run's marker"}
            self.unresolved_tokens.discard(tok)
        dup = self.c.call(op, q, var, expect=DUPLICATE)
        # Inspect any returned id even on an error reply: an error does not prove no side effect.
        dup_node = next(
            (v for v in ((dup.data or {}).get(field_) or {}).values() if isinstance(v, dict)),
            {},
        )
        if dup_node.get("id") not in (None, sid):
            return FAIL, {**ev, "duplicate": f"accepted as a NEW record {dup_node['id']}"}
        ev["duplicate"] = (
            "rejected: " + dup.error_excerpt()[:200] if dup.errors else "accepted as no-op"
        )
        # A second record may surface late, rejected or not: count across the window, keep the max.
        samples = []
        for d in self.delays:
            self.sleep(d)
            samples.append(count())
        n = max(samples, default=0)
        ev["records_with_marker"], ev["count_samples"] = n, samples
        return (PASS if n == 1 else FAIL), ev

    # ------------------------------------------------------------ 3 ordering
    def check_ordering(self) -> None:
        iid = self.create_issue()

        def overlapping():
            a, b = f"{VOCAB[10]} alpha", f"{VOCAB[11]} beta"
            barrier, stamps = threading.Barrier(2), {}

            def send(t):
                barrier.wait()
                try:
                    r = self.c.call("IssueUpdate", M_ISSUE_UPDATE, {"id": iid, "input": {"title": t}})
                    stamps[t[:12]] = (((r.data or {}).get("issueUpdate") or {}).get("issue") or {}).get("updatedAt")
                except Exception:  # noqa: BLE001 - the client counted it; the check reads BLOCK
                    pass

            ts = [threading.Thread(target=send, args=(t,)) for t in (a, b)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            final = self.read_when(iid, lambda g: g.get("title") in (a, b)).get("title")
            ev = {"final_title": final, "reply_updatedAt": stamps}
            return (PASS if final in (a, b) else FAIL), ev

        def late():
            new, old = f"{VOCAB[12]} newer", f"{VOCAB[13]} older"
            for t in (new, old):
                self.c.call("IssueUpdate", M_ISSUE_UPDATE, {"id": iid, "input": {"title": t}})
            self.read_when(iid, lambda g: g.get("title") in (new, old))
            self.sleep(max(self.delays[:4]))  # let a lagging read catch up before naming the winner
            final = (self.read_issue(iid) or {}).get("title")
            if final not in (new, old):
                return FAIL, {"final_title": final}
            return PASS, {"winner": "old (last writer wins)" if final == old else "new"}

        def stale_rejection():
            shape = self.c.call("UpdateInputShape", Q_UPDATE_INPUT).data or {}
            fields = [
                f["name"] for f in ((shape.get("input") or {}).get("inputFields") or [])
            ]
            muts = (shape.get("mutation") or {}).get("fields") or []
            args = next(
                (
                    [a["name"] for a in m["args"]]
                    for m in muts
                    if m["name"] == "issueUpdate"
                ),
                [],
            )
            hits = [n for n in fields + args if STALE_HINT.search(n)]
            if not fields:
                raise Blocked("IssueUpdateInput not introspectable")
            raise Blocked(
                f"no proven stale-write precondition; candidates={hits or 'none'} among {len(fields)} input"
                f" fields + issueUpdate args {args}. Sender must serialise per issue and fence on completion."
            )

        def fence():
            f = CompletionFence(self.c, lambda i, ok: self.readback(i, ok))
            newer = f.write(iid, 2, f"{VOCAB[14]} fenced two")
            stale = f.write(iid, 1, f"{VOCAB[15]} fenced one")
            lost = f.write(iid, 3, f"{VOCAB[16]} fenced three", drop_reply=True)
            final = self.read_when(iid, lambda g: g.get("title") == f"{VOCAB[16]} fenced three").get("title")
            ev = {
                "seq2": newer,
                "delayed_seq1": stale,
                "seq3_reply_lost": lost,
                "final_title": final,
            }
            ok = (
                newer.startswith("applied")
                and stale == "refused-stale"
                and lost == "applied-read-back"
                and final == f"{VOCAB[16]} fenced three"
            )
            return (PASS if ok else FAIL), ev

        self.record("ordering.overlapping", overlapping)
        self.record("ordering.late_old_write", late)
        self.record("ordering.stale_write_rejection", stale_rejection)
        self.record("ordering.completion_fence", fence)

    # -------------------------------------------------------- 4 idempotency
    def check_idempotent(self) -> None:
        def update():
            iid = self.create_issue()
            t = f"{VOCAB[17]} same twice"
            rs, reads = [], []
            for _ in (1, 2):  # each update read back before the next is sent
                rs.append(
                    self.c.call("IssueUpdate", M_ISSUE_UPDATE, {"id": iid, "input": {"title": t}})
                )
                reads.append(self.read_when(iid, lambda g: g.get("title") == t).get("title"))
            ev = {
                "readbacks": reads,
                "updatedAt": [
                    (((r.data or {}).get("issueUpdate") or {}).get("issue") or {}).get("updatedAt")
                    for r in rs
                ],
            }
            return (PASS if reads == [t, t] else FAIL), ev

        def archive():
            iid = self.create_issue()
            r1 = self.c.call("IssueArchive", M_ISSUE_ARCHIVE, {"id": iid})
            a1 = self.read_when(iid, lambda g: g.get("archivedAt")).get("archivedAt")
            r2 = self.c.call("IssueArchive", M_ISSUE_ARCHIVE, {"id": iid}, expect=ALREADY_ARCHIVED)
            a2 = self.read_when(iid, lambda g: g.get("archivedAt")).get("archivedAt")
            ev = {
                "repeat": r2.error_excerpt()[:200] or "ok",
                "archivedAt": [a1, a2],
                "delete": "not exercised: the mirror archives, never deletes",
            }
            return (PASS if not r1.errors and a1 and a1 == a2 else FAIL), ev

        self.record("idempotent.update", update)
        self.record("idempotent.archive", archive)

    # -------------------------------------------------------------- 5 bounds
    def check_bounds(self) -> None:
        iid = self.create_issue()

        def probe(sizes, send, read):
            rows, worst = [], PASS
            for n in sizes:
                text = synthetic_text(n, n)
                r = send(text)
                if r.errors:
                    # Only a size diagnostic gets here uncounted (expect=SIZE_REJECTION). It is a
                    # limit only if a smaller size round-tripped in this probe.
                    size = any(row.get("exact") for row in rows)
                    rows.append({
                        "chars": n,
                        "accepted": False,
                        "size_rejection": size,
                        "rejection": r.error_excerpt()[:200],
                    })
                    if not size and worst == PASS:
                        worst = BLOCK
                    continue
                back = read(r) or ""
                exact = back == text
                worst = worst if exact else FAIL
                rows.append({
                    "chars": n,
                    "accepted": True,
                    "readback_chars": len(back),
                    "exact": exact,
                })
            best = max((r["chars"] for r in rows if r.get("exact")), default=0)
            return worst, {"max_exact_roundtrip": best, "probes": rows}

        def upd(fieldname):
            return lambda t: self.c.call(
                "IssueUpdate",
                M_ISSUE_UPDATE,
                {"id": iid, "input": {fieldname: t}},
                expect=SIZE_REJECTION,
            )

        def comment(t):
            return self.c.call(
                "CommentCreate",
                M_COMMENT_CREATE,
                {"input": {"issueId": iid, "body": t}},
                expect=SIZE_REJECTION,
            )

        def read_comment(r):
            cid = (
                ((r.data or {}).get("commentCreate") or {}).get("comment") or {}
            ).get("id")
            got, _ = self.readback(
                cid,
                bool,
                lambda i: (
                    self.c.call("Comment", Q_COMMENT, {"id": i}, expect=NOT_FOUND).data or {}
                ).get("comment"),
            )
            return (got or {}).get("body")

        self.record(
            "bounds.description",
            lambda: probe(
                BODY_PROBES,
                upd("description"),
                lambda r: self.read_issue(iid)["description"],
            ),
        )
        self.record("bounds.comment", lambda: probe(BODY_PROBES, comment, read_comment))
        self.record(
            "bounds.title",
            lambda: probe(
                TITLE_PROBES, upd("title"), lambda r: self.read_issue(iid)["title"]
            ),
        )

    # -------------------------------------------------------------- 6 states
    def check_states(self) -> None:
        def run():
            iid = self.create_issue()
            seen = {}
            for name in (*REQUIRED_STATES, "Todo"):
                self.c.call(
                    "IssueUpdate",
                    M_ISSUE_UPDATE,
                    {"id": iid, "input": {"stateId": self.states[name]}},
                )
                got = (self.read_when(iid, lambda g: (g.get("state") or {}).get("name") == name).get("state") or {}).get("name")
                seen[name if name not in seen else f"{name} (back from Archived)"] = got
            ok = all(k.split(" ")[0] == v for k, v in seen.items())
            return (PASS if ok else FAIL), {"set_to_readback": seen}

        self.record("status.mapping", run)

    # -------------------------------------------------------------- 7 quotas
    def check_quotas(self) -> None:
        def latency():
            iid = self.create_issue()
            lat = [
                self.c.call(
                    "IssueUpdate",
                    M_ISSUE_UPDATE,
                    {"id": iid, "input": {"title": synthetic_text(24, i)}},
                ).latency_s
                for i in range(self.samples)
            ]
            if len(lat) < 2:
                raise Blocked(f"only {len(lat)} mutations")
            q = statistics.quantiles(lat, n=20, method="inclusive")
            return PASS, {
                "samples": len(lat),
                "p50_ms": round(statistics.median(lat) * 1000, 1),
                "p95_ms": round(q[18] * 1000, 1),
            }

        def headers():
            seen = {}
            for r in self.c.meter:
                seen.update({
                    k: v for k, v in r.headers.items() if METER_HEADER.search(k)
                })
            if not seen:
                raise Blocked("no rate-limit or complexity headers on any response")
            return PASS, {"last_seen": seen}

        def cost():
            per_op: dict[str, list] = {}
            for r in self.c.meter:
                if r.op in MUTATION_OPS and "x-complexity" in r.headers:
                    per_op.setdefault(r.op, []).append(r.headers["x-complexity"])
            if not per_op:
                raise Blocked(
                    "no X-Complexity header: per-mutation cost not measurable"
                )
            return PASS, {op: sorted(set(v)) for op, v in per_op.items()}

        self.record("quotas.latency", latency)
        self.record("quotas.headers", headers)
        self.record("quotas.cost", cost)

    # ------------------------------------------------------------- 8 cleanup
    def cleanup(self) -> None:
        def run():
            rows, bad, unresolved = [], [], []
            # A create with no confirmed outcome (reply lost or timed out) may still land:
            # re-read it after the longest read-back delay, by its proposed id or its marker.
            open_ids = [i for i in self.c.candidate_issue_ids if i not in self.c.owned_issue_ids]
            if open_ids or self.unresolved_tokens:
                self.sleep(max(self.delays))
            for tok in sorted(self.unresolved_tokens):
                nodes = self._nodes_by_token(tok)
                if not nodes:
                    unresolved.append(tok)
                open_ids += [n["id"] for n in nodes or [] if n["id"] not in open_ids]
            for cid in open_ids:
                if cid in self.c.owned_issue_ids:
                    continue
                how = self.classify(cid)  # owns it only if it reads back as ours
                if how == "unresolved":
                    unresolved.append(cid)
                elif how != "ours":
                    rows.append({"id": cid, "note": f"proposed id {how}; untouched"})
            def tried(*args, **kw):
                try:
                    return self.c.call(*args, **kw)
                except Exception:  # noqa: BLE001 - counted by the client (BLOCK); keep archiving
                    return None

            for iid in list(self.c.owned_issue_ids):
                tried(
                    "IssueUpdate",
                    M_ISSUE_UPDATE,
                    {"id": iid, "input": {"stateId": self.states["Archived"]}},
                )
                tried("IssueArchive", M_ISSUE_ARCHIVE, {"id": iid}, expect=ALREADY_ARCHIVED)

                def settled(i):  # live: a read right after the archive can still show the old row
                    rd = tried("Issue", Q_ISSUE, {"id": i}, expect=NOT_FOUND)
                    return ((rd.data if rd else None) or {}).get("issue") or {}

                def is_archived(g):
                    return bool(g.get("archivedAt")) and (g.get("state") or {}).get("name") == "Archived"

                got, waited = self.readback(iid, is_archived, settled)
                got = got or settled(iid)
                row = {
                    "id": iid,
                    "state": (got.get("state") or {}).get("name"),
                    "archivedAt": got.get("archivedAt"),
                    "visible_after_s": waited,
                }
                rows.append(row)
                if not row["archivedAt"] or row["state"] != "Archived":
                    bad.append(iid)
            ev = {"issues": rows, "not_archived": bad, "unresolved": unresolved}
            return (BLOCK if unresolved else FAIL if bad else PASS), ev

        self.record("cleanup.archived", run)

    # ---------------------------------------------------------------- driver
    def _group(self, name: str, fn: Callable[[], None]) -> None:
        """Probe setup outside record() (a shared issue) fails as one named check."""
        mark = len(self.c.unexpected)
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - report it and keep going to cleanup
            msg = self.c.scrub(f"{type(exc).__name__}: {exc}")[:400]  # scrub before truncating
            self.record(f"{name}.setup", lambda: (FAIL, {"error": msg}), since=mark)

    def run_all(self) -> list[Check]:
        try:
            if self.setup():
                for kind in ("issue", "comment", "relation"):
                    self.record(
                        f"identity.{kind}", lambda k=kind: self._identity(k, lost=False)
                    )
                    self.record(
                        f"lost_response.{kind}", lambda k=kind: self._identity(k, lost=True)
                    )
                self._group("ordering", self.check_ordering)
                self._group("idempotent", self.check_idempotent)
                self._group("bounds", self.check_bounds)
                self._group("status", self.check_states)
                self._group("quotas", self.check_quotas)
        finally:
            self.cleanup()
        return self.checks

    def verdict(self) -> tuple[str, list[str]]:
        unproved = [c.name for c in self.checks if c.status != PASS]
        if self.status("ordering.stale_write_rejection") == PASS:
            how = "provider rejection"
        elif all(
            self.status(n) == PASS
            for n in (
                "identity.issue",
                "lost_response.issue",
                "ordering.completion_fence",
            )
        ):
            how = "completion fencing"
        else:
            how = "NOT PROVEN"
        return f"ORDERED WRITES SAFE BY {how}", unproved


def render(checks: list[Check], verdict: str, unproved: list[str]) -> str:
    lines = [
        f"CHECK {c.name} {c.status} {json.dumps(c.evidence, sort_keys=True)}"
        for c in checks
    ]
    lines.append(f"VERDICT: {verdict}")
    lines.append(f"UNPROVED: {', '.join(unproved) if unproved else 'none'}")
    return "\n".join(lines)


EPILOG = f"""\
How the operator runs it (never a worker; never CI):
  {ENV_CLIENT_ID}=... {ENV_CLIENT_SECRET}=... {ENV_TEAM_ID}=... \\
    python -m tests.live.linear_contract --json linear-contract.json

The token is minted with the client-credentials grant at {LINEAR_TOKEN_URL}
and never printed. Every mutation is pinned to {ENV_TEAM_ID} or to an issue
this run created. Only synthetic text is sent. Every issue the run creates is
moved to the Archived state and archived; the cleanup check lists them.
Exit code: 0 all PASS, 1 any FAIL, 2 any BLOCK (missing credentials included).
Attach the printed report (or the --json file) to the kanban card.
"""


def main(
    argv: list[str] | None = None,
    *,
    api_url: str = LINEAR_API_URL,
    token_url: str = LINEAR_TOKEN_URL,
    readback_delays=READBACK_DELAYS,
    out=None,
) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(
        prog="python -m tests.live.linear_contract",
        epilog=EPILOG,
        description="Live provider-contract harness for Linear (kanban mirror S2-A).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--json", metavar="PATH", help="also write the report as JSON")
    ap.add_argument(
        "--latency-samples",
        type=int,
        default=50,
        help="synthetic mutations for p50/p95 (default 50)",
    )
    args = ap.parse_args(argv)
    env = {
        k: os.environ.get(k, "")
        for k in (ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_TEAM_ID)
    }
    missing = [k for k, v in env.items() if not v]
    if missing:
        print(
            f"CHECK credentials BLOCK {json.dumps({'missing_env': missing})}", file=out
        )
        print("VERDICT: ORDERED WRITES SAFE BY NOT PROVEN", file=out)
        print("UNPROVED: all (no live run)", file=out)
        return 2
    try:
        token = mint_token(token_url, env[ENV_CLIENT_ID], env[ENV_CLIENT_SECRET])
    except Blocked as exc:
        print(f"CHECK credentials BLOCK {json.dumps({'reason': str(exc)})}", file=out)
        print("VERDICT: ORDERED WRITES SAFE BY NOT PROVEN", file=out)
        return 2
    client = LinearClient(api_url, token, env[ENV_TEAM_ID])
    client.secrets.append(env[ENV_CLIENT_SECRET])
    h = Harness(
        client,
        readback_delays=readback_delays,
        latency_samples=args.latency_samples,
    )
    checks = h.run_all()
    verdict, unproved = h.verdict()
    print(render(checks, verdict, unproved), file=out)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "run_tag": h.run_tag,
                    "checks": [c.__dict__ for c in checks],
                    "verdict": verdict,
                    "unproved": unproved,
                },
                fh,
                indent=2,
            )
    statuses = {c.status for c in checks}
    return 1 if FAIL in statuses else 2 if BLOCK in statuses else 0


if __name__ == "__main__":
    sys.exit(main())
