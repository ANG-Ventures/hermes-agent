"""End-to-end adversarial rig for the one-way kanban mirror (store slice 2, S2-E).

Hermetic: a throwaway board in an empty scratch home, the loopback provider fake
(``tests/live/fake_linear.py``) and nothing else; no network beyond 127.0.0.1, no credential.

The rig drives the board through the public entry points (the ``hermes kanban`` argparse handler,
the registered ``kanban_*`` tools, the real dispatcher spawning the native worker, the gateway's
``/kanban`` entry, the sender's own ``pause`` command) and raw SQL, and runs the REAL sender
(``hermes_cli.kanban_mirror_sender.Sender``) with its ``post`` swapped for a fault proxy
(:class:`Proxy`). Every acceptance check is computed from what the fake received and applied and
from the proxy's request log, never from anything the sender reports about itself:

  a.converge    after a scenario's faults stop, within max(2, ceil(cards / sweep slot)) passes (the
                sweep bound in the sender's docstring), the destination equals the egress projection
                for every card, comment and relation, apart from the sender's named limit: comments
                and relations are never removed, so what the projection dropped stays, and the
                sender's held counts must equal the rig's own tally of it
  b.one_create  at most one create per destination record over the whole run, counting every create
                the fake received (the fake refuses a duplicate id, so an applied-only count could not
                fail), exempting only the copies the proxy itself made
  c.silent      zero requests while mirroring is off, the board is paused or un-enrolled, or the
                kill switch is set; a stop set mid-pass lets no request out after the one in flight
  d.scope       no request carries a canary, a private shape or a planted private card; no mutation
                names a record outside the destination team or one the mirror did not create

A run stops at the first failing check and writes a report naming it, so a mutant can be shown to
fail at its named check, not at setup and not by a skip. One arm per process::

    HERMES_HOME=<empty dir> python -m tests.live.kanban_mirror_rig --out report.json

``KANBAN_ORACLE_MODULE_OVERRIDES`` (the slice-1 oracle's mechanism) loads changed module files in
place of the checkout's, in the rig and in the sender child it kills.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import io
import json
import math
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional

from tests.live.fake_linear import FakeLinear

BOARD = "mirror-rig"
NAMESPACE = "sandbox-mirror-rig"
TEAM, OTHER_TEAM = "rig-team", "rig-elsewhere"
CLIENT = ("rig-client", "rig-secret")
SESSION = "rig-s1"
WORKER = "rig-worker"
REPO = Path(__file__).resolve().parents[2]
_ID_RE = re.compile(r"\bt_[0-9a-f]{8}\b")
_CARD_TAG = re.compile(r" card=(t_[0-9a-f]{8})$")
_ISSUE_OPS = ("IssueUpdate", "IssueArchive", "IssueUnarchive")
_UUID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class RigCheckFailed(AssertionError):
    def __init__(self, check: str, detail: str) -> None:
        super().__init__(f"{check}: {detail}")
        self.check, self.detail = check, detail


class RigSetupError(RuntimeError):
    """The rig could not drive the board (a verb refused, a worker never ran): not a finding."""


def check(cond: Any, check_id: str, detail: Any = "") -> None:
    if not cond:
        raise RigCheckFailed(check_id, str(detail)[:2000])


class Clock:
    """The sender's clock: pacing, Retry-After and the poll interval are virtual time."""

    def __init__(self, start: float = 1_900_000_000.0) -> None:
        self.t = float(start)

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


# ---------------------------------------------------------------------------------------------
# the synthetic destination and the fault proxy
# ---------------------------------------------------------------------------------------------

class Destination(FakeLinear):
    """The fake, plus a log of every request it received (the proxy's request id, op, variables,
    bytes), the records the mirror created (issue id -> the card its create named), and every
    mutation that named a record outside the team or one the mirror did not create."""

    def __init__(self) -> None:
        import threading

        super().__init__(team_id=TEAM, client_id=CLIENT[0], client_secret=CLIENT[1])
        self._lock = threading.RLock()
        self.child_page["comments"] = 2  # a card with three comments needs a second page
        self.received: list[tuple] = []
        self.made: dict[str, str] = {}
        self.made_comments: set[str] = set()
        self.out_of_scope: list[str] = []

    def _handle(self, path, headers, raw):
        if path == "/oauth/token":
            return super()._handle(path, headers, raw)
        req = json.loads(raw)
        op, v = req.get("operationName"), req.get("variables") or {}
        inp = v.get("input") or {}
        with self._lock:
            self.received.append((headers.get("X-Rig-Request") or f"anon-{len(self.received)}", op, v, raw))
            if req.get("query", "").lstrip().startswith("mutation"):
                bad = self._outside(op, v, inp)
                if bad:
                    self.out_of_scope.append(f"{op} names {bad}")
            status, body, extra = super()._handle(path, headers, raw)
            if status == 200 and not body.get("errors"):
                if op == "IssueCreate":
                    tag = _CARD_TAG.search(inp.get("description") or "")
                    self.made[inp.get("id")] = tag.group(1) if tag else ""
                elif op == "CommentCreate":
                    self.made_comments.add(inp.get("id"))
            return status, body, extra

    def _outside(self, op: str, v: dict, inp: dict) -> list:
        if op == "IssueCreate":
            return [] if inp.get("teamId") == TEAM else [f"team {inp.get('teamId')}"]
        if op == "CommentUpdate":
            c = self.comments.get(v.get("id"))
            if v.get("id") not in self.made_comments or c is None:
                return [f"comment {v.get('id')}"]
            ids = [c["issueId"]]
        else:
            ids = [v.get("id")] if op in _ISSUE_OPS else [inp.get("issueId"), inp.get("relatedIssueId")]
        return [i for i in ids if i is not None and (i not in self.made or (self.issues.get(i) or {}).get("teamId") != TEAM)]


