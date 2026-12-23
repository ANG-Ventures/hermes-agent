"""One-way kanban mirror sender: a reconcile loop that remembers nothing it sent (store slice 2).

Each pass makes the destination team equal to the egress projection of every enrolled board.
Linear cannot refuse a stale write and its reads can lag a confirmed one, so no per-write
bookkeeping could prove the destination current; the next pass that compares a record repairs it.
Issue fields are compared every pass. Comments and relations are compared for at most a budget's
worth of cards per pass: the cards the capture table marks dirty since the watermark (a read-only
hint, never acknowledged) first, then a sweep from a rotating cursor that keeps at least
``sweep_share`` of that budget, so every card is reached within ceil(cards / slot) advancing
passes (a pass that expires does not count). The watermark moves only over cards compared: to the
pass's revision when every dirty card fitted, or to the revision a lap of the cursor began at once
that lap ran clean. A card whose child read was incomplete is retried next pass while it is still
dirty, otherwise at the next lap (the pass is unclean, the watermark holds). A card whose issue a
listing shows in another team is counted pending. The gate (kill switch,
enrollment fingerprint, pause) is checked before EVERY request.
A write goes only to an issue this pass saw in the destination team whose id is the ``rid`` of its
card: from its own listing (a pass that created issues lists again before their children), or,
when a create is answered duplicate-id (a marker lost, a stale read), from a direct read of that id
(the description write then restores the marker). Any id a reply shows in another team is denied
for the rest of the pass, as issue and as link endpoint, whatever a later reply says.
A card the projection definitely refuses has its issue archived; a projection error decides
nothing and leaves the pass unclean. Comments are ours only when the id is the ``rid`` of a local
comment: created and updated, never deleted. Relations are created, never deleted. A comment or
relation the projection no longer has is counted ``held_comments`` / ``held`` in the status.
Named limits. (1) Linear has no team-scoped token or mutation: a record moved to another team
after this pass saw it can receive every write the pass still owes it, until a reply shows it
outside the team or the pass ends. No request is sent later than ``max_pass_s`` (default 300 s,
monotonic) after the reply to the pass's first listing page: the pass ends there, unclean, and the
next starts with a fresh listing. (2) The marker derives from the enrollment fingerprint; ids
from the fingerprint, ``_ID_NS``, the record kind and its key. The fingerprint hashes the egress
``SCHEMA`` constant, the board slug, the backend value, the namespace and the destination: changing
any of them makes new ids and a new marker, a second mirror that cannot see the first. Changing
``_ID_NS`` changes ids only: the old records stay listed and are rejected by id. Either way retire
the old records by hand first. (3)
``status.json`` is an input (watermark, cursor, lap): after a kill before it is replaced, the next
pass replays from the older entry (cards compared again, none skipped). (4) An issue whose marker
was removed remotely is found only through a create; once its card is deleted or refused no create
is sent, so no pass sees it and it stays live.
The board is opened read-only; ``<kanban home>/kanban-mirror/`` holds ``paused/<board>``,
``status.json`` and ``KILL``. Usage: ``python -m hermes_cli.kanban_mirror_sender
start|status|pause [--board SLUG ...] [--resume]`` (start reads the KANBAN_MIRROR_* environment).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli import kanban_mirror_egress as eg
from hermes_cli import linear_client as lc

LINEAR_API_URL, LINEAR_TOKEN_URL = "https://api.linear.app/graphql", "https://api.linear.app/oauth/token"
ENV_CLIENT_ID, ENV_CLIENT_SECRET, ENV_TEAM_ID = (
    "KANBAN_MIRROR_CLIENT_ID", "KANBAN_MIRROR_CLIENT_SECRET", "KANBAN_MIRROR_TEAM_ID")
STATE_NAMES = ("Backlog", "Triage", "Todo", "Scheduled", "Ready", "Running", "Blocked", "Review", "Done", "Archived")
# The measured contract: quotas, bounds, page sizes. Complexity estimates follow Linear's model (1 per
# object, 0.1 per field, connections times ``first``); a reply's X-Complexity replaces the estimate.
# Egress caps bodies (8,000) and comments (4,000) far below Linear's 250,000 / 100,000: no cut needed.
POLL_S, BUDGET_SHARE, REQUESTS_PER_HOUR, COMPLEXITY_PER_HOUR = 60.0, 0.5, 5000, 2_000_000
MAX_TITLE = 255
PAGE, DETAIL_BATCH, LIST_COST, DETAIL_COST, WRITE_COST = 250, 25, 1000, 400, 10
_ID_NS = uuid.UUID("6f1c2b0e-5d3a-5c7e-9a41-2b8d0e7f4c19")
_ISSUE = "id title description archivedAt team { id } state { id }"
_PAGEINFO = "pageInfo { hasNextPage endCursor }"
_CHILD = {"comments": ("id body", 200), "relations": ("type relatedIssue { id }", 50)}
_MORE = {"comments": "MoreComments", "relations": "MoreRelations"}
_DEFINITE = {eg.FIELD_UNAPPROVED, eg.STATUS_UNAPPROVED, eg.GRAPH_LIMIT}  # a verdict; a refused parent takes its child
_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")  # the kanban board slug: no separator, no dot
# mutation name -> (result field, argument declarations, arguments)
_MUTATIONS = {
    "IssueCreate": ("issueCreate", "$input: IssueCreateInput!", "input: $input"),
    "IssueUpdate": ("issueUpdate", "$id: String!, $input: IssueUpdateInput!", "id: $id, input: $input"),
    "IssueArchive": ("issueArchive", "$id: String!", "id: $id"),
    "IssueUnarchive": ("issueUnarchive", "$id: String!", "id: $id"),
    "CommentCreate": ("commentCreate", "$input: CommentCreateInput!", "input: $input"),
    "CommentUpdate": ("commentUpdate", "$id: String!, $input: CommentUpdateInput!", "id: $id, input: $input"),
    "RelationCreate": ("issueRelationCreate", "$input: IssueRelationCreateInput!", "input: $input"),
}
DOCS = {
    "Team": "query Team($id: String!) { team(id: $id) { id states(first: 100) { nodes { id name } } } }",
    "Issue": f"query Issue($id: String!) {{ issue(id: $id) {{ {_ISSUE} }} }}",
    "MirrorIssues": ("query MirrorIssues($marker: String!, $first: Int!, $after: String) { issues(first: $first,"
                     " after: $after, includeArchived: true, filter: { description: { contains: $marker } })"
                     f" {{ nodes {{ {_ISSUE} }} {_PAGEINFO} }} }}"),
    "MirrorDetail": ("query MirrorDetail($ids: [ID!]!, $first: Int!) { issues(first: $first, filter: { id: { in:"
                     " $ids } }) { nodes { id team { id } " + " ".join(
                         f"{k}(first: {n}) {{ nodes {{ {f} }} {_PAGEINFO} }}" for k, (f, n) in _CHILD.items())
                     + " } } }"),
    **{op: (f"query {op}($id: String!, $after: String) {{ issue(id: $id) {{ {k}(first: {_CHILD[k][1]},"
            f" after: $after) {{ nodes {{ {_CHILD[k][0]} }} {_PAGEINFO} }} }} }}") for k, op in _MORE.items()},
    **{op: f"mutation {op}({decl}) {{ {res}({args}) {{ success }} }}" for op, (res, decl, args) in _MUTATIONS.items()},
}
_ISSUE_ID_OPS = ("IssueUpdate", "IssueArchive", "IssueUnarchive")
HALT_AUTH, HALT_REDIRECT, HALT_PIN, HALT_STATES, FOREIGN = (
    "auth_failed", "redirect", "team_pin_refused", "team_states_missing", "foreign_record")
HALTS = {HALT_AUTH, HALT_REDIRECT, HALT_PIN, HALT_STATES, FOREIGN}


@dataclass(frozen=True)
class Config:
    timeout_s: float = 30.0
    max_pass_s: float = 300.0  # no request later than this after the first listing reply
    sweep_share: float = 0.25  # of a pass's child work kept for the rotating sweep (0: none; tests only)


def cost_of(op: str, variables: dict) -> int:
    if op in _MUTATIONS:
        return WRITE_COST
    return LIST_COST if op == "MirrorIssues" else DETAIL_COST * (len(variables.get("ids") or ()) or 1)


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
    cursor: Optional[str] = None  # the sweep: last card compared in the current lap
    owned: set = field(default_factory=set)  # seen in the team this pass, id == rid of its card
    deny: set = field(default_factory=set)  # seen in another team in any reply this pass
    listed_at: Optional[float] = None  # monotonic reply time of this pass's first listing page
    wrapped: bool = False  # the cursor passed the last card: a lap ended
    fit: bool = False  # every dirty card was compared
    raised: set = field(default_factory=set)
    stats: dict = field(default_factory=lambda: dict(requests=0, writes=0, refused=0, failed=0, pending=0, held=0,
                                                             held_comments=0, expired=0))


class Sender:
    def __init__(self, team_id: str, token_source: Callable[[], str], *, api_url: str = LINEAR_API_URL,
                 config: Config = Config(), clock: Any = None, post: Callable = lc.http_post,
                 home: Optional[Path] = None, boards: Optional[list[str]] = None,
                 alarm: Optional[Callable[[str], None]] = None) -> None:
        self.team_id, self.token_source, self.api_url, self.cfg = team_id, token_source, api_url, config
        self.wall, self.mono, self.sleep = ((clock.now, clock.now, clock.sleep) if clock
                                            else (time.time, time.monotonic, time.sleep))
        self.post, self.only = post, set(boards or ())
        self.home = home or mirror_dir()
        self.alarm = alarm or (lambda line: print(line, file=sys.stderr, flush=True))
        self.pacer = lc.Pacer(REQUESTS_PER_HOUR, COMPLEXITY_PER_HOUR, BUDGET_SHARE, self.mono)
        self.token, self.states = None, {}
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
            if b.listed_at is not None and self.mono() - b.listed_at > self.cfg.max_pass_s:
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
                except lc.TokenPaced as p:  # the token endpoint's 429: pacing, like any other
                    self.pacer.until = max(self.pacer.until, self.mono() + p.wait)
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

    def _write(self, b: _Board, op: str, variables: dict, anchor: str = "") -> bool:
        """Send one mutation; True when the provider answered that the id already exists."""
        got = self._req(b, op, variables, anchor)
        err = got[1] if got else ""
        if got is None or (not err and (got[0].get(_MUTATIONS[op][0]) or {}).get("success")):
            return False  # sent (an unknown outcome is already counted failed)
        if "already exists" in err or "conflict on insert" in err:
            return True
        b.stats["failed"] += "already archived" not in err
        return False

    def _raise(self, b: _Board, code: str, detail: str = "") -> None:
        b.raised.add(code)
        if (b.slug, code) not in self.alarmed:
            self.alarmed.add((b.slug, code))
            self.alarm(f"ALARM kanban-mirror board={b.slug} code={code}{detail}: "
                       f"{'writes to that card stopped' if code == FOREIGN else 'board stopped'}, "
                       f"the board continues on SQLite")

    def _in_team(self, b: _Board, issue: dict) -> bool:
        """False for an id any reply of this pass showed in another team (denied from then on)."""
        if (issue.get("team") or {}).get("id") != self.team_id:
            b.deny.add(issue.get("id"))
        return issue.get("id") not in b.deny

    # --- desired state ------------------------------------------------------------------------------
    def rid(self, b: _Board, kind: str, key: str) -> str:
        """The record's deterministic id: the uuid5 digest of its inputs with the version set to 4.
        Linear refuses any caller id that is not version-4 shaped (measured: Argument Validation Error)."""
        digest = uuid.uuid5(_ID_NS, f"{b.namespace}/{b.fingerprint}/{kind}/{key}")
        return str(uuid.UUID(bytes=digest.bytes, version=4))

    def _ours(self, b: _Board, issue: dict) -> bool:
        """Ownership by id: the issue id equals the ``rid`` of the card its marker names. Text alone
        (a copied description) proves nothing."""
        tag = f"{b.marker} card="
        desc = issue.get("description") or ""
        key = (desc.rpartition(tag)[2].split() or [""])[0] if tag in desc else ""
        return bool(key) and issue.get("id") == self.rid(b, "card", key)

    @staticmethod
    def _cut(text: str, limit: int, cid: str) -> str:
        ptr = f" (cut, full text on {cid})"
        return text if len(text) <= limit else text[:max(0, limit - len(ptr))] + ptr

    def _desired(self, b: _Board) -> tuple[dict, set, set]:
        """``({card id: projected card}, every local card id, cards the projection definitely refuses)``.
        A projection error is no verdict: that card is left alone and the pass is unclean."""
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
        refused: set = set()
        for batch in batches:  # a refusal is isolated: each card of the batch with its ancestors only
            got = self._project(b, list(batch))[0] if batch else {}
            for cid in batch if got is None else ():
                one, code = self._project(b, closure(cid))
                out.update({cid: one[cid]} if one else {})
                refused |= {cid} if one is None and code in _DEFINITE else set()
                b.stats["failed"] += one is None and code not in _DEFINITE
            out.update(got or {})
        b.stats["refused"] = len(refused)
        return out, set(ids), refused

    def _project(self, b: _Board, ids: list[str]) -> tuple[Optional[dict], Optional[str]]:
        req, outcome = eg.prepare(b.conn, b.slug, ids, designated_destination=self.team_id)
        sink: list = []
        if req is not None:
            outcome = eg.deliver(req, sink.append, designated_destination=self.team_id)
        if not outcome.ok:
            return None, outcome.code
        return {c["id"]: c for c in json.loads(sink[0])["cards"]}, None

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
            t0 = self.mono()
            self.run_pass()
            self.sleep(max(0.0, POLL_S - (self.mono() - t0)))  # a long pass stretches the interval

    def run_pass(self) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_capture as cap
        from hermes_cli import kanban_db_connect as kbc
        summary, enrolled = read_status(self.home), mirror_boards()
        for slug in enrolled:
            if pause_flag(self.home, slug, enrolled) is None:
                if ("", slug) not in self.alarmed:  # one line, never joined into a path
                    self.alarmed.add(("", slug))
                    self.alarm(f"kanban-mirror: skipped board key {slug!r}: not a canonical board slug")
                continue
            enr, _ = eg.enrollment_gate(slug, designated_destination=self.team_id)
            if (self.only and slug not in self.only) or enr is None or not kb.kanban_db_path(slug).exists():
                continue
            prev = summary.get(slug, {})
            b = _Board(slug, None, enr.namespace, enr.fingerprint, f"kanban-mirror:{enr.fingerprint[:32]}",
                       cursor=prev.get("cursor"))
            clean = finished = False
            meta = None
            try:
                b.conn = kbc.connect(board=slug, readonly=True)
                meta = cap.enrollment(b.conn)
                finished = self._board_pass(b, self._dirty(b, prev.get("revision", 0)) if meta else set())
                clean = finished and b.stats["failed"] == b.stats["pending"] == 0
            except _Halt as h:
                if h.args[0]:
                    self._raise(b, h.args[0])
            except (sqlite3.OperationalError, kb.KanbanDbNotABoardError):  # e.g. a locked board: its pass ends unclean
                b.stats["failed"] += 1
            finally:
                if b.conn is not None:
                    b.conn.close()
                if finished:  # a condition clears only on a pass that ran to its end without it
                    self.alarmed -= {(slug, c) for c in HALTS - b.raised}
                summary[slug] = self._record(b, prev, meta.revision if meta else 0, clean)
                self.home.mkdir(parents=True, exist_ok=True)
                (self.home / "status.json.tmp").write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
                os.replace(self.home / "status.json.tmp", self.home / "status.json")

    def _record(self, b: _Board, prev: dict, rev: int, clean: bool) -> dict:
        """The status entry the next pass reads back. ``swept_at``: every card was compared at or after
        it (the start of the last clean lap), so the oldest comparison is at most ``at - swept_at`` old."""
        lap, now = prev.get("lap_clean", False) and clean, self.wall()
        out = {**b.stats, "at": now, "clean": clean, "halted": sorted(b.raised), "cursor": b.cursor,
               "revision": rev if (clean and b.fit) else prev.get("revision", 0), "swept_at": prev.get("swept_at"),
               "lap_rev": prev.get("lap_rev"), "lap_at": prev.get("lap_at"), "lap_clean": lap}
        if b.wrapped:
            if lap:  # every card was compared since that lap began
                out.update(revision=max(out["revision"], prev["lap_rev"]), swept_at=prev["lap_at"])
            out.update(lap_rev=rev, lap_at=now, lap_clean=clean)
        return out

    def _list(self, b: _Board, after: Optional[str]) -> Optional[dict]:
        got = self._req(b, "MirrorIssues", {"marker": b.marker, "first": PAGE, "after": after})
        b.listed_at = self.mono() if got and b.listed_at is None else b.listed_at
        return got[0].get("issues") if got else None

    def _more(self, b: _Board, rid: str, kind: str, after: str) -> Optional[dict]:
        got = self._req(b, _MORE[kind], {"id": rid, "after": after})
        return (got[0].get("issue") or {}).get(kind) if got else None

    def _all(self, b: _Board, fetch: Callable[[str], Optional[dict]], conn: Any) -> Optional[list]:
        """Every page of a connection, or None (no conclusion, the pass unclean) when a page is
        missing, errored or stops short: no nodes or page info, no boolean ``hasNextPage``, or a
        cursor that does not advance."""
        nodes, after = [], None
        while True:
            if not (isinstance(conn, dict) and isinstance(conn.get("nodes"), list)
                    and isinstance(conn.get("pageInfo"), dict)):
                b.stats["failed"] += 1
                return None
            nodes += conn["nodes"]
            if not isinstance(conn["pageInfo"].get("hasNextPage"), bool):
                b.stats["failed"] += 1
                return None
            if not conn["pageInfo"]["hasNextPage"]:
                return nodes
            if conn["pageInfo"].get("endCursor") in (None, after):
                b.stats["failed"] += 1
                return None
            after = conn["pageInfo"]["endCursor"]
            conn = fetch(after)

    def _sync(self, b: _Board, rid: str, got: dict, want: dict) -> None:
        if got.get("archivedAt"):
            self._write(b, "IssueUnarchive", {"id": rid})
        if (got.get("title"), got.get("description"), (got.get("state") or {}).get("id")) != tuple(want.values()):
            self._write(b, "IssueUpdate", {"id": rid, "input": want})

    def _adopt(self, b: _Board, cid: str, rid: str, want: dict) -> None:
        """A create answered duplicate-id: the record exists but the listing missed it. Read it; in
        the team it is the actual row (the update restores a lost marker); elsewhere it is foreign."""
        got = self._req(b, "Issue", {"id": rid})
        issue = (got[0].get("issue") or {}) if got else {}
        if issue.get("id") != rid:
            b.stats["pending"] += got is not None  # not readable now: compared again next pass
        elif not self._in_team(b, issue):
            self._raise(b, FOREIGN, f" card={cid}")
        else:
            b.owned.add(rid)
            self._sync(b, rid, issue, want)

    def _board_pass(self, b: _Board, dirty: set) -> bool:
        if not self.states:
            got = self._req(b, "Team", {"id": self.team_id})
            if got is None:
                return False
            nodes = ((got[0].get("team") or {}).get("states") or {}).get("nodes") or []
            self.states = {s["name"]: s["id"] for s in nodes if s.get("name") in STATE_NAMES}
            if len(self.states) != len(STATE_NAMES):
                self.states = {}
                raise _Halt(HALT_STATES)
        desired, local, refused = self._desired(b)
        todo, forced = list(desired), set()
        for again in (False, True):  # a pass that created issues lists once more: their children follow now
            nodes = self._all(b, partial(self._list, b), self._list(b, None))  # our marker, any team
            if nodes is None:
                return False
            for i in nodes:  # every node, before the dict keeps one per id: a denied id stays denied
                self._in_team(b, i)
            remote = {i.get("id"): i for i in nodes}
            b.owned = {r for r, i in remote.items() if r not in b.deny and self._ours(b, i)}
            created = []
            for cid in todo:
                card, rid = desired[cid], self.rid(b, "card", cid)
                tag, body, got = f"{b.marker} card={cid}", card["body"], remote.get(rid)
                want = {"title": self._cut(card["title"], MAX_TITLE, cid),
                        "description": body + ("\n\n" if body else "") + tag,
                        "stateId": self.states[card["status"].capitalize()]}
                if rid in b.deny:
                    b.stats["pending"] += 1  # not compared: the pass is unclean, the watermark holds
                    self._raise(b, FOREIGN, f" card={cid}")
                elif got is None and again:
                    b.stats["pending"] += 1
                elif got is None:
                    if self._write(b, "IssueCreate", {"input": {"id": rid, "teamId": self.team_id, **want}}):
                        self._adopt(b, cid, rid, want)
                    created.append(cid)
                else:
                    b.owned.add(rid)
                    self._sync(b, rid, got, want)
                    forced |= {cid} if got.get("archivedAt") or again else set()
            if not created:
                break
            todo = created
        keep = {self.rid(b, "card", cid) for cid in local - refused}
        for rid, issue in remote.items():  # a card that left the board or is now refused: archive its issue
            if rid in b.owned and rid not in keep and not issue.get("archivedAt"):
                self._write(b, "IssueArchive", {"id": rid})
        self._child_work(b, desired, dirty | forced, -(-len(remote) // PAGE) or 1)
        return True

    @staticmethod
    def _cap(pages: int) -> int:
        """Cards of child work per pass: a poll interval's share of the hourly budget after the listing."""
        return max(DETAIL_BATCH, int(COMPLEXITY_PER_HOUR * BUDGET_SHARE * POLL_S / 3600 - pages * LIST_COST)
                   // DETAIL_COST)

    def _child_work(self, b: _Board, desired: dict, must: set, pages: int) -> None:
        """Comments and relations for at most ``_cap`` cards: dirty and forced cards first, then the
        sweep from the cursor."""
        cands = sorted(c for c in desired if self.rid(b, "card", c) in b.owned)
        after = [c for c in cands if b.cursor is None or c > b.cursor] or cands
        order, cap = after + cands[:len(cands) - len(after)], self._cap(pages)
        slot = max(1, int(cap * self.cfg.sweep_share)) if self.cfg.sweep_share else 0
        urgent = set([c for c in order if c in must][:cap - slot])
        sweep = set([c for c in order if c not in urgent][:cap - len(urgent)] if slot else [])
        take, done = [c for c in order if c in urgent or c in sweep], 0
        for i in range(0, len(take), DETAIL_BATCH):
            chunk = take[i:i + DETAIL_BATCH]
            if self._detail(b, chunk, desired) and done == i:  # the cursor moves over compared cards only
                done, swept = i + len(chunk), [c for c in chunk if c in sweep]
                pos = order.index(swept[-1]) + 1 if swept else 0
                b.wrapped |= pos >= len(after)
                b.cursor = (None if pos == len(after) else swept[-1]) if swept else b.cursor
        b.fit = (must & set(cands)) <= set(take[:done])

    def _detail(self, b: _Board, chunk: list, desired: dict) -> bool:
        batch = {self.rid(b, "card", c): c for c in chunk}
        got = self._req(b, "MirrorDetail", {"ids": list(batch), "first": len(batch)})
        nodes = {n.get("id"): n for n in ((got[0].get("issues") or {}).get("nodes") or [])} if got else {}
        for rid, cid in batch.items():  # shown outside the team: denied before any write
            if rid in nodes and not self._in_team(b, nodes[rid]) and rid in b.owned:
                b.owned.discard(rid)
                self._raise(b, FOREIGN, f" card={cid}")
        for rid, cid in batch.items():
            node = nodes.get(rid)
            if node is None or rid not in b.owned:
                b.stats["failed"] += got is not None  # not read (or moved): unknown, next pass again
                continue
            kids = [self._all(b, partial(self._more, b, rid, k), node.get(k)) for k in _CHILD]
            if None not in kids:  # a child list not read to its end: no child work for that card
                self._children(b, cid, rid, *kids, desired)
        return got is not None

    def _children(self, b: _Board, cid: str, rid: str, comments: list, relations: list, desired: dict) -> None:
        """Comments: ours when the id is the ``rid`` of a local comment; created or updated in place.
        Relations (on the parent's issue; ``blocks``, else ``related``): created when not listed."""
        from hermes_cli import kanban_db as kb
        listed = {c.get("id"): c.get("body") for c in comments}
        local = kb.list_comments(b.conn, cid)
        if [c.body for c in local] == [c["body"] for c in desired[cid]["comments"]]:  # else changed: next pass
            want = {self.rid(b, "comment", str(c.id)): c.body for c in local}
            b.stats["held_comments"] += len(listed.keys() - want.keys())  # deleted locally, or not ours
            for crid, body in want.items():
                if crid not in listed:
                    b.stats["pending"] += self._write(b, "CommentCreate", {"input": {"id": crid, "issueId": rid,
                                                                                     "body": body}})
                elif listed[crid] != body:
                    self._write(b, "CommentUpdate", {"id": crid, "input": {"body": body}}, anchor=rid)
        want_rel = {("blocks" if lk["kind"] == "blocks" else "related", self.rid(b, "card", child))
                    for child, c in desired.items() for lk in c["links"] if lk["parent"] == cid}
        have = {(r.get("type"), (r.get("relatedIssue") or {}).get("id")) for r in relations}
        b.stats["held"] += len({k for k in have - want_rel if k[1] in b.owned})  # link removal not mirrored
        for rtype, child in sorted(want_rel - have):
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
            flag, s = pause_flag(home, slug, enrolled), st.get(slug) or {}
            age = f"{s['at'] - s['swept_at']:.0f} s" if s.get("swept_at") else "unknown (no clean lap yet)"
            print(f"board {slug}: paused={bool(flag and flag.exists())} oldest comparison at the last pass: {age};"
                  f" last pass={json.dumps(st.get(slug))}")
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
