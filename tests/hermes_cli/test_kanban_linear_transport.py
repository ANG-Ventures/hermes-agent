"""Linear backend W1 (t_54d540be): the real transports over linear_client, and ``hermes kanban linear-sync``.

Offline: the GraphQL client's ``post`` is a recorded fake (requests are kept as literals and asserted; replies are
Linear's reply shapes as literals). Synthetic text, file-backed boards under ``tmp_path``, no network, no credentials.
"""
from __future__ import annotations

import argparse
import os
import contextlib
import json
import re
import uuid
from pathlib import Path

import pytest

from hermes_cli import kanban as kcli
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_linear_in as li
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_transport as lt

TEAM, OTHER_TEAM, ORG, ME, PERSON = "team-kan", "team-elsewhere", "org-synthetic", "user-app", "user-person"
NS = "sandbox-linear-w1"
STATES = ("Backlog", "Triage", "Todo", "Scheduled", "Ready", "Running", "Blocked", "Review", "Done", "Archived")


class FakeLinear:
    """Linear's GraphQL as a recorded fake: every request is kept as ``(operationName, variables)``; each reply is a
    literal in Linear's shape. ``lose``: ops whose reply is dropped AFTER the write applied. ``hide``: issue id -> how
    many ``Issue`` reads still answer not found. ``stale``: issue id -> how many reads still return the old row."""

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

    def _now(self) -> str:
        self._tick += 1
        return f"2026-12-16T10:{self._tick // 60:02d}:{self._tick % 60:02d}.000Z"

    def post(self, url, body, headers, timeout):
        req = json.loads(body)
        op, v = req["operationName"], req["variables"]
        self.http.append(op)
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
                if node and "attachments" in node and not re.search(
                        r"attachments\([^)]*\)\s*\{\s*nodes\s*\{(?:[^{}]|\{[^{}]*\})*\}\s*pageInfo\s*\{\s*hasNextPage", req["query"]):
                    node["attachments"].pop("pageInfo", None)
        if op in self.lose:
            self.lose.discard(op)
            raise TimeoutError("synthetic lost reply")
        return 200, {}, json.dumps({"data": data, **({"errors": [{"message": errors}]} if errors else {})}).encode()

    def _write_batch(self, query: str, v: dict):
        """B1: one aliased mutation request. Each alias runs as its own op (recorded in ``requests`` under that op's
        name) in document order; an error names its alias in ``path``. ``abort_after_error``: the rest is not run and
        ``data`` is null (a non-null mutation field failing, as a GraphQL server executes mutations serially)."""
        data, errors, lost = {}, [], False
        before = json.loads(json.dumps([self.issues, self.comments])) if self.atomic else None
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
                errors.append({"message": err, "path": [alias]})
                if self.abort_after_error:
                    data = None
                    break
        if errors and before is not None:
            self.issues, self.comments = before
            data = None
        if lost or "WriteBatch" in self.lose:
            self.lose.discard("WriteBatch")
            raise TimeoutError("synthetic lost reply")
        return 200, {}, json.dumps({"data": data, **({"errors": errors} if errors else {})}).encode()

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

    def sent_text(self) -> str:
        return json.dumps(self.requests)

    def ops(self) -> list:
        return [op for op, _ in self.requests]

    # --- replies ----------------------------------------------------------------------------------------------
    def _comment_page(self, iid: str, after) -> dict:
        rows = [{"id": c["id"], "body": c["body"], "user": {"id": c["user"]}}
                for c in self.comments.values() if c["issue"] == iid]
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
                "history": {"nodes": [{"createdAt": at, "actor": {"id": who}} for at, who in i["history"]]},
                "comments": self._comment_page(i["id"], None)}

    def _Viewer(self, v):
        return {"viewer": {"id": ME, "organization": {"id": self.org}}}, None

    def _Team(self, v):
        return {"team": {"id": TEAM, "states": {"nodes": [{"id": f"state-{s.lower()}", "name": s}
                                                          for s in STATES]}}}, None

    def _IssueNativeObservation(self, v):
        result, error = self._Issue(v)
        node = result["issue"]
        if node is not None:
            node["archivedAt"] = None
            node["state"]["id"] = self.issues[v["id"]]["state"]
            node["inverseRelations"] = {"nodes": [], "pageInfo": {"hasNextPage": False}}
        return result, error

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
                          "comments": self._comment_page(v["id"], v["after"])}}, None

    def _Issues(self, v):
        rows = sorted((i for i in self.issues.values() if i["team"] == v["team"] and i["updatedAt"] >= v["since"]),
                      key=lambda i: i["updatedAt"])
        start = int(v["after"] or 0)
        page = rows[start:start + v["first"]]
        more = start + v["first"] < len(rows)
        team = {"team": self._Team({"id": v["teamId"]})[0]["team"]} if "teamId" in v else {}   # B2: ISSUES_WITH_TEAM
        return {**team, "issues": {"nodes": [self._node(i) for i in page],
                                   "pageInfo": {"hasNextPage": more, "endCursor": str(start + len(page))}}}, None

    def _touch(self, iid: str, who: str = ME) -> None:
        self._old[iid] = self._node(self.issues[iid])
        at = self._now()
        self.issues[iid]["updatedAt"] = at
        self.issues[iid]["history"].append((at, who))

    def _IssueCreate(self, v):
        inp = v["input"]
        if inp["id"] in self.issues:
            return {"issueCreate": None}, "conflict on insert of Issue"
        self.issues[inp["id"]] = {"id": inp["id"], "title": inp["title"], "description": inp["description"],
                                  "priority": inp["priority"], "state": inp["stateId"], "team": inp["teamId"],
                                  "creator": ME, "attachments": {}, "history": [], "updatedAt": ""}
        self._touch(inp["id"])
        return {"issueCreate": {"success": True, "issue": self._stored(inp["id"])}}, None

    def _IssueUpdate(self, v):
        self.issues[v["id"]].update({k if k != "stateId" else "state": x for k, x in v["input"].items()})
        self._touch(v["id"])
        return {"issueUpdate": {"success": True, "issue": self._stored(v["id"])}}, None

    def _stored(self, iid: str) -> dict:
        """The issue a mutation answers with (``issue { id description }``): what Linear stored."""
        return {"id": iid, "description": self.issues[iid]["description"]}

    def _CommentCreate(self, v):
        inp = v["input"]
        if inp["id"] in self.comments:
            return {"commentCreate": None}, "Entity already exists"
        self.comments[inp["id"]] = {"id": inp["id"], "body": inp["body"], "issue": inp["issueId"], "user": ME}
        return {"commentCreate": {"success": True, "comment": {"id": inp["id"], "body": inp["body"]}}}, None

    def _AttachmentCreate(self, v):
        inp = v["input"]
        att = self.issues[inp["issueId"]]["attachments"]
        att[inp["url"]] = {"id": att.get(inp["url"], {}).get("id") or str(uuid.uuid4()), "url": inp["url"],
                           "metadata": json.loads(json.dumps(inp["metadata"])), "creator": {"id": ME}}
        self._touch(inp["issueId"])
        return {"attachmentCreate": {"success": True}}, None

    # --- a person in Linear -----------------------------------------------------------------------------------
    def person_edit(self, iid: str, **fields) -> None:
        self.issues[iid].update(fields)
        self._touch(iid, PERSON)

    def person_comment(self, iid: str, cid: str, body: str) -> None:
        self.comments[cid] = {"id": cid, "body": body, "issue": iid, "user": PERSON}
        self.issues[iid]["updatedAt"] = self._now()  # a comment moves updatedAt but writes no issue history


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    conn = kb.connect(tmp_path / "w1.db")
    yield conn
    conn.close()