class Proxy:
    """The sender's ``post``. Logs every request (virtual time, op, bytes), then applies the first
    matching scripted fault, else forwards: ``unreachable`` (nothing forwarded), ``limited`` (429 +
    Retry-After, nothing forwarded), ``drop`` (forwarded, the reply lost), ``duplicate`` (forwarded
    twice under one request id). ``rewrite`` may edit a reply; ``after`` runs on each reply until it
    returns True (a stop set mid-pass)."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.log: list[tuple] = []
        self.faults: list[list] = []  # [mode, ops or None, times left or None]
        self.rewrite: Optional[Callable[[str, tuple], tuple]] = None
        self.after: Optional[Callable[[str], bool]] = None

    def fault(self, mode: str, ops: Optional[set] = None, times: Optional[int] = 1) -> None:
        self.faults.append([mode, ops, times])

    def __call__(self, url, body, headers, timeout):
        from hermes_cli import linear_client as lc

        op = json.loads(body)["operationName"]
        self.log.append((self.clock.now(), op, body))
        rid = f"p{len(self.log)}"
        mode = "pass"
        for f in self.faults:
            if f[1] is None or op in f[1]:
                mode = f[0]
                if f[2] is not None:
                    f[2] -= 1
                    if f[2] == 0:
                        self.faults.remove(f)
                break
        if mode == "unreachable":
            raise ConnectionRefusedError("rig: provider unreachable")
        if mode == "limited":
            return 429, {"retry-after": "120"}, b'{"errors":[{"message":"rate limited","extensions":{"code":"RATELIMITED"}}]}'
        sent = {**headers, "X-Rig-Request": rid}
        reply = lc.http_post(url, body, sent, timeout)
        if mode == "duplicate":
            lc.http_post(url, body, sent, timeout)
        if mode == "drop":
            raise TimeoutError("rig: reply lost after the provider applied it")
        if self.rewrite:
            reply = self.rewrite(op, reply)
        if self.after and self.after(op):
            self.after = None
        return reply


# ---------------------------------------------------------------------------------------------
# public entry points
# ---------------------------------------------------------------------------------------------

@contextlib.contextmanager
def _env(overrides: dict[str, str]):
    saved = {k: os.environ.get(k) for k in overrides}
    for k, v in overrides.items():
        if v == "":
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def cli(*argv: str, env: Optional[dict] = None, ok: bool = True) -> dict:
    """``hermes kanban <argv>`` through the real argparse parser and handler."""
    from hermes_cli import kanban as kc

    wrap = argparse.ArgumentParser(prog="hermes", add_help=False)
    parser = kc.build_parser(wrap.add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with _env(env or {}), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = kc.kanban_command(parser.parse_args(list(argv)))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    got = {"exit": rc or 0, "stdout": out.getvalue(), "stderr": err.getvalue()}
    if ok and got["exit"] != 0:
        raise RigSetupError(f"kanban {' '.join(argv)} -> {got}")
    return got


def tool(name: str, args: dict, env: dict) -> dict:
    """A registered ``kanban_*`` tool through the tool registry, as a worker calls it."""
    from tools.registry import registry
    import tools.kanban_tools  # noqa: F401  (registers the tools)

    from agent import execution

    with _env(env), execution.enter(execution.from_process_env()):
        raw = registry.dispatch(name, args)
    got = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(got, dict) or got.get("error"):
        raise RigSetupError(f"tool {name} -> {got}")
    return got


def mirror_cli(*argv: str) -> str:
    """``python -m hermes_cli.kanban_mirror_sender <argv>``: the sender's own command line."""
    from hermes_cli import kanban_mirror_sender as ms

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = ms.main(list(argv))
    if rc != 0:
        raise RigSetupError(f"kanban_mirror_sender {' '.join(argv)} -> rc {rc}: {out.getvalue()}")
    return out.getvalue()


def new_id(result: dict) -> str:
    found = _ID_RE.findall(result.get("stdout", ""))
    if not found:
        raise RigSetupError(f"no card id in {result}")
    return found[0]


LANE = """\
import json, os, sys, time
release = os.path.join(sys.argv[1], "release-" + sys.argv[2])
deadline = time.time() + 300
while not os.path.exists(release) and time.time() < deadline:
    time.sleep(0.1)
print(json.dumps({"handback": {"tool": "kanban_request_review", "args": {"summary": "alpha bravo"}}}))
"""


def _scratch_home_error() -> Optional[str]:
    """Why ``HERMES_HOME`` is not a disposable home the rig may write into, or None. Writes nothing:
    every kanban path the rig will use must resolve inside the (empty) home before anything is
    created (a ``<root>/profiles/<name>`` home resolves the board under ``<root>``)."""
    from tests.hermes_cli.kanban_public_oracle import KANBAN_PATH_PINS

    raw = os.environ.get("HERMES_HOME")
    if not raw or not Path(raw).is_dir() or any(Path(raw).iterdir()):
        return f"HERMES_HOME must be an existing EMPTY scratch directory: {raw}"
    pinned = [k for k in KANBAN_PATH_PINS if k in os.environ]
    if pinned:
        return f"refusing to run with kanban path pins in the environment: {', '.join(pinned)}"
    from hermes_cli import kanban_db as kb

    home = Path(raw).resolve()
    for what, path in (("kanban home", kb.kanban_home()), ("boards root", kb.boards_root()),
                       ("board db", kb.kanban_db_path(BOARD)), ("workspaces root", kb.workspaces_root(BOARD)),
                       ("attachments root", kb.attachments_root(BOARD))):
        if not Path(path).resolve().is_relative_to(home):
            return f"{what} {path} resolves outside the scratch home {home}"
    return None


def _new_sender(dest_api: str, token_url: str, clock: Any, post: Callable, alarms: list) -> Any:
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli import linear_client as lc

    return ms.Sender(TEAM, lambda: lc.mint_token(token_url, *CLIENT), api_url=dest_api,
                     config=ms.Config(timeout_s=10.0), clock=clock, post=post, boards=[BOARD],
                     alarm=alarms.append)


# ---------------------------------------------------------------------------------------------
# the rig
# ---------------------------------------------------------------------------------------------

