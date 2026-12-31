"""Linear's GraphQL as recorded in-process fakes: shared by the ``test_kanban_linear_*`` suites and
``scripts/linear_rehearse.py``. A fake's ``post`` takes the place of ``linear_client.http_post``: no network.
"""
from __future__ import annotations

import copy
import json
import math
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

TEAM, OTHER_TEAM, ORG, ME, PERSON = "team-kan", "team-elsewhere", "org-synthetic", "user-app", "user-person"
NS = "sandbox-linear-w1"
STATES = ("Backlog", "Triage", "Todo", "Scheduled", "Ready", "Running", "Blocked", "Review", "Done", "Archived")
# t_721ce4c3: the two limits Linear puts on one issue's comments, with its own words, as read live on 2026-12-25. Both
# answers were HTTP 200, named only the first refused alias and carried ``data: null``.
ISSUE_COMMENTS = 2000
COMMENT_RATE = (200, 60.0)   # creates per issue, seconds
TOO_MANY = "An issue can have a maximum of 2000 comments. This quota is enforced to keep the workspace fast."
TOO_FAST = {"message": "ratelimit exceeded", "extensions": {
    "type": "ratelimited", "code": "RATELIMITED", "statusCode": 429, "userError": True,
    "userPresentableMessage": "Too many comments are being created on this issue. Please wait a moment and try again.",
    "meta": {"rateLimitResult": {"allowed": False, "requested": 1, "remaining": 0, "duration": 60000, "limit": 200}}}}

# t_8d98a80b: the longest issue title. The sentence is Linear's as two third parties quote it, in the envelope Linear
# used for a bad id; not yet read live by us. How Linear counts an emoji is not known: one character here.
MAX_TITLE = 512
LONG_TITLE = {"message": "Argument Validation Error", "extensions": {
    "code": "INVALID_INPUT", "userPresentableMessage": f"title must be shorter than or equal to {MAX_TITLE} characters."}}


def linear_title(title: str) -> str:
    """Measured live 2026-12-31 (t_a56ff25e): a title sent with two spaces in a row is stored with one."""
    return re.sub(" {2,}", " ", title)


class Clock:
    """Time that only passes when somebody sleeps: the fake's comment budget and the transport's waits."""

    now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    @classmethod
    def install(cls, monkeypatch) -> "Clock":
        from hermes_cli import kanban_linear_quota as lq, kanban_linear_transport as lt
        clock = cls()
        monkeypatch.setattr(FakeLinear, "clock", clock)
        monkeypatch.setitem(lt.LinearTransport.__init__.__kwdefaults__, "sleep", clock.sleep)
        monkeypatch.setattr(lq, "now", lambda: 1_800_000_000.0 + clock())
        return clock

    def sync(self, cli) -> tuple:
        """``linear-sync`` once a minute until no card's comments wait for the next run: ``(last step, runs)``."""
        for runs in range(1, 40):
            step = cli("linear-sync")
            self.sleep(60)
            if "issue_comments_paced" not in step["stdout"]:
                return step, runs
        raise AssertionError(f"still pacing after {runs} runs: {step}")


