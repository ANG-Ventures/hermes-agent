"""One-way kanban mirror sender: a reconcile loop that remembers nothing it sent (store slice 2).

Each pass makes the destination team equal to the egress projection of every enrolled board, then
forgets. Linear cannot refuse a stale write and its reads can lag a confirmed one, so no per-write
bookkeeping could prove the destination current; the next pass that compares a record repairs it.
Issue fields are compared every pass; comments and relations for cards the capture table marks dirty
since the last clean pass (a read-only hint, never acknowledged) plus a slice covering every card once
per sweep. The gate (kill switch, enrollment fingerprint, pause) is checked before EVERY request.
A write goes only to an issue this pass's own listing showed in the destination team whose id is the
uuid5 of its card (a pass that created issues lists again before their comments and relations).
Linear has no team-scoped token or mutation, so a record moved to another team after this pass
listed it can receive every write the pass still owes it, until a detail read shows it outside the
team (its id leaves the owned set at once) or the pass ends. No request is sent later than
``max_pass_s`` (default 300 s) after the reply to the pass's first listing page: the pass ends
there, unclean, and the next one starts at once with a fresh listing. The next listing shows the
record outside the team: nothing more is written to it and one alarm line is raised.
Relations are created, never deleted: a link removed locally is counted ``held`` in the status.
The board is opened read-only; ``<kanban home>/kanban-mirror/`` holds ``paused/<board>``,
``status.json`` (last pass per board) and ``KILL``. Usage: ``python -m hermes_cli.kanban_mirror_sender
start|status|pause [--board SLUG ...] [--resume]`` (start reads the KANBAN_MIRROR_* environment).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli import kanban_mirror_egress as eg
from hermes_cli import linear_client as lc

LINEAR_API_URL, LINEAR_TOKEN_URL = "https://api.linear.app/graphql", "https://api.linear.app/oauth/token"
ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_TEAM_ID = (
    "KANBAN_MIRROR_CLIENT_ID", "KANBAN_MIRROR_CLIENT_SECRET", "KANBAN_MIRROR_TEAM_ID")
STATE_NAMES = ("Triage", "Todo", "Scheduled", "Ready", "Running", "Blocked", "Review", "Done", "Archived")
# The measured contract: quotas, bounds, page sizes. Complexity estimates follow Linear's model (1 per
# object, 0.1 per field, connections times ``first``); a reply's X-Complexity replaces the estimate.
POLL_S, BUDGET_SHARE, REQUESTS_PER_HOUR, COMPLEXITY_PER_HOUR = 60.0, 0.5, 5000, 2_000_000
MAX_TITLE, MAX_DESCRIPTION, MAX_COMMENT = 255, 250_000, 100_000
PAGE, DETAIL_BATCH, LIST_COST, DETAIL_COST, WRITE_COST = 250, 25, 1000, 400, 10
_ID_NS = uuid.UUID("6f1c2b0e-5d3a-5c7e-9a41-2b8d0e7f4c19")
_ISSUE = "id title description archivedAt team { id } state { id name }"
_PAGEINFO = "pageInfo { hasNextPage endCursor }"
_CHILD = {"comments": ("id body user { id }", 200), "relations": ("id type relatedIssue { id }", 50)}
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")  # the kanban board slug: no separator, no dot
# mutation name -> (result field, argument declarations, arguments)
_MUTATIONS = {
    "IssueCreate": ("issueCreate", "$input: IssueCreateInput!", "input: $input"),
    "IssueUpdate": ("issueUpdate", "$id: String!, $input: IssueUpdateInput!", "id: $id, input: $input"),
    "IssueArchive": ("issueArchive", "$id: String!", "id: $id"),
    "IssueUnarchive": ("issueUnarchive", "$id: String!", "id: $id"),
    "CommentCreate": ("commentCreate", "$input: CommentCreateInput!", "input: $input"),
    "CommentUpdate": ("commentUpdate", "$id: String!, $input: CommentUpdateInput!", "id: $id, input: $input"),
    "CommentDelete": ("commentDelete", "$id: String!", "id: $id"),
    "RelationCreate": ("issueRelationCreate", "$input: IssueRelationCreateInput!", "input: $input"),
}
DOCS = {
    "Team": "query Team($id: String!) { team(id: $id) { id states(first: 100) { nodes { id name } } } }",
    "Viewer": "query Viewer { viewer { id } }",
    "MirrorIssues": ("query MirrorIssues($marker: String!, $first: Int!, $after: String) { issues(first: $first,"
                     " after: $after, includeArchived: true, filter: { description: { contains: $marker } })"
                     f" {{ nodes {{ {_ISSUE} }} {_PAGEINFO} }} }}"),
    "MirrorDetail": ("query MirrorDetail($ids: [ID!]!, $first: Int!) { issues(first: $first, filter: { id: { in:"
                     " $ids } }) { nodes { id team { id } " + " ".join(
                         f"{k}(first: {n}) {{ nodes {{ {f} }} {_PAGEINFO} }}" for k, (f, n) in _CHILD.items())
                     + " } } }"),
    "MoreComments": ("query MoreComments($id: String!, $after: String) { issue(id: $id) { comments(first: 200,"
                     f" after: $after) {{ nodes {{ {_CHILD['comments'][0]} }} {_PAGEINFO} }} }} }}"),
    **{op: f"mutation {op}({decl}) {{ {res}({args}) {{ success }} }}" for op, (res, decl, args) in _MUTATIONS.items()},
}
_ISSUE_ID_OPS = ("IssueUpdate", "IssueArchive", "IssueUnarchive")
HALT_AUTH, HALT_REDIRECT, HALT_PIN, HALT_STATES, FOREIGN = (
    "auth_failed", "redirect", "team_pin_refused", "team_states_missing", "foreign_record")
HALTS = {HALT_AUTH, HALT_REDIRECT, HALT_PIN, HALT_STATES, FOREIGN}


@dataclass(frozen=True)
class Config:
    sweep_s: float = 3600.0
    timeout_s: float = 30.0
    max_pass_s: float = 300.0  # no request later than this after the first listing reply


def cost_of(op: str, variables: dict) -> int:
    n = len(variables.get("ids") or ()) or 1
    return {"MirrorIssues": LIST_COST, "MirrorDetail": DETAIL_COST * n, "MoreComments": DETAIL_COST}.get(op, WRITE_COST)


class _Halt(Exception):
    """This board's pass ends here; ``code`` names the alarm ('' = the gate refused: no alarm)."""