def _transport(conn, fake, **kw):
    lo.enroll(conn, NS)
    return lt.LinearTransport(conn, TEAM, NS, lambda: "token-synthetic", ORG, post=fake.post, sleep=lambda s: None,
                              **kw)


def _rid(conn, kind, key):
    return lt.linear_id(conn.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE kind = ? AND key = ?",
                                     (kind, key)).fetchone()[0])


# --- T1 + T3: a card is an issue under a v4 id; the metadata record round-trips -----------------------------------

def test_card_flush_creates_one_issue_and_confirms_on_readback(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha bravo card", body="synthetic fixture note", assignee="lane-a", priority=75)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    iid = _rid(board, "card", a)
    assert uuid.UUID(iid).version == 4
    create = next(v for op, v in fake.requests if op == "IssueCreate")["input"]
    assert create == {"id": iid, "teamId": TEAM, "title": "alpha bravo card", "description": "synthetic fixture note",
                      "priority": 2, "stateId": f"state-{kb.get_task(board, a).status}"}
    meta = next(iter(fake.issues[iid]["attachments"].values()))
    assert meta["url"] == f"{lt.URL_ROOT}{NS}/{a}" and meta["metadata"]["task_id"] == a
    assert "lane-a" not in fake.sent_text()  # the assignee is a digest, never sent
    assert lo.card_state(board, a) == lo.CONFIRMED


def test_status_is_written_outbound_by_workflow_state_name(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    lo.flush(board, a, tr)
    kb.archive_task(board, a)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert fake.issues[_rid(board, "card", a)]["state"] == "state-archived"


# --- T2: every outbound text passes the egress projection first ---------------------------------------------------

def test_non_synthetic_title_is_never_handed_to_the_client(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="Deploy prod db at 10.0.0.7", body="synthetic note")
    out = lo.flush(board, a, tr)
    assert out.status == lo.PENDING
    assert "Deploy prod" not in fake.sent_text() and "IssueCreate" not in fake.ops()
    assert tr.last_refusal == f"card {a}: egress:field_unapproved:title"


def test_origin_header_never_leaves_and_the_card_still_confirms(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="origin: discord (1234567) session s_secret\n\nalpha bravo")
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert "s_secret" not in fake.sent_text() and "1234567" not in fake.sent_text()
    assert fake.issues[_rid(board, "card", a)]["description"] == "alpha bravo"


# --- T3: an uncertain create is retried under the same id; reads wait out lag -------------------------------------

def test_lost_create_reply_is_retried_under_the_same_id_without_a_second_issue(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    fake.lose.add("IssueCreate")
    assert lo.flush(board, a, tr).status == lo.PENDING  # the write landed, its reply did not
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert len(fake.issues) == 1
    assert {v["input"]["id"] for op, v in fake.requests if op == "IssueCreate"} == {_rid(board, "card", a)}


def test_create_answered_duplicate_is_read_and_compared_never_updated_over(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    fake.lose.add("IssueCreate")
    lo.flush(board, a, tr)
    iid = _rid(board, "card", a)
    fake.issues[iid]["attachments"].clear()
    fake.person_edit(iid, title="person bravo card")  # a person edited the issue the lost create made
    fake.hide[iid] = len(lt.READ_DELAYS) + 1  # the pre-read (retried: a send is unconfirmed) and the send miss it
    assert lo.flush(board, a, tr).status != lo.CONFIRMED
    assert fake.ops().count("IssueCreate") == 2 and "IssueUpdate" not in fake.ops() and len(fake.issues) == 1
    assert fake.issues[iid]["title"] == "person bravo card"


def test_duplicate_create_retry_preserves_existing_attachment(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    kb.add_comment(board, a, "operator", "bravo comment")
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    iid = _rid(board, "card", a)
    before = tr._meta(fake._node(fake.issues[iid]))
    assert before["comments"]
    fake.hide[iid] = 1
    state = lo.cap._state(board, "card", a)
    tr.send(lo.Revision("card", a, 1, tr._sent("card", key=a), lo._payload("card", a, state)))
    assert tr._meta(fake._node(fake.issues[iid])) == before


def test_create_answered_duplicate_with_the_same_text_confirms(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    fake.lose.add("IssueCreate")
    lo.flush(board, a, tr)
    iid = _rid(board, "card", a)
    fake.issues[iid]["attachments"].clear()
    fake.hide[iid] = len(lt.READ_DELAYS) + 1
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert "IssueUpdate" not in fake.ops() and len(fake.issues) == 1


def test_stale_read_after_an_update_is_retried_not_held_as_a_conflict(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    lo.flush(board, a, tr)
    kb.edit_task(board, a, title="bravo card")
    iid = _rid(board, "card", a)
    before = fake._node(fake.issues[iid])
    tr_sleeps = []
    tr.sleep = tr_sleeps.append
    real = fake._AttachmentCreate

    def lagging(v):  # after the writes, the next two reads still answer the row from before them
        got = real(v)
        fake._old[iid], fake.stale[iid] = before, 2
        return got
    fake._AttachmentCreate = lagging
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    assert sum(tr_sleeps) > 0 and lo.card_state(board, a) == lo.CONFIRMED


# --- the team pin ---------------------------------------------------------------------------------------------------

def test_issue_outside_the_team_is_refused_before_a_write_and_skipped_on_read(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    lo.flush(board, a, tr)
    iid = _rid(board, "card", a)
    fake.issues[iid]["team"] = OTHER_TEAM  # moved to another team in Linear
    kb.edit_task(board, a, title="bravo card")
    before = len(fake.requests)
    assert lo.flush(board, a, tr).status == lo.PENDING
    assert not [op for op, _ in fake.requests[before:] if not lt.DOCS[op].startswith("query")]
    assert tr.read("card", board.execute("SELECT remote_id FROM kanban_linear_out_sent WHERE key = ?",
                                         (a,)).fetchone()[0]) is None
    assert "team_pin" in tr.last_refusal


# --- comments and links ---------------------------------------------------------------------------------------------

def test_comment_and_link_are_sent_and_read_back(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    p = kb.create_task(board, title="alpha card", body="")
    c = kb.create_task(board, title="bravo card", body="")
    kb.link_tasks(board, p, c, kind="blocks")
    kb.add_comment(board, c, "lane-b", "synthetic comment one")
    assert lo.flush(board, p, tr).status == lo.CONFIRMED  # the link sends the never-sent child card first
    assert lo.flush(board, c, tr).status == lo.CONFIRMED
    assert lo.flush(board, p, tr).status == lo.CONFIRMED
    pid, cid = _rid(board, "card", p), _rid(board, "card", c)
    assert pid in fake.issues and not [op for op in fake.ops() if "Relation" in op]  # no native relation
    links = next(iter(fake.issues[cid]["attachments"].values()))["metadata"]["links"]
    assert links[f"{p}>{c}"]["state"]["kind"] == "blocks"
    (comment,) = fake.comments.values()
    assert comment["body"] == "synthetic comment one" and comment["issue"] == cid
    assert uuid.UUID(comment["id"]).version == 4 and "lane-b" not in fake.sent_text()


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("torn", ["exact", "rewritten"])
def test_comment_create_without_index_retries_without_posting_again(board, batched, torn):
    fake = FakeLinear()
    tr = _transport(board, fake, real_text=True)
    card = kb.create_task(board, title="alpha card")
    assert lo.flush(board, card, tr).status == lo.CONFIRMED
    body = "# Heading\r\n+ café ✓  \r\nnext line"
    key = str(kb.add_comment(board, card, "lane-a", body))
    original = fake._CommentCreate

    def lose_index(v):
        if torn == "rewritten":
            v = {"input": {**v["input"], "body": body.replace("\r\n", "\n")}}
        result = original(v)
        if not batched:
            raise TimeoutError("crash after provider create")
        return result

    fake._CommentCreate = lose_index
    if batched:
        fake.fail_alias["AttachmentCreate"] = "synthetic failed index write"
    send = (lambda t: lo.flush_cards(board, [card], t)[card]) if batched else (lambda t: lo.flush(board, card, t))
    assert send(tr).status == lo.PENDING
    assert lo.Gate(tr).claim_refusal(board, card) == lo.REFUSE_PENDING
    iid, cid = _rid(board, "card", card), _rid(board, "comment", key)
    url = tr._url(card)
    assert key not in fake.issues[iid]["attachments"][url]["metadata"]["comments"]

    del tr  # a new client, no mutation-return or in-process observation can authorize retry
    retry = lt.LinearTransport(board, TEAM, NS, lambda: "token-synthetic", ORG, post=fake.post,
                               sleep=lambda _: None, real_text=True)
    out = send(retry)
    assert fake.ops().count("CommentCreate") == 1 and set(fake.comments) == {cid}
    index = fake.issues[iid]["attachments"][url]["metadata"]["comments"]
    if torn == "rewritten":
        assert (out.status, out.reason) == (lo.PENDING, f"comment {key}: comment_body_mismatch")
        assert key not in index
        assert lo.Gate(retry).claim_refusal(board, card) == lo.REFUSE_PENDING
    else:
        assert out.status == lo.CONFIRMED
        assert index[key] == lt.comment_entry(cid, body)
        assert lo.Gate(retry).claim_refusal(board, card) is None


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("fault", ["team", "parent", "actor"])
def test_comment_refusal_does_not_return_foreign_text(board, caplog, batched, fault):
    fake = FakeLinear()
    tr = _transport(board, fake, real_text=True)
    card = kb.create_task(board, title="alpha card")
    other = kb.create_task(board, title="other card")
    assert all(o.status == lo.CONFIRMED for o in lo.flush_cards(board, [card, other], tr).values())
    key = str(kb.add_comment(board, card, "lane-a", "alpha comment"))
    snap = lo._next(board, lo.cap.enrollment(board), tr, card, "comment", key)[1]
    iid = _rid(board, "card", card)
    cid = _rid(board, "comment", key)
    fake._CommentCreate({"input": {"id": cid, "issueId": iid, "body": "foreign sentinel 301"}})
    if fault == "team":
        fake.issues[iid]["team"] = "other team"
    elif fault == "parent":
        fake.comments[cid]["issue"] = _rid(board, "card", other)
    else:
        fake.comments[cid]["user"] = PERSON
    if batched:
        tr.prefetch([snap])
    expected = {"team": "team_pin:issue_outside_team", "parent": "comment_identity_mismatch",
                "actor": "comment_actor_mismatch"}[fault]
    assert tr.read("comment", snap.remote_id) == {"comment_refusal": expected}
    tr.end_batch()
    out = lo.flush_cards(board, [card], tr)[card]
    assert (out.status, out.reason) == (lo.PENDING, f"comment {key}: {expected}")
    assert "foreign sentinel 301" not in caplog.text


def test_link_does_not_wait_forever_on_a_reserved_but_never_created_child(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    p = kb.create_task(board, title="alpha card", body="")
    assert lo.flush(board, p, tr).status == lo.CONFIRMED
    c = kb.create_task(board, title="Customer invoice 4411 overdue", body="")
    kb.link_tasks(board, p, c, kind="blocks")
    assert lo.flush(board, p, tr).status == lo.PENDING  # the child is refused after its id is reserved
    assert "invoice" not in fake.sent_text()
    kb.edit_task(board, c, title="bravo card")
    assert lo.flush(board, p, tr).status == lo.CONFIRMED  # absent issue = created now under the reserved id
    assert lo.flush(board, c, tr).status == lo.CONFIRMED
    assert _rid(board, "card", c) in fake.issues and len(fake.issues) == 2


def test_link_kind_outside_the_egress_allowlist_is_refused_before_a_send(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    p = kb.create_task(board, title="alpha card", body="")
    c = kb.create_task(board, title="bravo card", body="")
    for t in (p, c):
        assert lo.flush(board, t, tr).status == lo.CONFIRMED
    kb.link_tasks(board, p, c, kind="blocks")
    with board:
        board.execute("UPDATE task_links SET kind = 'Customer invoice 4411 overdue' WHERE parent_id = ?", (p,))
    before = len(fake.requests)
    assert lo.flush(board, p, tr).status == lo.PENDING
    assert "invoice" not in json.dumps(fake.requests[before:]) and "AttachmentCreate" not in fake.ops()[before:]
    assert tr.last_refusal == f"link {p}>{c}: egress:link_kind_unapproved"


def test_card_readback_takes_status_and_priority_from_the_live_issue(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="", priority=75)
    assert lo.flush(board, a, tr).status == lo.CONFIRMED
    iid, rid = _rid(board, "card", a), board.execute(
        "SELECT remote_id FROM kanban_linear_out_sent WHERE key = ?", (a,)).fetchone()[0]
    st = tr.read("card", rid)["state"]
    assert (st["status"], st["priority"]) == (kb.get_task(board, a).status, 75)
    fake.issues[iid]["priority"] = 1  # the metadata record still says 75; Linear holds bucket 1
    assert tr.read("card", rid)["state"]["priority"] == 90
    fake.issues[iid].update(priority=2, state="state-done")
    assert tr.read("card", rid)["state"]["status"] == "linear:Done"


def test_workspace_mismatch_is_refused_before_any_write(board, tmp_path, monkeypatch, capsys):
    fake = FakeLinear()
    fake.org = "org-other"
    with pytest.raises(lt.TransportRefused, match="workspace_mismatch"):
        _transport(board, fake)
    assert fake.ops() == ["Viewer"]
    conn = _cli_board(tmp_path, monkeypatch)
    kb.create_task(conn, title="alpha card", body="")
    conn.close()
    fake.requests.clear()
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,
                                 token_source=lambda: "token-synthetic") == 2
    # B1: Viewer is read once per process and token; the same token's cached answer refuses with no request
    assert fake.ops() == [] and "workspace_mismatch" in capsys.readouterr().err
    from hermes_cli import kanban_db_capture as cap
    with contextlib.closing(kb.connect()) as conn:
        assert cap.enrollment(conn) is None  # refused before anything was created


@pytest.mark.parametrize("viewer_org, configured", [(None, None), (None, ORG), (ORG, ""), ("", "")])
def test_workspace_check_refuses_when_either_id_is_missing(board, viewer_org, configured):
    fake = FakeLinear()
    fake.org = viewer_org
    with pytest.raises(lt.TransportRefused, match="workspace_mismatch"):
        lt.LinearTransport(board, TEAM, NS, lambda: "token-synthetic", configured, post=fake.post)
    assert fake.ops() == ["Viewer"]


# --- list_issues ------------------------------------------------------------------------------------------------------

def test_list_issues_returns_only_other_actors_changes_with_task_id(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="synthetic note")
    b = kb.create_task(board, title="bravo card", body="")
    for t in (a, b):
        lo.flush(board, t, tr)
    ia, ib = _rid(board, "card", a), _rid(board, "card", b)
    fake.person_edit(ia, title="alpha charlie card", priority=1)
    fake.person_comment(ib, "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", "a person wrote this")
    fake.issues["0f1e2d3c-4b5a-4968-8776-655443322110"] = {  # a native issue in another team: never listed
        "id": "0f1e2d3c-4b5a-4968-8776-655443322110", "title": "x", "description": "", "priority": 0,
        "team": OTHER_TEAM, "creator": PERSON, "attachments": {}, "history": [], "updatedAt": "2026-12-16T11:00:00.000Z"}
    pages, cursor = [], None
    tr_page = lt.PAGE
    lt.PAGE = 1  # one issue per page: the cursor must carry ``since`` across pages
    try:
        while True:
            page = tr.list_issues(cursor)
            pages.append(page)
            cursor = page.next_cursor
            if not page.has_more:
                break
    finally:
        lt.PAGE = tr_page
    got = {it.task_id: it for page in pages for it in page.issues}
    assert set(got) == {a, b}
    # the description reads back as the local body (its origin header put back): IN sees no description change
    assert (got[a].title, got[a].description, got[a].priority, got[a].actor) == (
        "alpha charlie card", kb.get_task(board, a).body, 90, PERSON)
    assert got[b].title is None and [c.body for c in got[b].comments] == ["a person wrote this"]
    assert json.loads(cursor)["after"] is None and json.loads(cursor)["since"] == max(
        i["updatedAt"] for i in fake.issues.values() if i["team"] == TEAM)
    # ``since`` is inclusive: only the newest row comes back (IN's watermarks and comment map make it a no-op)
    assert [it.issue_id for it in tr.list_issues(cursor).issues] == [ib]


def test_list_issues_pages_every_comment_of_an_issue(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    lo.flush(board, a, tr)
    ia = _rid(board, "card", a)
    for n in range(5):
        fake.person_comment(ia, str(uuid.UUID(int=n + 1, version=4)), f"person comment {n}")
    fake.comment_page = 2
    (it,) = tr.list_issues(None).issues
    assert [c.body for c in it.comments] == [f"person comment {n}" for n in range(5)]
    assert fake.ops().count("Comments") == 2


def test_comment_continuation_of_an_issue_moved_out_of_the_team_is_skipped(board):
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    lo.flush(board, a, tr)
    ia = _rid(board, "card", a)
    for n in range(3):
        fake.person_comment(ia, str(uuid.UUID(int=n + 1, version=4)), f"person comment {n}")
    fake.comment_page = 2
    real = fake._Comments

    def moved(v):  # the issue moves to another team between the first page and its continuation
        fake.issues[ia]["team"] = OTHER_TEAM
        return real(v)
    fake._Comments = moved
    assert tr.list_issues(None).issues == () and "Comments" in fake.ops()


def test_comment_continuation_error_is_a_read_failure_not_a_team_move(board):
    """19c69f094dcb: a GraphQL error with a null issue must stop the poll, never drop the issue silently."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    lo.flush(board, a, tr)
    ia = _rid(board, "card", a)
    for n in range(3):
        fake.person_comment(ia, str(uuid.UUID(int=n + 1, version=4)), f"person comment {n}")
    fake.comment_page = 2
    fake._Comments = lambda v: ({"issue": None}, "internal server error")
    with pytest.raises(lt.LinearError):
        tr.list_issues(None)


def test_visible_create_without_its_record_is_never_updated_over_a_persons_edit(board):
    """d583c5051ab0: the create landed, its record did not, a person edited the text, and the retry SEES the issue."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    a = kb.create_task(board, title="alpha card", body="")
    fake.lose.add("IssueCreate")
    lo.flush(board, a, tr)
    iid = _rid(board, "card", a)
    fake.issues[iid]["attachments"].clear()
    fake.person_edit(iid, title="person bravo card")
    out = lo.flush(board, a, tr)
    assert out.status != lo.CONFIRMED and "IssueUpdate" not in fake.ops()
    assert fake.issues[iid]["title"] == "person bravo card" and "unconfirmed_create_differs" in tr.last_refusal


NATIVE = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"


def _native(fake, last_actor=None):
    fake.issues[NATIVE] = {
        "id": NATIVE, "title": "native alpha", "description": "native synthetic note", "priority": 0, "team": TEAM,
        "creator": PERSON, "attachments": {}, "history": [("2026-12-16T09:00:00.000Z", last_actor)] if last_actor
        else [], "updatedAt": "2026-12-16T09:00:00.000Z"}


def test_issue_without_our_record_is_counted_and_not_taken_in(board, tmp_path, monkeypatch, capsys):
    """Native intake is not part of this slice: an issue a person made in Linear is skipped, never imported,
    never mapped, never sent back."""
    fake = FakeLinear()
    tr = _transport(board, fake)
    _native(fake, last_actor=ME)
    fake.person_comment(NATIVE, "8192a3b4-c5d6-4be2-93a4-7f8091a2b3c4", "a person wrote this")
    assert tr.list_issues(None).issues == () and tr.native_skipped == {NATIVE}
    assert not [op for op in fake.ops() if not lt.DOCS[op].startswith("query")]


def test_linear_sync_reports_a_skipped_native_issue_and_writes_nothing(tmp_path, monkeypatch, capsys,
                                                                       all_assignees_spawnable):
    _cli_board(tmp_path, monkeypatch).close()
    fake = FakeLinear()
    _native(fake)
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,
                                 token_source=lambda: "token-synthetic") == 0
    assert "native: skipped 1 issue(s)" in capsys.readouterr().out
    assert not [op for op, _ in fake.requests if not lt.DOCS[op].startswith("query")]
    with contextlib.closing(kb.connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0


# --- the CLI verb -------------------------------------------------------------------------------------------------------

def _cli_board(tmp_path, monkeypatch, backend="linear"):
    home = tmp_path / "cli-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_DB", "HERMES_KANBAN_HOME", "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT"):
        monkeypatch.delenv(var, raising=False)
    (kb.kanban_home() / "config.yaml").write_text(
        f"kanban:\n  backend:\n    boards:\n      default: {backend}\n  linear:\n    boards:\n      default:\n"
        f"        namespace: {NS}\n        team_id: {TEAM}\n        workspace_id: {ORG}\n", encoding="utf-8")
    kb.init_db()
    return kb.connect()


def test_linear_sync_refuses_a_board_whose_backend_is_not_linear(tmp_path, monkeypatch, capsys):
    _cli_board(tmp_path, monkeypatch, backend="hermes").close()
    fake = FakeLinear()
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post, token_source=lambda: "token-synthetic") == 2
    assert fake.requests == [] and "is not kanban.backend.boards.default: linear" in capsys.readouterr().err


def test_linear_sync_refuses_a_default_wide_linear_backend(tmp_path, monkeypatch, capsys):
    """e83ca42ce19f: only a named entry for this board opts it in; a scalar or default-wide value never does."""
    _cli_board(tmp_path, monkeypatch).close()
    cfg = kb.kanban_home() / "config.yaml"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace("  backend:\n    boards:\n      default: linear\n",
                                                           "  backend: linear\n"), encoding="utf-8")
    fake = FakeLinear()
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,
                                 token_source=lambda: "token-synthetic") == 2
    assert fake.requests == []


def test_a_person_edit_reaches_a_card_this_board_already_sent(tmp_path, monkeypatch, all_assignees_spawnable):
    """Live two-card run 2026-12-16 (KAN-316/317): a confirmed send left its capture row behind, so inbound skipped
    every sent card as pending and a person's description edit never arrived. Confirmation clears the row."""
    conn = _cli_board(tmp_path, monkeypatch)
    card = kb.create_task(conn, title="alpha card", body="synthetic fixture note")
    conn.close()
    fake = FakeLinear()
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,))
    sync = lambda: kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,  # noqa: E731
                                         token_source=lambda: "token-synthetic")
    assert sync() == 0
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED
        assert conn.execute("SELECT COUNT(*) FROM kanban_capture_dirty WHERE key = ?", (card,)).fetchone()[0] == 0
        iid = _rid(conn, "card", card)
    fake.person_edit(iid, description="synthetic record green")
    assert sync() == 0
    with contextlib.closing(kb.connect()) as conn:
        assert kb.get_task(conn, card).body.endswith("synthetic record green")
        assert lo.card_state(conn, card) == lo.CONFIRMED   # inbound acked its own edit: nothing to send back
        kb.archive_task(conn, card)   # Prism 8ede8957fd86: the next outbound send is not a false person_edit hold
    assert sync() == 0
    with contextlib.closing(kb.connect()) as conn:
        assert lo.card_state(conn, card) == lo.CONFIRMED
    assert fake.issues[iid]["description"].endswith("synthetic record green")


def test_linear_sync_prints_pending_with_reason_and_exits_3(tmp_path, monkeypatch, capsys, all_assignees_spawnable):
    conn = _cli_board(tmp_path, monkeypatch)
    good = kb.create_task(conn, title="alpha card", body="")
    bad = kb.create_task(conn, title="Customer invoice 4411 overdue", body="")
    conn.close()
    fake = FakeLinear()
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post, token_source=lambda: "token-synthetic") == 3
    out = capsys.readouterr().out
    assert out.splitlines()[0].startswith("poll: pages=1 ")
    assert f"pending {bad}: card {bad}: egress:field_unapproved:title" in out and good not in out
    assert "invoice" not in fake.sent_text()
    with contextlib.closing(kb.connect()) as conn:
        kb.archive_task(conn, bad)  # archive is a status change; the title still may not leave
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=True), post=fake.post, token_source=lambda: "token-synthetic") == 3
    with contextlib.closing(kb.connect()) as conn:
        kb.edit_task(conn, bad, title="charlie card")
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post, token_source=lambda: "token-synthetic") == 0
    assert len(fake.issues) == 2