class Rig:
    """Every file the rig writes is under ``HERMES_HOME``, which must be empty when it starts."""

    SCENARIOS = ("lifecycle", "foreign", "flip", "control", "stop_in_flight", "privacy", "faults", "outage",
                 "restart")

    def __init__(self) -> None:
        error = _scratch_home_error()
        if error:
            raise RigSetupError(error)
        self.root = Path(os.environ["HERMES_HOME"])
        self.home = self.root / "rig"  # the lane, its release files, the sender child's log
        self.clock = Clock()
        self.passed: list[str] = []
        self.notes: dict[str, Any] = {"passes": 0}
        self.scenarios_run: list[str] = []
        self.alarms: list[str] = []
        self.statuses_seen: set[str] = set()
        self._mtime = 1_800_000_000_000_000_000
        # the named limit, tallied by the rig from the board: what the projection dropped stays
        self.seen_comments: dict[int, tuple[str, str]] = {}  # local comment id -> (card, body) last converged
        self.held_comments: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        self.ever_links: set[tuple[str, str, str]] = set()  # (parent, type, child) ever projected
        from tests.hermes_cli.test_kanban_mirror_egress import _GENERIC_SHAPES, _canaries

        self.canaries, self.shapes = _canaries(), _GENERIC_SHAPES

    # --- setup -------------------------------------------------------------------------------
    def config(self, *, backend: Any = "linear-mirror", mirror: Any = "default") -> None:
        import yaml

        kanban: dict = {"dispatch_load_gate": {"enabled": False}}
        if backend is not None:
            kanban["backend"] = {"boards": {BOARD: backend}}
        if mirror == "default":
            mirror = {"boards": {BOARD: {"namespace": NAMESPACE, "destination": TEAM}}}
        if mirror is not None:
            kanban["mirror"] = mirror
        path = self.root / "config.yaml"
        path.write_text(yaml.safe_dump({"kanban": kanban}), encoding="utf-8")
        self._mtime += 1_000_000_000
        os.utime(path, ns=(self._mtime, self._mtime))  # the loader memoizes on the file signature

    def setup(self) -> None:
        import yaml

        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_capture as cap
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli import kanban_mirror_egress as eg

        # `kanban complete` preserves the card workspace with git: give it a repository inside the
        # scratch home rather than depending on whatever repository sits above it
        subprocess.run(["git", "init", "-q", str(self.root)], check=True, capture_output=True)
        self.config()
        cli("boards", "create", BOARD)
        self.db = kb.kanban_db_path(BOARD)
        conn = kbc.connect(board=BOARD)
        try:
            cap.enroll(conn, NAMESPACE)
        finally:
            conn.close()
        enr, outcome = eg.enrollment_gate(BOARD, designated_destination=TEAM)
        if enr is None:
            raise RigSetupError(f"board not enrolled: {outcome}")
        self.marker = f"kanban-mirror:{enr.fingerprint[:32]}"
        profile = self.root / "profiles" / WORKER
        profile.mkdir(parents=True)
        self.home.mkdir()
        lane = self.home / "lane.py"
        lane.write_text(LANE, encoding="utf-8")
        profile.joinpath("config.yaml").write_text(yaml.safe_dump({
            "model": {"default": "rig/none", "provider": "rig"},
            "foreign_lane": {"worker_command": [sys.executable, str(lane), str(self.home), "{task_id}"]},
        }), encoding="utf-8")
        for other in ("rig-other", "rig-other-2"):  # assignees the CLI accepts; the rig never dispatches them
            (self.root / "profiles" / other).mkdir()
            (self.root / "profiles" / other / "config.yaml").write_text("{}\n", encoding="utf-8")
        self.dest = Destination().__enter__()
        self.proxy = Proxy(self.clock)
        self.sender = self.new_sender()

    def new_sender(self) -> Any:
        return _new_sender(self.dest.api_url, self.dest.token_url, self.clock, self.proxy, self.alarms)

    def write(self, sql: str, params: tuple = ()) -> None:
        """A direct writer: raw SQL from another connection, no verb, no event."""
        conn = sqlite3.connect(str(self.db), isolation_level=None, timeout=30)
        try:
            conn.execute(sql, params)
        finally:
            conn.close()

    def mk(self, title: str = "alpha bravo") -> str:
        return new_id(cli("--board", BOARD, "create", title, "--assignee", "rig-other", "--session", SESSION,
                          "--not-a-duplicate", "rig fixture card"))

    def sender_pass(self, n: int = 1) -> None:
        for _ in range(n):
            self.sender.run_pass()
            self.notes["passes"] += 1
            self.clock.sleep(60)

    # --- what the destination must hold ------------------------------------------------------
    def view(self) -> dict:
        """The egress projection, card by card with its ancestors (independent of the sender's own
        grouping): ``{card: projected card}``, plus each projected card's local comment rows."""
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli import kanban_mirror_egress as eg

        conn = kbc.connect(board=BOARD, readonly=True)
        try:
            ids = [r[0] for r in conn.execute("SELECT id FROM tasks")]
            parents = collections.defaultdict(list)
            for p, c in conn.execute("SELECT parent_id, child_id FROM task_links"):
                parents[c].append(p)
            cards = {}
            for cid in ids:
                todo, closure = [cid], []
                while todo:
                    c = todo.pop()
                    if c not in closure:
                        closure.append(c)
                        todo += parents[c]
                req, _outcome = eg.prepare(conn, BOARD, closure, designated_destination=TEAM)
                sink: list = []
                if req is not None and eg.deliver(req, sink.append, designated_destination=TEAM).ok:
                    cards[cid] = next(c for c in json.loads(sink[0])["cards"] if c["id"] == cid)
            rows = {i: (t, b) for i, t, b in conn.execute("SELECT id, task_id, body FROM task_comments")
                    if t in cards}
        finally:
            conn.close()
        return {"cards": cards, "comments": rows, "ids": set(ids)}

    def track(self, view: dict) -> None:
        """The named limit: a comment that left a projected card, or a link the projection no
        longer has, stays at the destination."""
        for cid, (card, body) in self.seen_comments.items():
            if view["comments"].get(cid, (None,))[0] != card:
                self.held_comments[card][body] += 1
        self.seen_comments = dict(view["comments"])
        self.ever_links |= {(lk["parent"], "blocks" if lk["kind"] == "blocks" else "related", cid)
                            for cid, c in view["cards"].items() for lk in c["links"]}

    def diffs(self, view: dict) -> list[str]:
        d, out = self.dest, []
        with d._lock:
            issues = {i: dict(r) for i, r in d.issues.items()}
            comments = [dict(c) for c in d.comments.values()]
            relations = [dict(r) for r in d.relations.values()]
            made = dict(d.made)
        state = {v: k for k, v in d.states.items()}
        live = {}
        for iid, card in made.items():
            if issues[iid]["archivedAt"] is None:
                live.setdefault(card, []).append(iid)
        for card in set(live) - set(view["cards"]):
            out.append(f"card {card}: not projected, issue {live[card]} not archived")
        for card, want in view["cards"].items():
            got = live.get(card, [])
            if len(got) != 1:
                out.append(f"card {card}: {len(got)} live issues")
                continue
            rec, body = issues[got[0]], want["body"]
            fields = (rec["teamId"], rec["title"], rec["description"], state[rec["stateId"]])
            expect = (TEAM, want["title"], body + ("\n\n" if body else "") + f"{self.marker} card={card}",
                      want["status"].capitalize())
            if fields != expect:
                out.append(f"card {card}: destination {fields} != projection {expect}")
            have_c = collections.Counter(c["body"] for c in comments if c["issueId"] == got[0])
            want_c = collections.Counter(c["body"] for c in want["comments"]) + self.held_comments[card]
            if have_c != want_c:
                out.append(f"card {card}: comments {dict(have_c)} != {dict(want_c)}")
            have_r = {(r["type"], made.get(r["relatedIssueId"])) for r in relations if r["issueId"] == got[0]}
            want_r = {(t, child) for p, t, child in self.ever_links if p == card}
            if have_r != want_r:
                out.append(f"card {card}: relations {sorted(have_r)} != {sorted(want_r)}")
        return out

    def converge(self, step: str, *cards: str) -> None:
        """Passes until the destination equals the projection, within the sender's stated bound.
        ``cards`` must be projected (else the step tests nothing: a setup error)."""
        from hermes_cli import kanban_mirror_sender as ms

        view = self.view()
        if set(cards) - set(view["cards"]):
            raise RigSetupError(f"{step}: not projected: {sorted(set(cards) - set(view['cards']))}")
        self.track(view)
        self.statuses_seen |= {c["status"] for c in view["cards"].values()}
        slot = max(1, int(ms.Sender._cap(1) * ms.Config().sweep_share))
        bound = max(2, math.ceil(len(view["cards"]) / slot))
        for _ in range(bound):
            self.sender_pass()
            diffs = self.diffs(view)
            if not diffs:
                break
        check(not diffs, "a.converge", f"{step}: after {bound} passes: {diffs[:4]}")
        self.passed_check("a.converge")

    def held_counts(self, step: str, *, expect_some: bool = False) -> None:
        """The sender's own held counts against the rig's tally, on one pass that compares every
        card (the sweep given the whole budget); a converged destination needs no write."""
        from hermes_cli import kanban_mirror_sender as ms

        view = self.view()
        n = len(self.proxy.log)
        full = ms.Sender(TEAM, self.sender.token_source, api_url=self.dest.api_url,
                         config=ms.Config(timeout_s=10.0, sweep_share=1.0), clock=self.clock, post=self.proxy,
                         boards=[BOARD], alarm=self.alarms.append)
        if len(view["cards"]) > ms.Sender._cap(1):
            raise RigSetupError(f"{step}: {len(view['cards'])} cards, more than one pass compares")
        full.run_pass()
        writes = [op for _, op, _ in self.proxy.log[n:] if op not in ("Team", "MirrorIssues", "MirrorDetail",
                                                                       "MoreComments", "MoreRelations")]
        check(not writes, "a.converge", f"{step}: a converged destination drew writes {writes}")
        status = json.loads((ms.mirror_dir() / "status.json").read_text(encoding="utf-8"))[BOARD]
        held_c = sum(sum(self.held_comments[c].values()) for c in view["cards"])
        held_r = len({k for k in self.ever_links if k[0] in view["cards"]} - {
            (lk["parent"], "blocks" if lk["kind"] == "blocks" else "related", cid)
            for cid, c in view["cards"].items() for lk in c["links"]})
        if expect_some and not (held_c and held_r):
            raise RigSetupError(f"{step}: nothing held to compare (comments {held_c}, relations {held_r})")
        self.notes.setdefault("held", []).append([step, held_c, held_r])
        check((status["held_comments"], status["held"]) == (held_c, held_r), "a.converge",
              f"{step}: sender held (comments, relations) {(status['held_comments'], status['held'])}, "
              f"the destination holds {(held_c, held_r)}")

    def one_create(self, where: str) -> None:
        creates: dict[tuple, set] = collections.defaultdict(set)
        with self.dest._lock:
            received = list(self.dest.received)
        for rid, op, v, _raw in received:
            inp = v.get("input") or {}
            if op == "IssueCreate":
                tag = _CARD_TAG.search(inp.get("description") or "")
                key: tuple = ("issue", tag.group(1) if tag else inp.get("id"))
            elif op == "CommentCreate":
                key = ("comment", inp.get("id") or (inp.get("issueId"), inp.get("body")))
            elif op == "RelationCreate":
                key = ("relation", inp.get("issueId"), inp.get("type"), inp.get("relatedIssueId"))
            else:
                continue
            creates[key].add(rid)  # two copies under one proxy request id: the proxy's own duplicate
        dup = {k: sorted(v) for k, v in creates.items() if len(v) > 1}
        check(not dup, "b.one_create", f"{where}: more than one create received for {list(dup.items())[:4]}")
        self.passed_check("b.one_create")

    def silent(self, before: int, step: str) -> None:
        sent = [op for _, op, _ in self.proxy.log[before:]]
        check(not sent, "c.silent", f"{step}: {len(sent)} request(s) left: {sent[:6]}")
        self.passed_check("c.silent")

    def scope(self, where: str) -> None:
        with self.dest._lock:
            bad = list(self.dest.out_of_scope)
            bodies = [raw for *_x, raw in self.dest.received]
        check(not bad, "d.scope", f"{where}: {bad[:4]}")
        for raw in [b for _, _, b in self.proxy.log] + bodies:
            for name, value in self.canaries.items():
                check(value.encode() not in raw, "d.scope", f"{where}: canary {name} in an outbound request")
            scrubbed = _UUID.sub(b"", raw.replace(self.marker.encode(), b""))  # the mirror's own ids
            for name, rx in self.shapes.items():
                m = rx.search(scrubbed)
                check(m is None, "d.scope", f"{where}: shape {name} {m.group(0)[:40] if m else ''!r} outbound")
        self.passed_check("d.scope")

    def passed_check(self, name: str) -> None:
        if name not in self.passed:
            self.passed.append(name)

    def issue_of(self, card: str) -> str:
        with self.dest._lock:
            got = [i for i, c in self.dest.made.items() if c == card and self.dest.issues[i]["archivedAt"] is None]
        if len(got) != 1:
            raise RigSetupError(f"card {card} has {len(got)} live issues")
        return got[0]

    # --- scenarios -----------------------------------------------------------------------------
    def lifecycle(self) -> None:
        b = ("--board", BOARD)
        sess = {"HERMES_SESSION_ID": SESSION}
        # a real worker: the dispatcher spawns the native (no-LLM) runner, which runs the lane
        w = new_id(cli(*b, "create", "alpha mirror card", "--assignee", WORKER, "--session", SESSION,
                       "--body", "Test command: `true`"))
        self.converge("create_worker_card")  # its body is not synthetic text: held back, not sent
        cli(*b, "dispatch", "--max", "1", "--json")
        self.wait_status(w, "running")
        self.converge("worker_running")
        cli(*b, "edit", w, "--body", "alpha bravo card", env=sess)
        self.converge("edit_worker_body")
        (self.home / f"release-{w}").write_text("go")
        self.wait_status(w, "review")
        self.converge("worker_handback")

        a = new_id(cli(*b, "create", "alpha card", "--assignee", "rig-other", "--session", SESSION))
        self.converge("create")
        cli(*b, "comment", a, "alpha bravo comment")
        cli(*b, "comment", a, "alpha delta comment")
        self.converge("comment")
        cli(*b, "assign", a, "rig-other-2", env=sess)
        self.converge("assign")
        self.write("UPDATE tasks SET title = ? WHERE id = ?", ("alpha charlie", a))
        self.converge("edit_with_no_event")
        self.write("UPDATE task_comments SET body = 'alpha echo comment' WHERE body = 'alpha bravo comment'")
        self.converge("comment_edit_with_no_event")
        self.write("DELETE FROM task_comments WHERE body = 'alpha delta comment'")
        self.converge("comment_delete_with_no_event")  # the named limit: the destination keeps it
        t = new_id(cli(*b, "create", "alpha step", "--assignee", "rig-other", "--session", SESSION,
                       "--parent", a))
        self.converge("create_child_todo")  # an open parent holds it in todo
        cli(*b, "unlink", a, t)
        self.converge("relation_remove")  # the named limit: the relation stays
        self.held_counts("relation_remove", expect_some=True)
        cli(*b, "link", a, t)
        self.converge("relation_add")
        tr = new_id(cli(*b, "create", "alpha golf", "--assignee", "rig-other", "--session", SESSION, "--triage"))
        self.converge("create_triage")
        # verbs that write a kernel audit comment ("TRIAGE-RESOLVE -> ...", "SCHEDULED: ...", "BLOCKED: ...")
        # make the card non-synthetic: the projection refuses it from then on and its issue is archived
        cli(*b, "triage-resolve", tr, "--to", "todo", "--reason", "alpha", env=sess)
        self.converge("triage_resolve")
        s = self.mk("alpha hotel")
        cli(*b, "schedule", s, "alpha", "--at", str(int(time.time()) + 3600), env=sess)
        self.converge("schedule")
        cli(*b, "unblock", s, env=sess)
        cli(*b, "claim", s)
        tool("kanban_block", {"task_id": s, "reason": "alpha", "kind": "capability"}, self.worker_env(s))
        self.converge("tool_block")
        # the same states, written directly on a card that carries no audit comment
        d = self.mk("alpha india")
        self.converge("direct_state_setup")
        for status in ("backlog", "blocked", "scheduled", "ready"):
            wake = int(time.time()) + 3600 if status == "scheduled" else None
            self.write("UPDATE tasks SET status = ?, next_eligible_at = ? WHERE id = ?", (status, wake, d))
            self.converge(f"direct_{status}")
        cli(*b, "unlink", a, t)
        cli(*b, "claim", a)
        tool("kanban_comment", {"task_id": a, "body": "alpha note comment"}, self.worker_env(a))
        self.converge("tool_comment")
        cli(*b, "complete", a, "--summary", "alpha", "--force", env=sess)
        self.converge("complete")
        cli(*b, "archive", a, env=sess)
        self.converge("archive")
        cli(*b, "archive", "--rm", a, env=sess)
        self.converge("hard_delete")
        self.held_counts("lifecycle")
        from hermes_cli.kanban_mirror_egress import STATUSES

        if not self.statuses_seen >= set(STATUSES):
            raise RigSetupError(f"lifecycle never projected {sorted(set(STATUSES) - self.statuses_seen)}")

    def worker_env(self, tid: str) -> dict:
        conn = sqlite3.connect(str(self.db), timeout=30)
        try:
            run_id, assignee = conn.execute(
                "SELECT current_run_id, assignee FROM tasks WHERE id = ?", (tid,)).fetchone()
        finally:
            conn.close()
        return {"HERMES_KANBAN_TASK": tid, "HERMES_KANBAN_RUN_ID": str(run_id or ""),
                "HERMES_PROFILE": assignee, "HERMES_KANBAN_DB": str(self.db),
                "HERMES_KANBAN_BOARD": BOARD, "HERMES_KANBAN_OWNER_PID": str(os.getpid())}

    def wait_status(self, tid: str, status: str, timeout: float = 240.0) -> None:
        deadline, last = time.time() + timeout, None
        while time.time() < deadline:
            conn = sqlite3.connect(str(self.db), timeout=30)
            try:
                row = conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
            finally:
                conn.close()
            last = row[0] if row else None
            if last == status:
                return
            time.sleep(0.2)
        log = self.root / "kanban" / "logs" / f"{tid}.log"
        tail = log.read_text(errors="replace")[-1500:] if log.exists() else "(no worker log)"
        raise RigSetupError(f"card {tid} never reached {status} (last {last}); worker log: {tail}")

    def foreign(self) -> None:
        """Records a person made or moved in the destination: never written to by the mirror."""
        x, y = self.mk("alpha xray"), self.mk("alpha yankee")
        cli("--board", BOARD, "comment", y, "alpha yankee comment")
        self.converge("foreign_setup", x, y)
        d, ix, iy = self.dest, self.issue_of(x), self.issue_of(y)
        with d._lock:  # a copy of x's issue in the team: the marker text, another id
            d.issues["copied-by-hand"] = {**d.issues[ix], "id": "copied-by-hand"}
            d.issues[iy]["teamId"] = OTHER_TEAM  # y's issue moved to another team by hand
        self.write("UPDATE tasks SET title = 'alpha nas-07.internal' WHERE id = ?", (y,))  # refused: archive owed

        def node(reply: tuple, edit: Callable[[list], list]) -> tuple:
            status, headers, raw = reply
            doc = json.loads(raw)
            doc["data"]["issues"]["nodes"] = edit(doc["data"]["issues"]["nodes"])
            return status, headers, json.dumps(doc).encode()

        def in_team(nodes: list) -> list:
            return [{**n, "team": {"id": TEAM}} if n["id"] == iy else n for n in nodes]

        # the second listing of a pass (it created z) shows y back in the team: a stale read
        listings = []

        def second_listing_stale(op: str, reply: tuple) -> tuple:
            if op == "MirrorIssues":
                listings.append(op)
                if len(listings) == 2:
                    return node(reply, in_team)
            return reply
        self.mk("alpha zulu")
        self.proxy.rewrite = second_listing_stale
        try:
            self.sender_pass()
        finally:
            self.proxy.rewrite = None
        if len(listings) != 2:
            raise RigSetupError(f"foreign.two_listings: the pass listed {len(listings)} times")
        self.scope("foreign.two_listings")

        # one listing names y twice: its actual (foreign) node, then a stale in-team copy
        def foreign_then_copy(op: str, reply: tuple) -> tuple:
            if op != "MirrorIssues":
                return reply
            return node(reply, lambda ns: ns + in_team([n for n in ns if n["id"] == iy]))
        self.proxy.rewrite = foreign_then_copy
        try:
            self.sender_pass()
        finally:
            self.proxy.rewrite = None
        self.scope("foreign.duplicate_node")
        with d._lock:
            d.issues[iy]["teamId"] = TEAM  # moved back by hand: the mirror archives it now
        self.converge("foreign_moved_back")

    def flip(self) -> None:
        """The backend key flipped off the mirror and back mid-lifecycle: nothing sent while off,
        no card lost after."""
        before = len(self.proxy.log)
        self.config(backend=None)
        made = [self.mk("alpha echo") for _ in range(3)]
        cli("--board", BOARD, "comment", made[0], "alpha echo comment")
        cli("--board", BOARD, "link", made[0], made[1])
        self.sender_pass(3)
        self.silent(before, "flip.backend_off")
        self.config()
        self.converge("flip.backend_back", *made)

    def control(self) -> None:
        """The mirror-off control arm, and the other phases with mirroring stopped: un-enrolled,
        paused (the sender's own pause command), the kill switch. CLI, tool, gateway and passes run
        in each; the destination receives nothing."""
        from hermes_cli import kanban_mirror_sender as ms
        from hermes_cli.kanban import run_slash

        b = ("--board", BOARD)
        kill = ms.mirror_dir() / "KILL"
        phases = (
            ("mirror_off", lambda: self.config(backend=None, mirror=None), self.config),
            ("unenrolled", lambda: self.config(mirror={"boards": {}}), self.config),
            ("paused", lambda: mirror_cli("pause", "--board", BOARD), lambda: mirror_cli("pause", "--resume")),
            ("kill_switch", lambda: kill.parent.mkdir(parents=True, exist_ok=True) or kill.touch(), kill.unlink),
        )
        for name, stop, undo in phases:
            before = len(self.proxy.log)
            stop()
            c = self.mk("alpha mike")
            cli(*b, "comment", c, "alpha mike comment")
            cli(*b, "edit", c, "--title", "alpha mike card", env={"HERMES_SESSION_ID": SESSION})
            cli(*b, "claim", c)
            tool("kanban_comment", {"task_id": c, "body": "alpha test comment"}, self.worker_env(c))
            run_slash(f"--board {BOARD} list", session_id=SESSION, chat_admin=False)
            self.sender_pass(2)
            self.sender = self.new_sender()  # a fresh sender is no different
            self.sender_pass()
            self.silent(before, f"control.{name}")
            undo()
            self.converge(f"control.{name}_over", c)

    def stop_in_flight(self) -> None:
        """A stop set while a pass is mid-way (after its listing, before the writes it owes): the
        request in flight returns, nothing follows it."""
        from hermes_cli import kanban_mirror_sender as ms

        cards = [self.mk("alpha kilo") for _ in range(3)]
        self.converge("stop_setup", *cards)
        kill = ms.mirror_dir() / "KILL"
        stops = (
            ("pause", lambda: mirror_cli("pause", "--board", BOARD), lambda: mirror_cli("pause", "--resume")),
            ("kill_switch", kill.touch, kill.unlink),
            ("unenrolled", lambda: self.config(mirror={"boards": {}}), self.config),
        )
        for n, (name, stop, undo) in enumerate(stops):
            for c in cards:  # writes the pass owes
                word = ("one", "two", "three")[n]
                cli("--board", BOARD, "comment", c, f"alpha lima {word}")
                self.write("UPDATE tasks SET title = ? WHERE id = ?", (f"alpha kilo {word}", c))
            mark: list = []

            def after(op: str, stop=stop, mark=mark) -> bool:
                if op != "MirrorIssues":
                    return False
                stop()
                mark.append(len(self.proxy.log))
                return True
            self.proxy.after = after
            self.sender_pass()
            if not mark:
                raise RigSetupError(f"stop {name}: the pass sent no listing")
            self.sender_pass(2)
            self.silent(mark[0], f"stop_in_flight.{name}")
            undo()
            self.converge(f"stop_in_flight.{name}_over", *cards)

    def privacy(self) -> None:
        canaries = self.canaries
        planted = " ".join(canaries.values())
        for _name, value in canaries.items():
            self.mk(f"alpha {value}")
            body_card = self.mk("alpha item")
            self.write("UPDATE tasks SET body = ? WHERE id = ?", (f"alpha\n{value}", body_card))
            com = self.mk("alpha comment")
            cli("--board", BOARD, "comment", com, f"alpha {value}")
        # a synthetic card with a canary in every column the projection must not read
        clean = self.mk("alpha green")
        cli("--board", BOARD, "comment", clean, "alpha green comment")
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        conn = sqlite3.connect(str(self.db), isolation_level=None, timeout=30)
        kconn = kbc.connect(board=BOARD)
        planted_columns = []
        try:
            for table, keep in (("tasks", {"id", "title", "body", "status"}),
                                ("task_comments", {"id", "task_id", "body"})):
                for _cid, col, decl, *_ in conn.execute(f"PRAGMA table_info({table})").fetchall():
                    if col in keep or "TEXT" not in (decl or "").upper():
                        continue
                    key = "id" if table == "tasks" else "task_id"
                    old = conn.execute(f"SELECT {col} FROM {table} WHERE {key} = ?", (clean,)).fetchall()
                    try:
                        conn.execute(f"UPDATE {table} SET {col} = ? WHERE {key} = ?", (planted, clean))
                        kb.get_task(kconn, clean)
                        kb.list_comments(kconn, clean)
                        planted_columns.append(f"{table}.{col}")
                    except Exception:  # a constrained or parsed column that cannot hold free text
                        if old:
                            conn.execute(f"UPDATE {table} SET {col} = ? WHERE {key} = ?", (old[0][0], clean))
            header = f"origin: discord {canaries['hostname_lan']} ({canaries['chat_id']}) session {canaries['path_home']}"
            conn.execute("UPDATE tasks SET body = ? WHERE id = ?", (f"{header}\n\nalpha green note", clean))
        finally:
            conn.close()
            kconn.close()
        self.notes["privacy_planted_columns"] = planted_columns
        self.converge("privacy")
        if clean not in self.view()["cards"]:
            raise RigSetupError("the clean card with canaries in unprojected columns is not projected")

    def faults(self) -> None:
        """The provider unreachable (one second comment page, then everything), rate limited, a reply
        lost after the provider applied it, and every request delivered twice by the proxy."""
        p = self.proxy
        c = self.mk("alpha oscar")
        for word in ("one", "two", "three"):  # two comments a page: a second page
            cli("--board", BOARD, "comment", c, f"alpha {word}")
        self.converge("faults_setup", c)
        cli("--board", BOARD, "comment", c, "alpha four")
        self.write("UPDATE task_comments SET body = 'alpha one record' WHERE task_id = ? AND body = 'alpha one'", (c,))
        p.fault("unreachable", {"MoreComments"})
        self.sender_pass()
        self.fired(p, "unreachable second page")
        with self.unreachable("everything, two passes"):
            self.sender_pass(2)
        self.converge("unreachable")

        r = self.mk("alpha papa")
        cli("--board", BOARD, "comment", r, "alpha papa comment")
        cli("--board", BOARD, "link", c, r)
        p.fault("limited", times=3)
        self.converge("rate_limited", c, r)
        self.fired(p, "rate limited")

        s = self.mk("alpha quebec")
        cli("--board", BOARD, "comment", s, "alpha quebec comment")
        cli("--board", BOARD, "link", c, s)
        self.write("UPDATE tasks SET title = 'alpha papa two' WHERE id = ?", (r,))
        for op in ("IssueCreate", "CommentCreate", "RelationCreate", "IssueUpdate"):
            p.fault("drop", {op})
        self.converge("reply_lost_after_applying", c, r, s)
        self.fired(p, "reply lost")

        t = self.mk("alpha romeo")
        cli("--board", BOARD, "comment", t, "alpha romeo comment")
        cli("--board", BOARD, "link", s, t)
        self.write("UPDATE task_comments SET body = 'alpha romeo record' WHERE task_id = ?", (t,))
        p.fault("duplicate", times=None)
        self.converge("duplicate_delivery", c, r, s, t)
        p.faults.clear()
        self.converge("faults_over")

    @contextlib.contextmanager
    def unreachable(self, what: str):
        """The provider unreachable for the whole block. A sticky fault cannot be counted down, so
        the block proves itself: the sender tried, and nothing reached the destination (else the
        outage never happened and the step tested nothing: a setup error)."""
        with self.dest._lock:
            got = len(self.dest.received)
        tried = len(self.proxy.log)
        self.proxy.faults.insert(0, ["unreachable", None, None])
        try:
            yield
        finally:
            self.proxy.faults.clear()
        with self.dest._lock:
            reached = len(self.dest.received) - got
        if reached or len(self.proxy.log) == tried:
            raise RigSetupError(f"{what}: the outage was not injected ({reached} request(s) reached the "
                                f"destination, {len(self.proxy.log) - tried} attempted)")

    @staticmethod
    def fired(proxy: Proxy, what: str) -> None:
        if proxy.faults:
            raise RigSetupError(f"{what}: scripted faults never fired: {proxy.faults}")

    def outage(self) -> None:
        """48 virtual hours with the provider unreachable while the board keeps changing."""
        made = []
        with self.unreachable("48 hour outage"):
            for hour in range(48):
                if hour % 8 == 0:
                    made.append(self.mk("alpha sierra"))
                    cli("--board", BOARD, "comment", made[-1], "alpha sierra comment")
                if hour % 12 == 6:
                    self.write("UPDATE tasks SET status = 'blocked' WHERE id = ?", (made[-1],))
                self.sender_pass()
                self.clock.sleep(3600)
        self.converge("outage_over", *made)

    def restart(self) -> None:
        """The sender killed (SIGKILL: no cleanup runs) mid-pass, after its first applied create;
        a new sender takes over."""
        p = self.mk("alpha tango")
        kids = [self.mk("alpha uniform") for _ in range(3)]
        for k in kids:
            cli("--board", BOARD, "link", p, k)
            cli("--board", BOARD, "comment", k, "alpha uniform comment")
        log = self.home / "child-requests.jsonl"
        spec = {"api": self.dest.api_url, "token": self.dest.token_url, "t": self.clock.now(), "log": str(log),
                "kill_after_op": "IssueCreate"}
        env = {**os.environ, "PYTHONPATH": str(REPO)}
        proc = subprocess.run([sys.executable, "-m", "tests.live.kanban_mirror_rig", "--sender-child", json.dumps(spec)],
                              cwd=str(REPO), env=env, capture_output=True, text=True, timeout=300)
        killed = proc.returncode in (-signal.SIGKILL, 137) if hasattr(signal, "SIGKILL") else proc.returncode == 137
        if not killed:
            raise RigSetupError(f"sender child was not killed mid-pass: rc {proc.returncode} {proc.stderr[-2000:]}")
        for line in log.read_text(encoding="utf-8").splitlines():
            t, op, body = json.loads(line)
            self.proxy.log.append((t, op, body.encode()))
        self.notes["child_requests"] = len(log.read_text(encoding="utf-8").splitlines())
        self.sender = self.new_sender()
        self.converge("restarted", p, *kids)

    # --- run -----------------------------------------------------------------------------------
    def run(self, only: Optional[list[str]] = None) -> dict:
        report: dict[str, Any] = {"ok": False, "phase": "setup", "failed_check": None, "detail": None,
                                  "scenario": None, "scenarios_run": self.scenarios_run}
        try:
            unknown = sorted(set(only or ()) - set(self.SCENARIOS))
            if unknown:
                raise RigSetupError(f"unknown scenarios {unknown}; known: {', '.join(self.SCENARIOS)}")
            self.setup()
            report["phase"] = "run"
            for name in self.SCENARIOS:
                if only and name not in only:
                    continue
                report["scenario"] = name
                self.scenarios_run.append(name)
                started = time.monotonic()
                getattr(self, name)()
                self.one_create(f"end of {name}")
                self.scope(f"end of {name}")
                self.notes.setdefault("scenario_s", {})[name] = round(time.monotonic() - started, 1)
            if not self.passed:
                raise RigSetupError("no check ran")
            report["ok"] = True
            report["scenario"] = None
        except RigCheckFailed as exc:
            report.update(phase="check", failed_check=exc.check, detail=exc.detail)
        except Exception as exc:  # a setup/driving failure is not a finding: reported as such
            import traceback

            report.update(phase="error" if report["phase"] == "run" else "setup",
                          detail=f"{type(exc).__name__}: {exc}"[:3000], traceback=traceback.format_exc()[-4000:])
        finally:
            if getattr(self, "dest", None) is not None:
                self.notes.update(requests=len(self.proxy.log), received=len(self.dest.received))
                self.dest.__exit__(None, None, None)
        report.update(passed=self.passed, notes=self.notes)
        return report