def mirror_dir() -> Path:
    from hermes_cli import kanban_db as kb
    return kb.kanban_home() / "kanban-mirror"


def mirror_boards() -> list[str]:
    from hermes_cli import kanban_backend_setting as kbs
    try:
        boards = (kbs._board_owner_kanban_section().get("mirror") or {}).get("boards") or {}
    except Exception:
        return []
    return sorted(b for b in boards if isinstance(b, str)) if isinstance(boards, dict) else []


def pause_flag(home: Path, slug: object, enrolled: list) -> Optional[Path]:
    """Every pause flag path is built here: None unless ``slug`` is an enrolled, canonical board slug."""
    ok = isinstance(slug, str) and slug in enrolled and _SLUG.fullmatch(slug)
    return home / "paused" / slug if ok else None


def read_status(home: Path) -> dict:
    try:
        return json.loads((home / "status.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


@dataclass
class _Board:
    slug: str
    conn: object
    namespace: str
    fingerprint: str
    marker: str
    owned: set = field(default_factory=set)  # listed in the team this pass, id == uuid5 of its card
    listed_at: Optional[float] = None  # reply time of this pass's first listing page
    raised: set = field(default_factory=set)
    stats: dict = field(default_factory=lambda: dict(requests=0, writes=0, refused=0, failed=0, pending=0, held=0,
                                                             expired=0))


class Sender:
    def __init__(self, team_id: str, token_source: Callable[[], str], *, api_url: str = LINEAR_API_URL,
                 config: Config = Config(), clock: Any = None, post: Callable = lc.http_post,
                 home: Optional[Path] = None, boards: Optional[list[str]] = None,
                 alarm: Optional[Callable[[str], None]] = None) -> None:
        self.team_id, self.token_source, self.api_url, self.cfg = team_id, token_source, api_url, config
        self.now, self.sleep = (clock.now, clock.sleep) if clock else (time.time, time.sleep)
        self.post, self.only = post, set(boards or ())
        self.home = home or mirror_dir()
        self.alarm = alarm or (lambda line: print(line, file=sys.stderr, flush=True))
        self.pacer = lc.Pacer(REQUESTS_PER_HOUR, COMPLEXITY_PER_HOUR, BUDGET_SHARE, self.now)
        self.token, self.states, self.viewer = None, {}, None
        self.alarmed: set = set()

    # --- one request: pace, gate, pin, send ----------------------------------------------------------
    def _gate(self, b: _Board) -> None:
        enr, _ = eg.enrollment_gate(b.slug, designated_destination=self.team_id)
        flag = pause_flag(self.home, b.slug, mirror_boards())
        if (self.home / "KILL").exists() or enr is None or enr.fingerprint != b.fingerprint or not flag or flag.exists():
            raise _Halt("")

    def _req(self, b: _Board, op: str, variables: dict, anchor: str = "") -> Optional[tuple]:
        """``(data, error text)``; None when the outcome is unknown (the pass is then unclean). A read
        that answers with an error is unknown too: an incomplete read concludes nothing."""
        while True:
            cost = cost_of(op, variables)
            while (w := self.pacer.wait(cost)) > 0:
                self.sleep(w)
            if b.listed_at is not None and self.now() - b.listed_at > self.cfg.max_pass_s:
                b.stats["expired"] += 1  # pacing and Retry-After included: start over, fresh listing
                raise _Halt("")
            self._gate(b)
            if op in _MUTATIONS:
                try:
                    lc.check_team_pin(op, variables if not anchor else {**variables, "issueId": anchor},
                                      self.team_id, b.owned, _ISSUE_ID_OPS)
                except lc.TeamPinViolation:
                    raise _Halt(HALT_PIN) from None
            b.stats["requests"] += 1
            if self.token is None:
                try:
                    self.token = self.token_source()
                    continue
                except lc.TokenRefused:
                    raise _Halt(HALT_AUTH) from None
                except Exception:
                    return self._unknown(b)
            self.pacer.note(cost)
            b.stats["writes"] += op in _MUTATIONS
            try:
                r = lc.graphql(self.post, self.api_url, self.token, op, DOCS[op], variables, self.cfg.timeout_s)
            except Exception:  # timeout, dropped connection: the request may or may not have applied
                return self._unknown(b)
            self.pacer.reply(r)
            if 300 <= r.status < 400:
                raise _Halt(HALT_REDIRECT)
            if r.auth_failed:
                self.token = None
                raise _Halt(HALT_AUTH)
            if r.limited:
                continue  # pacing: wait, then the same request again
            if r.data is None or (op not in _MUTATIONS and r.error):
                return self._unknown(b)
            return r.data, r.error

    def _unknown(self, b: _Board) -> None:
        b.stats["failed"] += 1

    def _write(self, b: _Board, op: str, variables: dict, anchor: str = "") -> None:
        got = self._req(b, op, variables, anchor)
        err = got[1] if got else ""
        if got is None or (not err and (got[0].get(_MUTATIONS[op][0]) or {}).get("success")):
            return  # sent (an unknown outcome is already counted failed)
        if "already exists" in err or "conflict on insert" in err:
            b.stats["pending"] += 1  # our read missed it: the pass is unclean, so it is compared again
        elif not ("already archived" in err or ("not found" in err and op == "CommentDelete")):
            b.stats["failed"] += 1

    def _raise(self, b: _Board, code: str, detail: str = "") -> None:
        b.raised.add(code)
        if (b.slug, code) not in self.alarmed:
            self.alarmed.add((b.slug, code))
            self.alarm(f"ALARM kanban-mirror board={b.slug} code={code}{detail}: "
                       f"{'writes to that card stopped' if code == FOREIGN else 'board stopped'}, "
                       f"the board continues on SQLite")

    # --- desired state ------------------------------------------------------------------------------
    def rid(self, b: _Board, kind: str, key: str) -> str:
        return str(uuid.uuid5(_ID_NS, f"{b.namespace}/{b.fingerprint}/{kind}/{key}"))

    def _ours(self, b: _Board, issue: dict) -> bool:
        """Ownership by id: the issue id equals the uuid5 of the card its marker names. Text alone
        (a copied description) proves nothing."""
        tag = f"{b.marker} card="
        desc = issue.get("description") or ""
        key = (desc.rpartition(tag)[2].split() or [""])[0] if tag in desc else ""
        return bool(key) and issue.get("id") == self.rid(b, "card", key)

    @staticmethod
    def _cut(text: str, limit: int, cid: str) -> str:
        ptr = f" (cut, full text on {cid})"
        return text if len(text) <= limit else text[:max(0, limit - len(ptr))] + ptr

    def _desired(self, b: _Board) -> tuple[dict, set]:
        """``({card id: projected card}, every local card id)``; refused cards are counted."""
        from hermes_cli import kanban_db as kb
        ids = [t.id for t in kb.list_tasks(b.conn, include_archived=True)]
        parents = {cid: [p for p, _ in kb.parent_links(b.conn, cid)] for cid in ids}
        def closure(cid: str) -> list[str]:  # a card and its ancestors: a link graph closed under parents
            todo, out = [cid], []
            while todo:
                c = todo.pop()
                if c not in out and c in parents:
                    out.append(c)
                    todo += parents[c]
            return out
        batches: list = [{}]  # closed graphs packed into requests of at most eg.MAX_CARDS cards
        for cid in ids:
            more = closure(cid)
            if batches[-1] and len(batches[-1].keys() | set(more)) > eg.MAX_CARDS:
                batches.append({})
            batches[-1].update(dict.fromkeys(more))
        out: dict = {}
        for batch in batches:  # a refusal is isolated: each card of the batch with its ancestors only
            got = self._project(b, list(batch)) if batch else {}
            for cid in batch if got is None else ():
                one = self._project(b, closure(cid))
                out.update({cid: one[cid]} if one else {})
                b.stats["refused"] += one is None
            out.update(got or {})
        return out, set(ids)

    def _project(self, b: _Board, ids: list[str]) -> Optional[dict]:
        req, _ = eg.prepare(b.conn, b.slug, ids, designated_destination=self.team_id)
        sink: list = []
        if req is None or not eg.deliver(req, sink.append, designated_destination=self.team_id).ok:
            return None
        return {c["id"]: c for c in json.loads(sink[0])["cards"]}

    def _dirty(self, b: _Board, since: int) -> set:
        """Cards with a capture row newer than ``since`` (a hint; read only, never cleared)."""
        rows = b.conn.execute("SELECT kind, key FROM kanban_capture_dirty WHERE generation > ?", (since,)).fetchall()
        cards = {k for kind, key in rows for k in {"card": [key], "link": key.split(">")}.get(kind, [])}
        for cid in [int(key) for kind, key in rows if kind == "comment"]:
            row = b.conn.execute("SELECT task_id FROM task_comments WHERE id = ?", (cid,)).fetchone()
            cards |= {row[0]} if row else set()
        return cards

    # --- a pass -------------------------------------------------------------------------------------
    def run(self) -> None:
        while True:
            t0 = self.now()
            self.run_pass()
            self.sleep(max(0.0, POLL_S - (self.now() - t0)))  # a long pass stretches the interval

    def run_pass(self) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_capture as cap
        from hermes_cli import kanban_db_connect as kbc
        n, summary = max(1, round(self.cfg.sweep_s / POLL_S)), read_status(self.home)
        self.viewer = None  # the mirror's own app user, read once per pass
        enrolled = mirror_boards()
        for slug in enrolled:
            if pause_flag(self.home, slug, enrolled) is None:
                if ("", slug) not in self.alarmed:  # one line, never joined into a path
                    self.alarmed.add(("", slug))
                    self.alarm(f"kanban-mirror: skipped board key {slug!r}: not a canonical board slug")
                continue
            enr, _ = eg.enrollment_gate(slug, designated_destination=self.team_id)
            if (self.only and slug not in self.only) or enr is None or not kb.kanban_db_path(slug).exists():
                continue
            conn = kbc.connect(board=slug, readonly=True)
            b = _Board(slug, conn, enr.namespace, enr.fingerprint, f"kanban-mirror:{enr.fingerprint[:32]}")
            meta, prev = cap.enrollment(conn), summary.get(slug, {})
            clean = finished = False
            k = prev.get("pass", 0) + 1  # the sweep: pass k compares slice k mod n of n (a fixed cost per pass)
            try:
                dirty = self._dirty(b, prev.get("revision", 0)) if meta else set()
                pick = lambda cid: int(hashlib.sha256(cid.encode()).hexdigest(), 16) % n == k % n  # noqa: E731
                finished = self._board_pass(b, dirty, pick)
                clean = finished and b.stats["failed"] == b.stats["pending"] == 0
            except _Halt as h:
                if h.args[0]:
                    self._raise(b, h.args[0])
            finally:
                conn.close()
                if finished:  # a condition clears only on a pass that ran to its end without it
                    self.alarmed -= {(slug, c) for c in HALTS - b.raised}
                summary[slug] = {**b.stats, "at": self.now(), "clean": clean, "halted": sorted(b.raised), "pass": k,
                                 "revision": meta.revision if (clean and meta) else prev.get("revision", 0)}
                self.home.mkdir(parents=True, exist_ok=True)
                (self.home / "status.json.tmp").write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
                os.replace(self.home / "status.json.tmp", self.home / "status.json")

    def _board_pass(self, b: _Board, dirty: set, pick: Callable[[str], bool]) -> bool:
        if not self.states:
            got = self._req(b, "Team", {"id": self.team_id})
            if got is None:
                return False
            nodes = ((got[0].get("team") or {}).get("states") or {}).get("nodes") or []
            self.states = {s["name"]: s["id"] for s in nodes if s.get("name") in STATE_NAMES}
            if len(self.states) != len(STATE_NAMES):
                self.states = {}
                raise _Halt(HALT_STATES)
        if self.viewer is None:
            got = self._req(b, "Viewer", {})
            self.viewer = ((got[0].get("viewer") or {}).get("id") if got else None) or None
            if self.viewer is None:
                return False
        desired, local = self._desired(b)
        todo, compare = list(desired), []
        for again in (False, True):  # a pass that created issues lists once more: their children follow now
            remote, after = {}, None
            while True:  # every issue with our marker, in any team (a moved record must be seen)
                got = self._req(b, "MirrorIssues", {"marker": b.marker, "first": PAGE, "after": after})
                if got is None:
                    return False
                page = got[0].get("issues") or {}
                b.listed_at = self.now() if b.listed_at is None else b.listed_at
                remote.update({i["id"]: i for i in page.get("nodes") or []})
                if not (page.get("pageInfo") or {}).get("hasNextPage"):
                    break
                after = page["pageInfo"]["endCursor"]
            b.owned = {r for r, i in remote.items() if (i.get("team") or {}).get("id") == self.team_id
                       and self._ours(b, i)}
            created = []
            for cid in todo:
                card, rid = desired[cid], self.rid(b, "card", cid)
                tag, body = f"{b.marker} card={cid}", card["body"]
                want = {"title": self._cut(card["title"], MAX_TITLE, cid),
                        "description": self._cut(body, MAX_DESCRIPTION - len(tag) - 2, cid)
                        + ("\n\n" if body else "") + tag,
                        "stateId": self.states[card["status"].capitalize()]}
                got = remote.get(rid)
                if got is None:  # written to only once a listing shows it in the team
                    if again:
                        b.stats["pending"] += 1
                    else:
                        self._write(b, "IssueCreate", {"input": {"id": rid, "teamId": self.team_id, **want}})
                        created.append(cid)
                    continue
                if (got.get("team") or {}).get("id") != self.team_id:
                    self._raise(b, FOREIGN, f" card={cid}")
                    continue
                b.owned.add(rid)
                if got.get("archivedAt"):
                    self._write(b, "IssueUnarchive", {"id": rid})
                if (got.get("title"), got.get("description"), (got.get("state") or {}).get("id")) != tuple(want.values()):
                    self._write(b, "IssueUpdate", {"id": rid, "input": want})
                if cid in dirty or pick(cid) or got.get("archivedAt") or again:
                    compare.append(cid)
            if not created:
                break
            todo = created
        mine = {self.rid(b, "card", cid) for cid in local}
        for rid, issue in remote.items():  # a card that left the board: archive its issue
            if rid in b.owned and rid not in mine and not issue.get("archivedAt"):
                self._write(b, "IssueArchive", {"id": rid})
        compare = [c for c in dict.fromkeys(compare) if self.rid(b, "card", c) in b.owned]
        for i in range(0, len(compare), DETAIL_BATCH):
            batch = {self.rid(b, "card", c): c for c in compare[i:i + DETAIL_BATCH]}
            got = self._req(b, "MirrorDetail", {"ids": list(batch), "first": len(batch)})
            nodes = {n.get("id"): n for n in ((got[0].get("issues") or {}).get("nodes") or [])} if got else {}
            for rid, cid in batch.items():  # shown outside the team: out of the owned set before any write
                if rid in nodes and (nodes[rid].get("team") or {}).get("id") != self.team_id:
                    b.owned.discard(rid)
                    self._raise(b, FOREIGN, f" card={cid}")
            for rid, cid in batch.items():
                node = nodes.get(rid)
                if node is None or rid not in b.owned:
                    b.stats["failed"] += got is not None  # not read (or moved): unknown, next pass again
                    continue
                comments = self._pages(b, rid, node.get("comments") or {})
                if comments is not None:  # a comment list not read to its last page: no conclusion
                    self._children(b, cid, rid, comments, (node.get("relations") or {}).get("nodes"), desired)
        return True

    def _pages(self, b: _Board, rid: str, first: dict) -> Optional[list]:
        nodes, info = list(first.get("nodes") or []), first.get("pageInfo") or {}
        while info.get("hasNextPage"):
            got = self._req(b, "MoreComments", {"id": rid, "after": info.get("endCursor")})
            conn = ((got[0].get("issue") or {}).get("comments") or {}) if got else {}
            if not conn:
                b.stats["failed"] += got is not None
                return None
            nodes, info = nodes + list(conn.get("nodes") or []), conn.get("pageInfo") or {}
        return nodes

    def _children(self, b: _Board, cid: str, rid: str, comments: list, relations: Optional[list],
                  desired: dict) -> None:
        """Comments ours only when written by the mirror's app user: create, update in place, delete
        what the projection no longer has. Relations (on the parent's issue; ``blocks``, else
        ``related``) are created when none of that type to that owned issue is listed (one page: a
        duplicate create is a no-op at the provider) and never deleted."""
        from hermes_cli import kanban_db as kb
        card = desired[cid]
        have = {c["id"]: c["body"] for c in comments if (c.get("user") or {}).get("id") == self.viewer}
        local = kb.list_comments(b.conn, cid)
        if [c.body for c in local] == [c["body"] for c in card["comments"]]:  # else changed under us: next pass
            want = {self.rid(b, "comment", str(c.id)): self._cut(c.body, MAX_COMMENT, cid) for c in local}
            for crid, body in want.items():
                if crid not in have:
                    self._write(b, "CommentCreate", {"input": {"id": crid, "issueId": rid, "body": body}})
                elif have[crid] != body:
                    self._write(b, "CommentUpdate", {"id": crid, "input": {"body": body}}, anchor=rid)
            for crid in set(have) - set(want):
                self._write(b, "CommentDelete", {"id": crid}, anchor=rid)
        want_rel = {("blocks" if lk["kind"] == "blocks" else "related", self.rid(b, "card", child))
                    for child, c in desired.items() for lk in c["links"] if lk["parent"] == cid}
        if relations is None:  # not read: no conclusion
            b.stats["failed"] += 1
            return
        listed = {(r.get("type"), (r.get("relatedIssue") or {}).get("id")) for r in relations}
        b.stats["held"] += len({k for k in listed - want_rel if k[1] in b.owned})  # link removal not mirrored
        for rtype, child in sorted(want_rel - listed):
            if child in b.owned:
                self._write(b, "RelationCreate", {"input": {"issueId": rid, "relatedIssueId": child, "type": rtype}})


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hermes_cli.kanban_mirror_sender",
                                 epilog=f"start reads {ENV_CLIENT_ID}, {ENV_CLIENT_SECRET} and {ENV_TEAM_ID}.")
    ap.add_argument("command", choices=("start", "status", "pause"))
    ap.add_argument("--board", action="append", default=[])
    ap.add_argument("--resume", action="store_true")
    args, home = ap.parse_args(argv), mirror_dir()
    enrolled = mirror_boards()
    bad = [s for s in args.board if pause_flag(home, s, enrolled) is None]
    if bad:  # checked before any flag file is touched
        print(f"refused: not an enrolled board: {', '.join(bad)}")
        return 2
    for s in [s for s in enrolled if pause_flag(home, s, enrolled) is None]:
        print(f"skipped: board key {s!r} in kanban.mirror.boards is not a canonical board slug")
    boards = args.board or [s for s in enrolled if pause_flag(home, s, enrolled)]
    if args.command == "pause":
        (home / "paused").mkdir(parents=True, exist_ok=True)
        for flag in [pause_flag(home, s, enrolled) for s in boards]:
            flag.unlink(missing_ok=True) if args.resume else flag.touch()
        print(f"{'resumed' if args.resume else 'paused'}: {', '.join(boards) or 'none'}"
              f"{'' if args.resume else ' (at most the one request already in flight may still land)'}")
        return 0
    if args.command == "status":
        st = read_status(home)
        print(f"kill switch: {'SET' if (home / 'KILL').exists() else 'absent'}")
        for slug in sorted(set(boards) | set(st)):
            flag = pause_flag(home, slug, enrolled)
            print(f"board {slug}: paused={bool(flag and flag.exists())} last pass={json.dumps(st.get(slug))}")
        return 0
    env = {k: os.environ.get(k, "") for k in (ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_TEAM_ID)}
    if not all(env.values()):
        print(f"refused: missing environment {', '.join(k for k, v in env.items() if not v)}")
        return 2
    from hermes_cli import kanban_db_connect as kbc
    home.mkdir(parents=True, exist_ok=True)
    lock = open(home / "sender.lock", "a+", encoding="utf-8")  # noqa: SIM115 - held while the loop runs
    if not kbc._try_lock_nb(lock):
        print("refused: another sender is running")
        return 1
    print(f"sender started: boards={','.join(args.board) or 'all enrolled'}", flush=True)
    Sender(env[ENV_TEAM_ID], lambda: lc.mint_token(LINEAR_TOKEN_URL, env[ENV_CLIENT_ID], env[ENV_CLIENT_SECRET]),
           boards=args.board, home=home).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