@pytest.mark.parametrize("mode", ["single", "batch", "dry_run"])
def test_confirmed_comment_edit_conflicts_without_recreating_it(tmp_path, monkeypatch, capsys,
                                                               all_assignees_spawnable, mode):
    fake = FakeLinear()
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,))
    conn = _cli_board(tmp_path, monkeypatch)
    card = kb.create_task(conn, title="alpha card", body="")
    other = kb.create_task(conn, title="bravo card", body="")
    original, edited = "synthetic comment alpha", "synthetic comment bravo"
    cid = kb.add_comment(conn, card, "lane-a", original)
    key = str(cid)
    tr = _transport(conn, fake)
    sync = lambda dry: kcli._cmd_linear_sync(  # noqa: E731
        argparse.Namespace(rebuild=False, dry_run=dry), post=fake.post, token_source=lambda: "token-synthetic")
    assert sync(False) == 0
    rid = _rid(conn, "comment", key)
    confirmed = conn.execute("SELECT generation FROM kanban_linear_out_confirmed WHERE kind='comment' AND key=?",
                             (key,)).fetchone()[0]
    with kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (edited, cid))
    pending = lo.unconfirmed(conn, card)
    assert len(pending) == 1 and pending[0][:2] == ("comment", key) and pending[0][2] > confirmed
    capsys.readouterr()

    fresh = kb.add_comment(conn, other, "lane-a", "synthetic comment charlie") if mode == "batch" else None
    for attempt in range(2):
        start = len(fake.http)
        request_start = len(fake.requests)
        if mode == "dry_run":
            assert sync(True) == 3
            report = capsys.readouterr().out
            assert f"conflict {card}: comment {key}: comment_edit_append_only" in report
            assert "comments=0 links=0 (mutating requests=0)" in report
        else:
            if mode == "batch":
                outcomes = lo.flush_cards(conn, [card, other], tr)
                assert outcomes[other].status == lo.CONFIRMED
                out = outcomes[card]
            else:
                out = lo.flush(conn, card, tr)
            assert out.status == lo.CONFLICT and out.sent == out.confirmed == 0
            assert out.reason.startswith(f"comment {key}: comment_edit_append_only")
            assert "new comment" in out.reason
        creates = [v["input"]["id"] for op, v in fake.requests[request_start:] if op == "CommentCreate"]
        expected_create = [_rid(conn, "comment", str(fresh))] if fresh is not None and attempt == 0 else []
        assert creates == expected_create
        assert fake.http[start:].count("WriteBatch") == 2 * len(expected_create)
        assert fake.comments[rid]["body"] == original
        assert conn.execute("SELECT body FROM task_comments WHERE id = ?", (cid,)).fetchone()[0] == edited
        assert lo.unconfirmed(conn, card) == pending
        assert conn.execute("SELECT generation FROM kanban_linear_out_confirmed WHERE kind='comment' AND key=?",
                            (key,)).fetchone()[0] == confirmed
        assert _rid(conn, "comment", key) == rid
    if fresh is not None:
        assert fake.comments[_rid(conn, "comment", str(fresh))]["body"] == "synthetic comment charlie"
    with kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET body = ? WHERE id = ?", (original, cid))
    start = len(fake.http)
    assert lo.flush(conn, card, tr) == lo.Outcome(lo.CONFIRMED, "", 0, 1)
    assert "CommentCreate" not in fake.http[start:] and not lo.unconfirmed(conn, card)
    conn.close()