def _sender_child(spec: dict) -> int:
    """A sender in its own process, killed by SIGKILL once a reply to ``kill_after_op`` is back."""
    from hermes_cli import linear_client as lc

    log = open(spec["log"], "a", encoding="utf-8")  # noqa: SIM115 - written to the moment it dies
    seq = [0]

    def post(url, body, headers, timeout):
        op = json.loads(body)["operationName"]
        seq[0] += 1
        log.write(json.dumps([clock.now(), op, body.decode()]) + "\n")
        log.flush()
        reply = lc.http_post(url, body, {**headers, "X-Rig-Request": f"child{seq[0]}"}, timeout)
        if op == spec["kill_after_op"]:
            if hasattr(signal, "SIGKILL"):
                os.kill(os.getpid(), signal.SIGKILL)
            os._exit(137)
        return reply
    clock = Clock(spec["t"])
    _new_sender(spec["api"], spec["token"], clock, post, []).run_pass()
    return 3  # never reached the kill: the parent reports a setup error


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out")
    ap.add_argument("--only", action="append", choices=Rig.SCENARIOS)
    ap.add_argument("--sender-child")
    a = ap.parse_args(argv)
    from tests.hermes_cli.kanban_public_oracle import _apply_module_overrides

    _apply_module_overrides()
    if a.sender_child is not None:
        return _sender_child(json.loads(a.sender_child))
    if not a.out:
        ap.error("--out is required")
    if os.path.lexists(a.out):
        ap.error(f"--out {a.out} exists: refusing to overwrite it")
    try:
        rig = Rig()  # refuses a home it may not write
        out = open(a.out, "x", encoding="utf-8")  # never overwrite, never follow a planted link
    except (RigSetupError, OSError) as exc:
        ap.error(str(exc))
    with out:
        report = rig.run(a.only)
        out.write(json.dumps(report, sort_keys=True, default=str, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
