"""Loopback fake of the slice of Linear's API that tests/live/linear_contract.py uses.

Dispatches on the harness's GraphQL operation names, not a GraphQL parser.
Behaviour modelled on purpose (each switchable so a test can remove it):
  caller_ids        honour a caller-supplied id on create; duplicate id -> error
                    (an issue or comment id that is not a version-4 UUID is refused the way
                    the provider refuses it: HTTP 200, "Argument Validation Error", data null)
  visibility_lag_s  an applied create becomes readable only after this delay
  hidden_reads      an applied create is missing from its first N reads (no clock)
  meter_headers     rate-limit / complexity headers on every response
The mirror sender's reconcile reads (``MirrorIssues``: every issue carrying a marker in any team,
paginated; ``MirrorDetail``: comments and relations of a batch of issues, each child list paged by
``child_page``, continued with ``MoreComments`` / ``MoreRelations``) and its repair writes
(unarchive, comment update) are modelled the same way. A relation created without a caller id
that duplicates a live one (same issues, same type) is a no-op answering success, as measured.
Writes are last-writer-wins with no stale-write precondition, like the real
schema; bodies over ``max_body`` and titles over ``max_title`` are rejected.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATES = (
    "Backlog",
    "Triage",
    "Todo",
    "Ready",
    "Scheduled",
    "Running",
    "Blocked",
    "Review",
    "Done",
    "Archived",
    "Canceled",
)
COST = {
    "IssueCreate": 10,
    "IssueUpdate": 10,
    "IssueArchive": 5,
    "CommentCreate": 10,
    "RelationCreate": 10,
    "IssueUnarchive": 5,
    "CommentUpdate": 10,
}


# Measured live: the provider's create accepts only a version-4 shaped caller id.
_V4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I)


def _err(msg: str) -> list:
    return [{"message": msg, "extensions": {"code": "INVALID_INPUT"}}]


def _bad_id(inp: dict) -> list | None:
    """The provider's refusal of a caller id that is not a version-4 UUID (data null)."""
    sid = inp.get("id")
    if sid is None or _V4.match(str(sid)):
        return None
    return [{"message": "Argument Validation Error",
             "extensions": {"code": "INVALID_INPUT", "userPresentableMessage": "id must be a UUID."}}]