# --- the gate's transport: kanban_linear_out.linear_gate -> build -> bind on the flush connection -------------------

def test_gate_flushes_through_the_real_transport_bound_to_the_flush_connection(tmp_path, monkeypatch,
                                                                               all_assignees_spawnable):
    """The seam between the backend switch and this module: with no injected fake transport, a card on a linear
    board is created in Linear and confirmed by the gate's own bounded flush."""
    conn = _cli_board(tmp_path, monkeypatch)
    fake = FakeLinear()
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,))
    lo.enroll(conn, NS)
    card = kb.create_task(conn, title="alpha card", body="")
    gate = lo.linear_gate(conn, build=lambda e: lt.build(e, post=fake.post, token_source=lambda: "token-synthetic"))
    assert isinstance(gate.transport, lt.Unbound) and fake.requests == []   # building sends nothing
    assert lo._flush_bounded(lo.board_path(conn), gate, [card]) == []
    assert len(fake.issues) == 1 and lo.card_state(conn, card) == lo.CONFIRMED
    fake.requests.clear()
    assert lo._flush_bounded(lo.board_path(conn), gate, []) == [] and fake.requests == []   # no work: no request
    conn.close()


def test_gate_without_credentials_leaves_the_card_pending_and_sends_nothing(tmp_path, monkeypatch,
                                                                            all_assignees_spawnable):
    from hermes_cli import kanban_mirror_sender as kms
    conn = _cli_board(tmp_path, monkeypatch)
    for var in (kms.ENV_CLIENT_ID, kms.ENV_CLIENT_SECRET):
        monkeypatch.delenv(var, raising=False)
    lo.enroll(conn, NS)
    card = kb.create_task(conn, title="alpha card", body="")
    gate = lo.linear_gate(conn)   # the real build: no credentials in the environment
    assert not isinstance(gate.transport, lt.Unbound)
    (held,) = lo._flush_bounded(lo.board_path(conn), gate, [card])
    assert held[0] == lo.PENDING and lo.card_state(conn, card) == lo.PENDING
    conn.close()