class FakeLinear:
    """Linear's GraphQL as a recorded fake: every request is kept as ``(operationName, variables)``; each reply is a
    literal in Linear's shape. ``lose``: ops whose reply is dropped AFTER the write applied. ``hide``: issue id -> how
    many ``Issue`` reads still answer not found. ``stale``: issue id -> how many reads still return the old row."""

    clock = staticmethod(time.monotonic)   # of the class: a file-backed fake stores its instance as JSON
    # Team.autoCloseParentIssues, `Boolean` in Linear's public schema: a parent whose sub-issues are all done is closed.
    # None, a null on the wire: nobody ever set it, which is off.
    auto_close_parents = None
    # The request quota, as Linear documents it: one bucket that refills evenly, its state on every reply, and a refusal
    # that says how long to wait. ``retry_after``: what the refusal says instead (None: the header is not sent).
    hourly, refused_status, retry_after = 5000, 429, ""

    def __init__(self) -> None:
        self.issues: dict = {}
        self.comments: dict = {}
        self.requests: list = []
        self.http: list = []   # one operationName per HTTP request (a batch's aliases are each in ``requests``)
        self.fail_alias: dict = {}   # op name -> error text: the next alias of that op in a batch fails (B1)
        self.abort_after_error = False   # a failed alias stops the rest of its batch (serial mutation execution)
        self.atomic = False   # a failed alias undoes the whole batch (live Linear, 2026-12-17: none of 3 landed)
        self.lose: set = set()
        self.hide: dict = {}
        self.stale: dict = {}
        self._old: dict = {}
        self._tick = 0
        self.org = ORG
        self.comment_page = 100
        self.issue_queries = []
        self.moves: dict = {}   # issue id -> its state changes as Linear's history rows (t_4ddd96ba), oldest first
        self.edits: dict = {}   # issue id -> its edits as Linear's history rows with what each changed, oldest first
        self.team_settings: dict = {}   # auto-archive and auto-close, as the drift check reads them
        self.late_moves = 0     # how many StatusMoves reads do not show the newest one yet
        self.relations: dict = {}   # relation id -> {"type", "issue", "related", "at"}: ``issue`` blocks ``related``
        self.relation_log: list = []   # the related issue's history rows (t_51c4e13b), oldest first
        self.late_relations = 0     # how many CardRelations reads do not show the newest one yet
        self.issue_comments, self.comment_rate = ISSUE_COMMENTS, COMMENT_RATE   # None: that limit is not modelled
        # What a refusal by one of the two does to its batch. True, as read live: nothing of it lands and only the first
        # refused alias is named. False: an error on that alias alone, the others apply.
        self.limit_fails_batch = True
        self.refused_comments = {"cap": 0, "rate": 0}
        self._comment_budget: dict = {}   # issue id -> [creates left, read at]
        self.quota: list = []   # [requests left, read at]
        self.limited = 0   # requests refused for the quota

    def _comment_limit(self, iid: str):
        """The refusal of one more comment on ``iid``, None when it may land. The rate is a budget that refills evenly:
        live, three tries of one batch 5 s apart were refused at the 31st, 21st and 21st create, so a create that was
        undone with its batch stays spent."""
        if self.issue_comments is not None and len(self._comments_of(iid)) >= self.issue_comments:
            self.refused_comments["cap"] += 1
            return TOO_MANY
        if self.comment_rate is not None:
            most, seconds = self.comment_rate
            now = self.clock()
            left, at = self._comment_budget.get(iid, (most, now))
            left = min(most, left + (now - at) * most / seconds)
            self._comment_budget[iid] = [left - 1 if left >= 1 else left, now]
            if left < 1:
                self.refused_comments["rate"] += 1
                return TOO_FAST
        return None

    @staticmethod
    def _error(err, path: str) -> dict:
        return {**(err if isinstance(err, dict) else {"message": err}), "path": [path]}

    def _now(self) -> str:
        self._tick += 1
        return f"{datetime(2026, 12, 16, 10) + timedelta(seconds=self._tick):%Y-%m-%dT%H:%M:%S}.000Z"

    def left(self) -> float:
        """Requests left in the bucket now."""
        now = self.clock()
        left, at = self.quota or (self.hourly, now)
        self.quota = [min(self.hourly, left + max(0.0, now - at) * self.hourly / 3600), now]
        return self.quota[0]

    def drain(self, left: float) -> None:
        """Others used the quota up to ``left`` requests."""
        self.quota = [left, self.clock()]

    def post(self, url, body, headers, timeout):
        taken = self.left() >= 1
        if taken:
            self.quota[0] -= 1
            status, more, raw = self._answer(url, body, headers, timeout)
        else:
            self.limited += 1
            self.http.append(json.loads(body)["operationName"])
            wait = math.ceil((1 - self.quota[0]) * 3600 / self.hourly) if self.retry_after == "" else self.retry_after
            status, more = self.refused_status, {} if wait is None else {"retry-after": str(wait)}
            raw = json.dumps({"errors": [{"message": "Rate limit exceeded",
                                          "extensions": {"code": "RATELIMITED"}}]}).encode()
        return status, {"x-ratelimit-requests-limit": str(self.hourly),
                        "x-ratelimit-requests-remaining": str(int(self.quota[0])),
                        "x-ratelimit-complexity-remaining": "1999838", **more}, raw

    def _answer(self, url, body, headers, timeout):
        req = json.loads(body)
        op, v = req["operationName"], req["variables"]
        self.http.append(op)
        if "me" in v:   # honoured only when the query asks for it
            assert re.search(r"comments\([^)]*filter: { user: { id: { neq: \$me } } }\)", req["query"]), req["query"]
        if op == "WriteBatch":
            return self._write_batch(req["query"], v)
        self.requests.append((op, v))
        data, errors = getattr(self, f"_{op}")(v)
        if op == "Issues":
            self.issue_queries.append(req["query"])
        if op in ("ReadBatch", "Comment") and "id body user { id }" not in req["query"]:
            for c in (data.get("comments") or {}).get("nodes", []) + ([data["comment"]] if data.get("comment") else []):
                c.pop("user", None)
        if op in ("Issues", "ReadBatch", "Issue", "Comment"):
            # Only return attachment pagination evidence when that selection really went on the wire.
            connection = data.get("issues") or {}
            nodes = connection.get("nodes", [])
            nodes = [*nodes, data.get("issue"), (data.get("comment") or {}).get("issue")]
            for node in nodes:
                if node and "archivedAt trashed" not in req["query"]:   # likewise: only what was selected
                    node.pop("archivedAt", None), node.pop("trashed", None)
                if node and "attachments" in node and not re.search(
                        r"attachments\([^)]*\)\s*\{\s*nodes\s*\{(?:[^{}]|\{[^{}]*\})*\}\s*pageInfo\s*\{\s*hasNextPage", req["query"]):
                    node["attachments"].pop("pageInfo", None)
        if op in self.lose:
            self.lose.discard(op)
            raise TimeoutError("synthetic lost reply")
        errors = {"message": errors} if isinstance(errors, str) else errors
        return 200, {}, json.dumps({"data": data, **({"errors": [errors]} if errors else {})}).encode()

    def _write_batch(self, query: str, v: dict):
        """B1: one aliased mutation request. Each alias runs as its own op (recorded in ``requests`` under that op's
        name) in document order; an error names its alias in ``path``. ``abort_after_error``: the rest is not run and
        ``data`` is null (a non-null mutation field failing, as a GraphQL server executes mutations serially)."""
        data, errors, lost, undo = {}, [], False, self.atomic
        inputs = [x for x in v.values() if isinstance(x, dict)]
        touched = {x.get("issueId") or x.get("id") for x in inputs} | {x for x in v.values() if isinstance(x, str)}
        before = {i: copy.deepcopy(self.issues.get(i)) for i in touched}
        created = [x["id"] for x in inputs if "issueId" in x and "id" in x and x["id"] not in self.comments]
        for alias, field, args in re.findall(r"(m\d+): (\w+)\(([^)]*)\)", query):
            sub = field[0].upper() + field[1:]
            sv = {k: v[ref] for k, ref in re.findall(r"(\w+): \$(\w+)", args)}
            self.requests.append((sub, sv))
            if sub in self.fail_alias:
                got, err = None, self.fail_alias.pop(sub)
            else:
                try:
                    got, err = getattr(self, f"_{sub}")(sv)
                    got = got[field]
                except KeyError:   # an issue an earlier alias failed to create
                    got, err = None, "Entity not found: Issue"
            lost = lost or sub in self.lose
            self.lose.discard(sub)
            data[alias] = got
            if err:
                errors.append(self._error(err, alias))
                limit = self.limit_fails_batch and (err is TOO_MANY or err is TOO_FAST)
                undo = undo or limit
                if self.abort_after_error or limit:
                    data = None
                    break
        if errors and undo:
            for iid, issue in before.items():
                self.issues.pop(iid, None)
                if issue is not None:
                    self.issues[iid] = issue
            for cid in created:
                self._undo_comment(self.comments.pop(cid, None))
            data = None
        if lost or "WriteBatch" in self.lose:
            self.lose.discard("WriteBatch")
            raise TimeoutError("synthetic lost reply")
        return 200, {}, json.dumps({"data": data, **({"errors": errors} if errors else {})}).encode()

    def _undo_comment(self, comment) -> None:
        """A subclass that keeps its own list of comments forgets ``comment`` (None: it never landed)."""

    def _StatusMoves(self, v):
        nodes = []
        for iid in v["issues"]:
            if iid not in self.issues:
                continue
            node, rows = self._node(self.issues[iid]), self.moves.get(iid, [])
            node["state"]["id"] = self.issues[iid]["state"]
            node["history"] = {"nodes": list(reversed(rows[:-1] if self.late_moves else rows))[:10]}
            nodes.append(node)
        self.late_moves = max(0, self.late_moves - 1)
        return {"issues": {"nodes": nodes[:v["n"]]}}, None

    def _moved(self, iid: str, state: str, actor, bot=None) -> None:
        rows = self.moves.setdefault(iid, [])
        rows.append({"id": f"move-{iid}-{len(rows)}", "createdAt": self._now(), "actorId": actor,
                     "botActor": {"id": bot} if bot else None, "toStateId": state})

    def _ReadBatch(self, v):
        """B1: issues and comments by id; an id that does not exist is simply absent."""
        issues = []
        for iid in v["issues"] or []:
            got, _ = self._Issue({"id": iid})
            if got["issue"] is not None:
                issues.append(got["issue"])
        comments = [{"id": c["id"], "body": c["body"], "user": {"id": c["user"]},
                     "issue": {"id": c["issue"], "team": {"id": self.issues[c["issue"]]["team"]}}}
                    for cid in v["comments"] or [] for c in [self.comments.get(cid)] if c]
        return {"issues": {"nodes": issues[:v["ni"]]}, "comments": {"nodes": comments[:v["nc"]]}}, None

    def _CommentPlaces(self, v):
        """t_5ec46d74: which of a card's comments are still somewhere; one that does not exist is simply absent."""
        return {"comments": {"nodes": [{"id": c["id"], "archivedAt": c.get("archivedAt"), "issue": {
            "id": c["issue"], "archivedAt": self.issues[c["issue"]].get("archivedAt")}}
            for cid in v["comments"] for c in [self.comments.get(cid)] if c][:v["n"]]}}, None

    def _PanelIssues(self, v):
        """t_3fe03113: the live panel's read. An issue that is gone or in another team is absent, not an error."""
        return {"issues": {"nodes": [{"id": i, "team": {"id": v["team"]}} for i in v["ids"]
                                     if i in self.issues and self.issues[i]["team"] == v["team"]]}}, None

    def sent_text(self) -> str:
        return json.dumps(self.requests)

    def ops(self) -> list:
        return [op for op, _ in self.requests]

    # --- replies ----------------------------------------------------------------------------------------------
    def _comments_of(self, iid: str):
        return [c for c in self.comments.values() if c["issue"] == iid]

    def _comment_page(self, iid: str, after, not_by=None) -> dict:
        rows = [{"id": c["id"], "body": c["body"], "user": {"id": c["user"]}} for c in self._comments_of(iid)
                if not_by is None or c["user"] != not_by]
        start = int(after or 0)
        return {"nodes": rows[start:start + self.comment_page], "pageInfo": {
            "hasNextPage": start + self.comment_page < len(rows), "endCursor": str(start + self.comment_page)}}

    def _node(self, i: dict) -> dict:
        state = next((s for s in STATES if f"state-{s.lower()}" == i.get("state")), None)
        kind = {"Done": "completed", "Archived": "canceled", "Triage": "triage", "Running": "started",
                "Backlog": "backlog"}
        attachments = list(i["attachments"].values())
        return {"id": i["id"], "title": i["title"], "description": i["description"], "priority": i["priority"],
                "updatedAt": i["updatedAt"], "team": {"id": i["team"]}, "creator": {"id": i["creator"]},
                "state": {"name": state, "type": kind.get(state, "unstarted")} if state else None,
                "attachments": {"nodes": attachments, "pageInfo": {"hasNextPage": False}},
                "archivedAt": i.get("archivedAt"), "trashed": i.get("trashed"),
                "history": {"nodes": [{"createdAt": at, "actor": {"id": who}} for at, who in i["history"]]},
                "comments": self._comment_page(i["id"], None)}

    def _Viewer(self, v):
        return {"viewer": {"id": ME, "organization": {"id": self.org}}}, None

    def _Team(self, v):
        return {"team": {"id": TEAM, "states": {"nodes": [{"id": f"state-{s.lower()}", "name": s}
                                                          for s in STATES]}}}, None

    def _TeamSettings(self, v):
        return {"team": {"id": TEAM, "autoCloseParentIssues": self.auto_close_parents}}, None

    def _PartPointer(self, v):
        got = {name: self.issues.get(v[name]) for name in ("here", "next")}
        return {name: i and {"id": i["id"], "url": f"https://linear.app/synthetic/issue/{i['id']}", "team": {"id": i["team"]}}
                for name, i in got.items()}, None if all(got.values()) else "Entity not found: Issue"

    def _IssueNativeObservation(self, v):
        result, error = self._Issue(v)
        node = result["issue"]
        if node is not None:
            node["state"]["id"] = self.issues[v["id"]]["state"]
            node["inverseRelations"] = self._inverse(v["id"])
        return result, error

    def key(self, iid: str) -> str:
        return f"KAN-{list(self.issues).index(iid) + 1}"

    def _inverse(self, iid: str) -> dict:
        def end(i):
            node = self._node(self.issues[i])
            return {"id": i, "identifier": self.key(i), "team": node["team"], "state": node["state"]}
        return {"nodes": [{"id": rid, "type": r["type"], "createdAt": r["at"], "issue": end(r["issue"]), "relatedIssue": end(iid)}
                          for rid, r in self.relations.items() if r["related"] == iid],
                "pageInfo": {"hasNextPage": False}}

    def _CardRelations(self, v):
        rows = self.relation_log[:-1] if self.late_relations else self.relation_log
        self.late_relations = max(0, self.late_relations - 1)
        return {"issues": {"nodes": [
            {"id": i, "updatedAt": self.issues[i]["updatedAt"], "team": {"id": self.issues[i]["team"]},
             "inverseRelations": self._inverse(i),
             "history": {"nodes": [{k: x for k, x in r.items() if k != "of"} for r in reversed(rows) if r["of"] == i][:50]}}
            for i in v["issues"] if i in self.issues][:v["n"]]}}, None

    def _relation_changed(self, blocked: str, blocker: str, code: str, who, bot=None) -> None:
        self.relation_log.append({"of": blocked, "createdAt": self._now(), "actorId": who,
                                  "botActor": {"id": bot} if bot else None,
                                  "relationChanges": [{"identifier": self.key(blocker), "type": code}]})

    def _IssueRelationDelete(self, v):
        gone = self.relations.pop(v["id"], None)
        if gone is None:
            return {"issueRelationDelete": None}, "Entity not found: IssueRelation"
        self._relation_changed(gone["related"], gone["issue"], "rb", ME)
        return {"issueRelationDelete": {"success": True}}, None

    def _Issue(self, v):
        iid = v["id"]
        if self.hide.get(iid):
            self.hide[iid] -= 1
            return {"issue": None}, "Entity not found: Issue"
        if iid not in self.issues:
            return {"issue": None}, "Entity not found: Issue"
        if self.stale.get(iid):
            self.stale[iid] -= 1
            return {"issue": self._old[iid]}, None
        return {"issue": self._node(self.issues[iid])}, None

    def _Comment(self, v):
        c = self.comments.get(v["id"])
        if c is None:
            return {"comment": None}, "Entity not found: Comment"
        return {"comment": {"id": c["id"], "body": c["body"], "user": {"id": c["user"]},
                            "issue": self._node(self.issues[c["issue"]])}}, None

    def _Comments(self, v):
        i = self.issues[v["id"]]
        return {"issue": {"id": i["id"], "team": {"id": i["team"]},
                          "comments": self._comment_page(v["id"], v["after"], v.get("me"))}}, None

    def _Issues(self, v, archived: bool = False):
        """``archived``: the listing asked for archived issues too; Linear leaves them out otherwise."""
        rows = sorted((i for i in self.issues.values() if i["team"] == v["team"] and i["updatedAt"] >= v["since"]
                       and (archived or not i.get("archivedAt"))), key=lambda i: i["updatedAt"])
        start = int(v["after"] or 0)
        page = rows[start:start + v["first"]]
        more = start + v["first"] < len(rows)
        team = {"team": self._Team({"id": v["teamId"]})[0]["team"]} if "teamId" in v else {}   # B2: ISSUES_WITH_TEAM
        nodes = [self._node(i) for i in page]
        if "me" in v:
            nodes = [{**node, "comments": self._comment_page(node["id"], None, v["me"])} for node in nodes]
        return {**team, **self._drift(v), "issues": {"nodes": nodes,
                                                     "pageInfo": {"hasNextPage": more, "endCursor": str(start + len(page))}}}, None

    def _drift(self, v) -> dict:
        """The sweep's part of an ``Issues`` request (kanban_linear_drift): by id, whatever team or archive holds it."""
        if "driftIssues" not in v:
            return {}
        return {"driftIssues": {"nodes": [{"id": i["id"], "archivedAt": i.get("archivedAt"),
                                           "trashed": i.get("trashed"), "team": {"id": i["team"]}}
                                          for iid in v["driftIssues"] for i in [self.issues.get(iid)] if i]},
                "driftComments": {"nodes": self._comment_marks(v["driftComments"])}, "driftTeam": self.team_settings}

    def _comment_marks(self, ids: list) -> list:
        return [{"id": cid, "archivedAt": self.comments[cid].get("archivedAt")} for cid in ids if cid in self.comments]

    def _DriftRead(self, v):
        nodes = [self._node(self.issues[iid]) for iid in v["issues"] if iid in self.issues]
        return {"issues": {"nodes": nodes},
                "comments": {"nodes": self._comment_marks(v["comments"])}}, None

    def _IssuesChanged(self, v):
        """linear-watch's one question (t_adeb35a1), newest first. ``since`` may be a duration back from Linear's now."""
        since = v["since"]
        if since.startswith("-PT"):
            at = datetime(2026, 12, 16, 10) + timedelta(seconds=self._tick - 60 * int(since[3:-1]))
            since = f"{at:%Y-%m-%dT%H:%M:%S}.000Z"
        rows = sorted((i for i in self.issues.values() if i["team"] in v["teams"] and i["updatedAt"] >= since),
                      key=lambda i: i["updatedAt"], reverse=True)
        return {"issues": {"nodes": [{"id": i["id"], "updatedAt": i["updatedAt"], "team": {"id": i["team"]}}
                                     for i in rows[:v["first"]]],
                           "pageInfo": {"hasNextPage": len(rows) > v["first"]}}}, None

    def _edited(self, iid: str, who: str, fields: dict) -> None:
        """A history row names what it changed and null for the rest, as read live (t_7967fb54)."""
        self.edits.setdefault(iid, []).append({
            "createdAt": self.issues[iid]["updatedAt"], "actor": {"id": who}, "toTitle": fields.get("title"),
            "updatedDescription": True if "description" in fields else None, "toPriority": fields.get("priority")})

    def _IssueEditors(self, v):
        if v["id"] not in self.issues:
            return {"issue": None}, "Entity not found: Issue"
        return {"issue": {"id": v["id"], "team": {"id": self.issues[v["id"]]["team"]},
                          "history": {"nodes": self.edits.get(v["id"], [])[:-51:-1]}}}, None

    def _touch(self, iid: str, who: str = ME) -> None:
        self._old[iid] = self._node(self.issues[iid])
        at = self._now()
        self.issues[iid]["updatedAt"] = at
        self.issues[iid]["history"].append((at, who))

    def _IssueCreate(self, v):
        inp = v["input"]
        if len(inp["title"]) > MAX_TITLE:
            return {"issueCreate": None}, LONG_TITLE
        if inp["id"] in self.issues:
            return {"issueCreate": None}, "conflict on insert of Issue"
        parent = {"parent": inp["parentId"]} if "parentId" in inp else {}
        if parent and self.auto_close_parents and inp["stateId"] == "state-done":
            self.issues[inp["parentId"]]["state"] = "state-done"
        self.issues[inp["id"]] = {"id": inp["id"], "title": linear_title(inp["title"]), "description": inp["description"],
                                  "priority": inp["priority"], "state": inp["stateId"], "team": inp["teamId"],
                                  "creator": ME, "attachments": {}, "history": [], "updatedAt": "", **parent}
        self._touch(inp["id"])
        return {"issueCreate": {"success": True, "issue": self._stored(inp["id"])}}, None

    def _IssueUpdate(self, v):
        if len(v["input"].get("title", "")) > MAX_TITLE:
            return {"issueUpdate": None}, LONG_TITLE
        if v["input"].get("stateId", self.issues[v["id"]]["state"]) != self.issues[v["id"]]["state"]:
            self._moved(v["id"], v["input"]["stateId"], ME)
        self.issues[v["id"]].update({{"stateId": "state", "teamId": "team"}.get(k, k): linear_title(x) if k == "title" else x
                                     for k, x in v["input"].items()})
        self._touch(v["id"])
        self._edited(v["id"], ME, v["input"])
        return {"issueUpdate": {"success": True, "issue": self._stored(v["id"])}}, None

    def _IssueArchive(self, v):
        """``trash``: into the trash, which archives it too (Linear's public schema)."""
        i = self.issues.get(v["id"])
        if i is None:
            return {"issueArchive": None}, "Entity not found: Issue"
        if i.get("archivedAt"):
            return {"issueArchive": None}, "Issue is already archived"
        self._touch(v["id"])
        i["archivedAt"], i["trashed"] = i["updatedAt"], True if v.get("trash") else None
        return {"issueArchive": {"success": True}}, None

    def _IssueUnarchive(self, v):
        """Restores an issue from the trash as well."""
        i = self.issues.get(v["id"])
        if i is None:
            return {"issueUnarchive": None}, "Entity not found: Issue"
        self._touch(v["id"])
        i["archivedAt"] = i["trashed"] = None
        return {"issueUnarchive": {"success": True}}, None

    def _stored(self, iid: str) -> dict:
        """The issue a mutation answers with (``issue { id description updatedAt }``): what Linear stored."""
        return {k: self.issues[iid][k] for k in ("id", "description", "updatedAt")}

    def _CommentCreate(self, v):
        inp = v["input"]
        if inp["id"] in self.comments:
            return {"commentCreate": None}, "Entity already exists"
        if (refused := self._comment_limit(inp["issueId"])) is not None:
            return {"commentCreate": None}, refused
        self.comments[inp["id"]] = {"id": inp["id"], "body": inp["body"], "issue": inp["issueId"], "user": ME}
        return {"commentCreate": {"success": True, "comment": {"id": inp["id"], "body": inp["body"]}}}, None

    def _CommentUpdate(self, v):
        if v["id"] not in self.comments:
            return {"commentUpdate": None}, "Entity not found: Comment"
        self.comments[v["id"]]["body"] = v["input"]["body"]
        self.issues[self.comments[v["id"]]["issue"]]["updatedAt"] = self._now()
        return {"commentUpdate": {"success": True}}, None

    def _AttachmentCreate(self, v):
        inp = v["input"]
        att = self.issues[inp["issueId"]]["attachments"]
        att[inp["url"]] = {"id": att.get(inp["url"], {}).get("id") or str(uuid.uuid4()), "url": inp["url"],
                           "metadata": json.loads(json.dumps(inp["metadata"])), "creator": {"id": ME},
                           "title": inp["title"], "subtitle": inp.get("subtitle")}
        self._touch(inp["issueId"])
        return {"attachmentCreate": {"success": True}}, None

    # --- the read of the whole team (``recovery_issues``) ------------------------------------------------------
    attachment_page = 50

    def _RecoveryIssues(self, variables):
        result, err = self._Issues({**variables, "since": ""}, archived=True)
        for node in result["issues"]["nodes"]:
            node["attachments"] = self._attachment_page(node["attachments"]["nodes"], 0)
        return result, err

    def _RecoveryAttachments(self, variables):
        issue = self.issues[variables["id"]]
        return {"issue": {"id": issue["id"], "team": {"id": issue["team"]}, "attachments": self._attachment_page(
            list(issue["attachments"].values()), int(variables["after"]))}}, None

    def _attachment_page(self, nodes, start):
        end = start + self.attachment_page
        return {"nodes": nodes[start:end], "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)}}

    # --- a person in Linear -----------------------------------------------------------------------------------
    def person_edit(self, iid: str, *, who: str = PERSON, bot=None, **fields) -> None:
        if fields.get("state", self.issues[iid]["state"]) != self.issues[iid]["state"]:
            self._moved(iid, fields["state"], who, bot)
        self.issues[iid].update(fields)
        self._touch(iid, who)
        self._edited(iid, who, fields)

    def person_blocks(self, blocked: str, blocker: str, *, who: str = PERSON, bot=None, kind: str = "blocks") -> str:
        """As read live earlier (t_0b2f6fd8, option C): this moves ``updatedAt`` of the blocked issue only."""
        rid = str(uuid.uuid4())
        self.relations[rid] = {"type": kind, "issue": blocker, "related": blocked, "at": self._now()}
        if kind == "blocks":
            self._relation_changed(blocked, blocker, "ab", who, bot)
        self.issues[blocked]["updatedAt"] = self._now()
        return rid

    def person_unblocks(self, blocked: str, blocker: str, *, who: str = PERSON) -> None:
        """It is not known that this moves ``updatedAt``, so here it does not."""
        self.relations = {k: r for k, r in self.relations.items() if (r["related"], r["issue"]) != (blocked, blocker)}
        self._relation_changed(blocked, blocker, "rb", who)

    def person_comment(self, iid: str, cid: str, body: str) -> None:
        self.comments[cid] = {"id": cid, "body": body, "issue": iid, "user": PERSON}
        self.issues[iid]["updatedAt"] = self._now()  # a comment moves updatedAt but writes no issue history

    def person_comment_edit(self, cid: str, body: str) -> None:
        """A person edits any comment. Assumed, not measured on live Linear: this moves the issue's updatedAt."""
        self.comments[cid]["body"] = body
        self.issues[self.comments[cid]["issue"]]["updatedAt"] = self._now()

    def person_comment_delete(self, cid: str) -> None:
        """As :meth:`person_comment_edit`."""
        self.issues[self.comments.pop(cid)["issue"]]["updatedAt"] = self._now()

    def purge(self, iid: str) -> None:
        """The issue is gone for good, with its comments and records."""
        for c in self._comments_of(iid)[:]:
            self._undo_comment(self.comments.pop(c["id"]))
        del self.issues[iid]


class RecoveryLinear(FakeLinear):
    def post(self, url, body, headers, timeout):
        request = json.loads(body)
        if request["operationName"] in {"RecoveryIssues", "RecoveryAttachments"}:
            assert "nodes { id url metadata creator { id } }" in request["query"]
        if request["operationName"] == "RecoveryIssues":
            assert "includeArchived: true" in request["query"]
        return super().post(url, body, headers, timeout)

    def _node(self, issue):
        node = super()._node(issue)
        if issue["creator"] is None:
            node["creator"] = None
        return node

    def _AttachmentCreate(self, variables):
        result = super()._AttachmentCreate(variables)
        inp = variables["input"]
        self.issues[inp["issueId"]]["attachments"][inp["url"]]["creator"] = {"id": ME}
        return result


_LINK = re.compile(r"\[(https?://[^\]\s]+)\]\(<\1>\)|(https?://[^\s<>()\[\]]+)")
_ITEM = re.compile(r"^\s*[-*+] ")


def _escape(seg: str) -> str:
    seg = re.sub(r"(?<!\\)([\[\]])", r"\\\1", seg)
    return re.sub(r"(?<=[A-Za-z0-9])_(?=\w)", r"\\_", seg)


def _line(line: str) -> str:
    out, at = [], 0
    for m in _LINK.finditer(line):
        out.append(_escape(line[at:m.start()]))
        url = m.group(1) or m.group(2)
        out.append(f"[{url}](<{url}>)")
        at = m.end()
    out.append(_escape(line[at:]))
    return re.sub(r"^(\s*)~", r"\1\\~", "".join(out))


def linear_markdown(text):
    """What Linear's Markdown store does to real text (the five shapes measured on house-voice). Idempotent."""
    if text is None:
        return None
    lines, out, in_item = text.split("\n"), [], False
    for i, raw in enumerate(lines):
        line = _line(raw)
        if _ITEM.match(line):
            in_item = True
        elif in_item and line[:1].isspace() and line.strip():
            line = "  " + line.lstrip()                      # a list continuation line, re-indented
        elif not line.strip() or not line[:1].isspace():
            in_item = False
        out.append(line)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if line.strip() and nxt.strip() and not _ITEM.match(nxt) and (
                line.lstrip().startswith("#") or line.rstrip().endswith(":")):
            out.append("")                                    # a blank line after a heading / under a line
    return "\n".join(out)


class RewritingLinear(FakeLinear):
    """Linear storing Markdown: every description written (by us or by a person) is stored rewritten, and each
    mutation answers with the stored object. ``comments_too``: comment bodies are rewritten the same way.
    ``after_write``: called after a WriteBatch applied (a person acting between our send and our read-back)."""

    def __init__(self, comments_too: bool = False) -> None:
        super().__init__()
        self.comments_too = comments_too
        self.after_write = None
        self.fail_read = 0   # the next N ReadBatch requests raise (a read-back lost)

    def _IssueCreate(self, v):
        v = {**v, "input": {**v["input"], "description": linear_markdown(v["input"]["description"])}}
        return super()._IssueCreate(v)

    def _IssueUpdate(self, v):
        if "description" in v["input"]:
            v = {**v, "input": {**v["input"], "description": linear_markdown(v["input"]["description"])}}
        return super()._IssueUpdate(v)

    def _CommentCreate(self, v):
        if self.comments_too:
            v = {**v, "input": {**v["input"], "body": linear_markdown(v["input"]["body"])}}
        return super()._CommentCreate(v)

    def _AttachmentCreate(self, v):
        """Measured 2026-12-18: Linear also rewrites every attachment metadata value under a key named ``body``,
        at any depth, and no other key."""
        def walk(o):
            if isinstance(o, dict):
                return {k: linear_markdown(x) if k == "body" and isinstance(x, str) else walk(x) for k, x in o.items()}
            return [walk(x) for x in o] if isinstance(o, list) else o
        return super()._AttachmentCreate({**v, "input": {**v["input"], "metadata": walk(v["input"]["metadata"])}})

    def _ReadBatch(self, v):
        if self.fail_read:
            self.fail_read -= 1
            raise TimeoutError("synthetic lost read")
        return super()._ReadBatch(v)

    def _write_batch(self, query, v):
        reply = super()._write_batch(query, v)
        if self.after_write is not None:
            hook, self.after_write = self.after_write, None
            hook()
        return reply

    def person_edit(self, iid: str, **fields) -> None:
        if "description" in fields:
            fields["description"] = linear_markdown(fields["description"])
        super().person_edit(iid, **fields)


class MeteredLinear(RecoveryLinear, RewritingLinear):
    """The fake a whole-board rehearsal runs against: Markdown rewriting (:class:`RewritingLinear`) and recovery reads
    (:class:`RecoveryLinear`), plus the limits we know of, enforced on every request. ``request_cap``: the largest
    request body measured to be accepted on the synthetic KAN team (not a limit Linear names). A failed alias undoes its whole
    batch, as measured live. Not modelled: complexity points, reply time, read lag. Request variables are not kept: at
    16,000 comments they are gigabytes."""

    request_cap, refused_status = 261_457, 400
    skipped = 0.0   # seconds a rehearsal says went by between its syncs

    def clock(self) -> float:
        return time.monotonic() + self.skipped

    class _NotKept(list):
        def append(self, item) -> None:
            pass

    def __init__(self) -> None:
        super().__init__()
        self.atomic = True
        self.requests, self.issue_queries = self._NotKept(), self._NotKept()
        self.sizes: list = []       # body bytes of every request, in order (as ``http`` keeps the operation names)
        self.over_cap = 0
        self.seconds = 0.0          # spent in here: a caller's wall time minus this is the client's own
        self._by_issue: dict = {}   # issue id -> its comments
        self._one = threading.Lock()   # one request at a time: a rehearsal's claims ask beside its sync

    def post(self, url, body, headers, timeout):
        with self._one:
            start = time.perf_counter()
            try:
                self.sizes.append(len(body))
                return super().post(url, body, headers, timeout)
            finally:
                self.seconds += time.perf_counter() - start

    def _answer(self, url, body, headers, timeout):
        if len(body) > self.request_cap:
            self.over_cap += 1
            self.http.append(json.loads(body)["operationName"])
            return 413, {}, b"{}"
        return super()._answer(url, body, headers, timeout)

    def _undo_comment(self, comment) -> None:
        if comment is not None:
            self._by_issue[comment["issue"]].remove(comment)

    def _CommentCreate(self, v):
        new = v["input"]["id"] not in self.comments
        reply = super()._CommentCreate(v)
        if new and v["input"]["id"] in self.comments:
            comment = self.comments[v["input"]["id"]]
            self._by_issue.setdefault(comment["issue"], []).append(comment)
        return reply

    def _comments_of(self, iid):
        return self._by_issue.get(iid, [])