class FakeLinear:
    def __init__(
        self,
        *,
        team_id: str,
        client_id: str,
        client_secret: str,
        caller_ids: bool = True,
        visibility_lag_s: float = 0.0,
        hidden_reads: int = 0,
        meter_headers: bool = True,
        max_body: int = 200_000,
        max_title: int = 255,
    ):
        self.team_id, self.client_id, self.client_secret = (
            team_id,
            client_id,
            client_secret,
        )
        self.caller_ids, self.lag, self.meter_headers = (
            caller_ids,
            visibility_lag_s,
            meter_headers,
        )
        self.max_body, self.max_title = max_body, max_title
        self.hidden_reads = hidden_reads
        self.token = "fake-" + uuid.uuid4().hex
        self.states = {name: f"state-{name.lower()}" for name in STATES}
        self.issues: dict[str, dict] = {}
        self.comments: dict[str, dict] = {}
        self.relations: dict[str, dict] = {}
        self.child_page = {"comments": 200, "relations": 50}
        self.mutations: list[tuple[str, dict]] = []
        self.remaining = 5000
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

    # -------------------------------------------------------------- lifecycle
    def __enter__(self) -> "FakeLinear":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                status, body, extra = fake._handle(self.path, self.headers, raw)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in extra.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def api_url(self) -> str:
        return self.base + "/graphql"

    @property
    def token_url(self) -> str:
        return self.base + "/oauth/token"

    # --------------------------------------------------------------- routing
    def _handle(self, path, headers, raw):
        if path == "/oauth/token":
            form = dict(urllib.parse.parse_qsl(raw.decode()))
            if (
                form.get("grant_type"),
                form.get("client_id"),
                form.get("client_secret"),
            ) != ("client_credentials", self.client_id, self.client_secret):
                return 401, {"error": "invalid_client"}, {}
            return (
                200,
                {
                    "access_token": self.token,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
                {},
            )
        if headers.get("Authorization") != f"Bearer {self.token}":
            return 401, {"errors": _err("authentication required")}, {}
        req = json.loads(raw)
        op = req["operationName"]
        with self._lock:
            if req["query"].lstrip().startswith("mutation"):
                self.mutations.append((op, req.get("variables") or {}))
            data, errors = getattr(self, f"_op_{op}")(req.get("variables") or {})
            self.remaining -= 1
        extra = {}
        if self.meter_headers:
            extra = {
                "X-RateLimit-Requests-Limit": "5000",
                "X-RateLimit-Requests-Remaining": str(self.remaining),
                "X-RateLimit-Requests-Reset": str(int(time.time() * 1000) + 3_600_000),
                "X-Complexity": str(COST.get(op, 1)),
            }
        return (
            200,
            ({"data": data, "errors": errors} if errors else {"data": data}),
            extra,
        )

    # -------------------------------------------------------------- helpers
    def _visible(self, rec):
        if rec and rec.get("_hide", 0) > 0:
            rec["_hide"] -= 1
            return None
        return rec if rec and rec["_visible_at"] <= time.monotonic() else None

    def _new_id(self, store, supplied):
        if supplied and self.caller_ids:
            if supplied in store:
                return None
            return supplied
        return str(uuid.uuid4())

    def _stamp(self):
        return (
            time.strftime("%Y-%m-%dT%H:%M:%S.", time.gmtime())
            + f"{int(time.time() * 1000) % 1000:03d}Z"
        )

    def _issue_view(self, rec):
        state = next(n for n, i in self.states.items() if i == rec["stateId"])
        return {
            "id": rec["id"],
            "title": rec["title"],
            "description": rec["description"],
            "updatedAt": rec["updatedAt"],
            "archivedAt": rec["archivedAt"],
            "team": {"id": rec["teamId"]},
            "state": {"id": rec["stateId"], "name": state},
        }

    def _bounds(self, inp):
        if (
            len(inp.get("description") or "") > self.max_body
            or len(inp.get("body") or "") > self.max_body
        ):
            return _err("Argument Validation Error: body too long")
        if len(inp.get("title") or "") > self.max_title:
            return _err("Argument Validation Error: title too long")
        return None

    # ------------------------------------------------------------- queries
    def _op_Team(self, v):
        if v["id"] != self.team_id:
            return {"team": None}, _err("Entity not found")
        return {
            "team": {
                "id": self.team_id,
                "states": {
                    "nodes": [{"id": i, "name": n} for n, i in self.states.items()]
                },
            }
        }, None

    def _op_Issue(self, v):
        rec = self._visible(self.issues.get(v["id"]))
        return (
            ({"issue": self._issue_view(rec)}, None)
            if rec
            else ({"issue": None}, _err("Entity not found"))
        )

    def _op_IssuesByToken(self, v):
        nodes = [
            {"id": r["id"]}
            for r in self.issues.values()
            if self._visible(r) and r["teamId"] == v["team"] and v["tok"] in r["title"]
        ]
        return {"issues": {"nodes": nodes}}, None

    def _op_IssueComments(self, v):
        nodes = [
            {"id": c["id"], "body": c["body"]}
            for c in self.comments.values()
            if self._visible(c) and c["issueId"] == v["id"]
        ]
        return {"issue": {"comments": {"nodes": nodes}}}, None

    def _op_IssueRelations(self, v):
        nodes = [
            {
                "id": r["id"],
                "type": r["type"],
                "relatedIssue": {"id": r["relatedIssueId"]},
            }
            for r in self.relations.values()
            if self._visible(r) and r["issueId"] == v["id"]
        ]
        return {"issue": {"relations": {"nodes": nodes}}}, None

    def _op_Comment(self, v):
        c = self._visible(self.comments.get(v["id"]))
        return (
            ({"comment": {"id": c["id"], "body": c["body"]}}, None)
            if c
            else ({"comment": None}, _err("Entity not found"))
        )

    def _op_Relation(self, v):
        r = self._visible(self.relations.get(v["id"]))
        return (
            ({"issueRelation": {"id": r["id"], "type": r["type"]}}, None)
            if r
            else ({"issueRelation": None}, _err("Entity not found"))
        )

    def _op_UpdateInputShape(self, v):
        fields = [
            "title",
            "description",
            "stateId",
            "assigneeId",
            "priority",
            "labelIds",
            "teamId",
        ]
        return {
            "input": {"inputFields": [{"name": f} for f in fields]},
            "mutation": {
                "fields": [
                    {"name": "issueUpdate", "args": [{"name": "id"}, {"name": "input"}]}
                ]
            },
        }, None

    # ----------------------------------------------------------- mutations
    def _op_IssueCreate(self, v):
        inp = v["input"]
        if inp["teamId"] != self.team_id:
            return {"issueCreate": None}, _err("team not found")
        if err := _bad_id(inp):
            return None, err
        if err := self._bounds(inp):
            return {"issueCreate": None}, err
        iid = self._new_id(self.issues, inp.get("id"))
        if iid is None:
            return {"issueCreate": None}, _err("Entity already exists")
        rec = {
            "id": iid,
            "teamId": inp["teamId"],
            "title": inp["title"],
            "description": inp.get("description", ""),
            "stateId": inp.get("stateId") or self.states["Backlog"],
            "updatedAt": self._stamp(),
            "archivedAt": None,
            "_visible_at": time.monotonic() + self.lag,
            "_hide": self.hidden_reads,
        }
        self.issues[iid] = rec
        return {
            "issueCreate": {
                "success": True,
                "issue": {
                    k: v
                    for k, v in self._issue_view(rec).items()
                    if k in ("id", "title", "updatedAt", "state")
                },
            }
        }, None

    def _op_IssueUpdate(self, v):
        rec = self.issues.get(v["id"])
        if not rec:
            return {"issueUpdate": None}, _err("Entity not found")
        if err := self._bounds(v["input"]):
            return {"issueUpdate": None}, err
        rec.update({
            k: val
            for k, val in v["input"].items()
            if k in ("title", "description", "stateId")
        })
        rec["updatedAt"] = self._stamp()
        view = self._issue_view(rec)
        return {
            "issueUpdate": {
                "success": True,
                "issue": {k: view[k] for k in ("id", "title", "updatedAt", "state")},
            }
        }, None

    def _op_IssueArchive(self, v):
        rec = self.issues.get(v["id"])
        if not rec:
            return {"issueArchive": None}, _err("Entity not found")
        if rec["archivedAt"]:
            return {"issueArchive": None}, _err("Issue is already archived")
        rec["archivedAt"] = self._stamp()
        return {"issueArchive": {"success": True}}, None

    def _op_CommentCreate(self, v):
        inp = v["input"]
        if inp["issueId"] not in self.issues:
            return {"commentCreate": None}, _err("Entity not found")
        if err := _bad_id(inp):
            return None, err
        if err := self._bounds(inp):
            return {"commentCreate": None}, err
        cid = self._new_id(self.comments, inp.get("id"))
        if cid is None:
            return {"commentCreate": None}, _err("Entity already exists")
        self.comments[cid] = {
            "id": cid,
            "issueId": inp["issueId"],
            "body": inp["body"],
            "_visible_at": time.monotonic() + self.lag,
            "_hide": self.hidden_reads,
        }
        return {"commentCreate": {"success": True, "comment": {"id": cid}}}, None

    def _op_RelationCreate(self, v):
        inp = v["input"]
        if (
            inp["issueId"] not in self.issues
            or inp["relatedIssueId"] not in self.issues
        ):
            return {"issueRelationCreate": None}, _err("Entity not found")
        same = [r["id"] for r in self.relations.values() if not inp.get("id") and (r["issueId"], r["type"],
                r["relatedIssueId"]) == (inp["issueId"], inp["type"], inp["relatedIssueId"])]
        if same:  # measured: a duplicate relation create is a no-op
            return {"issueRelationCreate": {"success": True, "issueRelation": {"id": same[0]}}}, None
        rid = self._new_id(self.relations, inp.get("id"))
        if rid is None:
            return {"issueRelationCreate": None}, _err("Entity already exists")
        self.relations[rid] = {
            "id": rid,
            "issueId": inp["issueId"],
            "relatedIssueId": inp["relatedIssueId"],
            "type": inp["type"],
            "_visible_at": time.monotonic() + self.lag,
            "_hide": self.hidden_reads,
        }
        return {
            "issueRelationCreate": {"success": True, "issueRelation": {"id": rid}}
        }, None

    # ------------------------------------------------- mirror sender reads
    def _op_MirrorIssues(self, v):
        rows = sorted(
            (r for r in self.issues.values()
             if self._visible(r) and v["marker"] in (r["description"] or "")),
            key=lambda r: r["id"],
        )
        start = int(v.get("after") or 0)
        page = rows[start:start + int(v["first"])]
        nodes = [self._issue_view(r) for r in page]
        more = start + len(page) < len(rows)
        return {"issues": {"nodes": nodes, "pageInfo": {
            "hasNextPage": more, "endCursor": str(start + len(page)) if more else None}}}, None

    def _children(self, iid, kind, after=None):
        if kind == "comments":
            rows = [{"id": c["id"], "body": c["body"]}
                    for c in self.comments.values() if c["issueId"] == iid and self._visible(c)]
        else:
            rows = [{"id": r["id"], "type": r["type"], "relatedIssue": {"id": r["relatedIssueId"]}}
                    for r in self.relations.values() if r["issueId"] == iid and self._visible(r)]
        start, n = int(after or 0), self.child_page[kind]
        more = start + n < len(rows)
        return {"nodes": rows[start:start + n],
                "pageInfo": {"hasNextPage": more, "endCursor": str(start + n) if more else None}}

    def _op_MirrorDetail(self, v):
        nodes = []
        for iid in v["ids"]:
            rec = self._visible(self.issues.get(iid))
            if not rec:
                continue
            nodes.append({"id": iid, "team": {"id": rec["teamId"]},
                          "comments": self._children(iid, "comments"),
                          "relations": self._children(iid, "relations")})
        return {"issues": {"nodes": nodes}}, None

    def _op_MoreComments(self, v):
        return {"issue": {"comments": self._children(v["id"], "comments", v.get("after"))}}, None

    def _op_MoreRelations(self, v):
        return {"issue": {"relations": self._children(v["id"], "relations", v.get("after"))}}, None

    # ------------------------------------------------ mirror sender repairs
    def _op_IssueUnarchive(self, v):
        rec = self.issues.get(v["id"])
        if not rec:
            return {"issueUnarchive": None}, _err("Entity not found")
        rec["archivedAt"] = None
        return {"issueUnarchive": {"success": True}}, None

    def _op_CommentUpdate(self, v):
        c = self.comments.get(v["id"])
        if not c:
            return {"commentUpdate": None}, _err("Entity not found")
        if err := self._bounds(v["input"]):
            return {"commentUpdate": None}, err
        c["body"] = v["input"]["body"]
        return {"commentUpdate": {"success": True}}, None