# --- W3 round 1, property 3: an enrolled file syncs as its stored board; credentials by the caller's scope ----------

def test_linear_sync_through_an_alias_syncs_the_enrolled_file_as_its_stored_board(tmp_path, monkeypatch, capsys,
                                                                                   all_assignees_spawnable):
    """7c79c11eb4bf: the alias's own entry (absent, or a copy of the source's) is never consulted for an enrolled
    file; the owner row names the board, and its settings drive the sync."""
    conn = _cli_board(tmp_path, monkeypatch)
    fake = FakeLinear()
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,))
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,
                                 token_source=lambda: "token-synthetic") == 0     # first enrolment, as default
    card = kb.create_task(conn, title="alpha card", body="")
    source = Path(lo.board_path(conn))
    conn.close()
    kb.create_board("alias")
    alias = kb.board_dir("alias") / "kanban.db"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{alias}{suffix}").unlink(missing_ok=True)
    alias.symlink_to(source)
    kb._INITIALIZED_PATHS.clear()
    cfg = kb.kanban_home() / "config.yaml"
    for configured in (False, True):
        if configured:   # the alias named with the source's settings: still the stored board that syncs
            cfg.write_text(cfg.read_text(encoding="utf-8").replace("      default: linear\n",
                                                                   "      default: linear\n      alias: linear\n")
                           + f"      alias:\n        namespace: {NS}\n        team_id: {TEAM}\n"
                             f"        workspace_id: {ORG}\n", encoding="utf-8")
            with contextlib.closing(kb.connect()) as c:
                kb.edit_task(c, card, title="alpha two")
        with kb.scoped_current_board("alias"):
            rc = kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,
                                       token_source=lambda: "token-synthetic")
        assert rc == 0, (configured, capsys.readouterr())
        with contextlib.closing(kb.connect()) as c:
            assert lo.card_state(c, card) == lo.CONFIRMED
            assert c.execute("SELECT board FROM kanban_linear_out_meta").fetchone()[0] == "default"



def test_linear_sync_through_a_hard_link_alias_is_refused_as_repair(tmp_path, monkeypatch, capsys,
                                                                     all_assignees_spawnable):
    """7c79c11eb4bf: a hard link is the same inode under another name, with its own WAL, SHM and sync lock; it is
    not the stored board's own file, so sync and the gate on it are refused as needing repair, never run."""
    conn = _cli_board(tmp_path, monkeypatch)
    fake = FakeLinear()
    monkeypatch.setattr(lt, "READ_DELAYS", (0.0,))
    assert kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,
                                 token_source=lambda: "token-synthetic") == 0
    source = Path(lo.board_path(conn))
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    kb.create_board("alias")
    alias = kb.board_dir("alias") / "kanban.db"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{alias}{suffix}").unlink(missing_ok=True)
    os.link(source, alias)
    kb._INITIALIZED_PATHS.clear()
    calls = len(fake.requests)
    with kb.scoped_current_board("alias"):
        rc = kcli._cmd_linear_sync(argparse.Namespace(rebuild=False), post=fake.post,
                                   token_source=lambda: "token-synthetic")
        err = capsys.readouterr().err
        assert rc == 2 and lo.REFUSE_REPAIR in err, err
        with contextlib.closing(kb.connect()) as c:
            with pytest.raises(lo.LinearOutRefused) as exc:
                lo.linear_gate(c)
            assert exc.value.code == lo.REFUSE_REPAIR
    assert len(fake.requests) == calls                                     # nothing reached the fake Linear


def test_build_reads_credentials_through_the_callers_secret_scope(monkeypatch):
    """2fdd805fd54e: a bound profile scope wins over the launch process's environment."""
    from agent.secret_scope import reset_secret_scope, set_secret_scope
    from hermes_cli import kanban_mirror_sender as kms
    from hermes_cli import linear_client as lc
    minted = []
    monkeypatch.setattr(lc, "mint_token_expiring",
                        lambda url, cid, secret: minted.append((cid, secret)) or ("token", None))
    monkeypatch.setenv(kms.ENV_CLIENT_ID, "launch-id")
    monkeypatch.setenv(kms.ENV_CLIENT_SECRET, "launch-secret")
    settings = {"team_id": TEAM, "workspace_id": ORG, "namespace": NS}
    token = set_secret_scope({kms.ENV_CLIENT_ID: "scoped-id", kms.ENV_CLIENT_SECRET: "scoped-secret"})
    try:
        unbound = lt.build(settings)
    finally:
        reset_secret_scope(token)
    unbound.token_source()
    assert minted == [("scoped-id", "scoped-secret")]
    monkeypatch.delenv(kms.ENV_CLIENT_ID)
    with pytest.raises(lt.TransportRefused):
        lt.build(settings)
