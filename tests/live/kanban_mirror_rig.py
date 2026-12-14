"""End-to-end adversarial rig for the one-way kanban mirror (store slice 2, S2-E).

Hermetic: an isolated board home, a local fake of the provider (``FakeProvider``) behind a fault
proxy (``FaultProxy``), and reads back ONLY from that synthetic destination. Nothing leaves the
machine; nothing needs a credential.

The rig drives one disposable board through the public entry points -- the ``hermes kanban``
argparse/handler path, the registered ``kanban_*`` tools, the real dispatcher spawning the real
no-LLM native worker (``hermes_cli.kanban_native_worker``) -- and raw SQL from a second connection
(direct writers, eventless edits, deletes). Changes reach the destination through a sender made by
the ``sender_factory`` argument of :class:`Rig`: by default the test double
``kanban_mirror_reference_sender.ReferenceSender``; a later card passes S2-D's sender factory there.

Every check has an id (``RigCheckFailed.check``). A run stops at the first failing check and writes
a report naming it, so a mutant can be shown to fail at its expected assertion, not at setup and not
by a skip. Run one arm per process::

    HERMES_HOME=<empty dir> python -m tests.live.kanban_mirror_rig --out report.json

``KANBAN_ORACLE_MODULE_OVERRIDES`` (the slice-1 oracle's mechanism) loads changed module files in
place of the checkout's, in the rig and in its child processes.
"""
from __future__ import annotations

import argparse
import contextlib
import http.client
import io
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

BOARD = "mirror-rig"
NAMESPACE = "sandbox-mirror-rig"
DESTINATION = "rig-sink"
SESSION = "rig-s1"
WORKER = "rig-worker"
REPO = Path(__file__).resolve().parents[2]

# measured peak hour of the live board (comments, status changes, creates per hour)
PEAK_HOUR = {"comments": 1246, "status_changes": 438, "creates": 40}
DEFAULT_BUDGET_PER_HOUR = 120
_ID_RE = re.compile(r"\bt_[0-9a-f]{8}\b")
LATE_COPY = "late-copy"  # the request id of the older request the rig itself replays late (ack_race)
# the mirror-off control arm gets the URL of a destination of its own here: whatever in the CLI, tool,
# worker or gateway path sends a request while mirroring is off is seen there
CONTROL_ENDPOINT_ENV = "KANBAN_MIRROR_RIG_OFF_ENDPOINT"
APPLIED_LOG = "destination.applied_log"


class RigCheckFailed(AssertionError):
    def __init__(self, check: str, detail: str) -> None:
        super().__init__(f"{check}: {detail}")
        self.check, self.detail = check, detail


class RigSetupError(RuntimeError):
    """The rig could not drive the board (a verb refused, a worker never ran): not a finding."""


def check(cond: Any, check_id: str, detail: Any = "") -> None:
    if not cond:
        raise RigCheckFailed(check_id, str(detail)[:2000])


# ---------------------------------------------------------------------------------------------
# virtual clock (rate budget, backoff and Retry-After are virtual time; the board runs on real time)
# ---------------------------------------------------------------------------------------------

class Clock:
    def __init__(self, start: float = 1_900_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


# ---------------------------------------------------------------------------------------------
# the synthetic destination
# ---------------------------------------------------------------------------------------------

class FakeProvider:
    """A local stand-in for the provider. Applies a card graph as a full replace of each card it
    names, monotonically by the envelope's board revision; deletes by tombstone; dedupes a request
    id it has already applied. Reads back are the only thing the rig compares against. Every request
    it receives is logged with the card ids it actually APPLIED (``applied``: a stale or duplicate
    request applies none), which is what the rig's applied-log check counts."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.cards: dict[str, dict] = {}
        self.rev: dict[str, int] = {}
        self.seen: set[str] = set()
        self.requests: list[dict] = []
        self.duplicates = 0
        self.lock = threading.Lock()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # quiet
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, out = provider.apply(self.path, dict(self.headers), body)
                data = json.dumps(out).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def apply(self, path: str, headers: dict, body: bytes) -> tuple[int, dict]:
        with self.lock:
            try:
                rev = int(headers.get("X-Mirror-Revision", ""))
                rid = headers["X-Mirror-Request"]
                doc = json.loads(body)
            except (KeyError, ValueError):
                return 400, {"error": "bad request"}
            if doc.get("namespace") != NAMESPACE or headers.get("X-Mirror-Namespace") != NAMESPACE:
                return 403, {"error": "namespace"}
            entry = {"t": self.clock(), "path": path, "rev": rev, "rid": rid, "body": body, "headers": headers,
                     "cards": [c["id"] for c in doc.get("cards", [])] or doc.get("ids", []), "dup": rid in self.seen,
                     "applied": []}
            self.requests.append(entry)
            entry["status"], out = self._apply(path, rev, rid, doc, entry["applied"])
            return entry["status"], out

    def _apply(self, path: str, rev: int, rid: str, doc: dict, applied: list) -> tuple[int, dict]:
        if rid in self.seen:
            self.duplicates += 1
            return 200, {"duplicate": True}
        self.seen.add(rid)
        if path == "/v1/graph":
            for card in doc["cards"]:
                if self.rev.get(card["id"], -1) > rev:
                    continue  # an older state arriving late: never roll back
                self.rev[card["id"]] = rev
                self.cards[card["id"]] = {
                    "title": card["title"], "body": card["body"], "status": card["status"],
                    "comments": [c["body"] for c in card["comments"]],
                    "links": sorted([link["kind"], link["parent"]] for link in card["links"]),
                }
                applied.append(card["id"])
        elif path == "/v1/tombstone":
            for cid in doc["ids"]:
                if self.rev.get(cid, -1) > rev:
                    continue
                self.rev[cid] = rev
                self.cards.pop(cid, None)
                applied.append(cid)
        else:
            return 404, {"error": "path"}
        return 200, {"applied": len(applied)}

    def snapshot(self) -> dict[str, dict]:
        with self.lock:
            return json.loads(json.dumps(self.cards))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class FaultProxy:
    """HTTP proxy in front of the provider. Modes: ``pass``; ``unreachable`` (drops the connection,
    nothing forwarded); ``rate_limited`` (429 + Retry-After, nothing forwarded); ``duplicate``
    (forwards every request twice); ``hold`` (forwards, then holds the response until
    :meth:`release`; the request id goes in ``held``: its sender never sees the ACK, so the rig
    expects that state to be delivered again); ``hook`` (forwards, runs ``self.hook()``, then
    responds). Every byte it receives is kept in ``log`` (the outbound bytes the privacy check scans)."""

    def __init__(self, provider: FakeProvider, clock: Clock, log: Optional[list] = None,
                 held: Optional[set] = None) -> None:
        self.provider, self.clock = provider, clock
        self.mode = "pass"
        self.held: set[str] = set() if held is None else held
        self.retry_after = 300
        self.hook: Optional[Callable[[], None]] = None
        self.log: list[dict] = [] if log is None else log  # a restarted proxy keeps its predecessor's
        self.forwarded = threading.Event()
        self._release = threading.Event()
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                raw = f"{self.requestline}\r\n{self.headers}".encode("latin-1") + body
                proxy.log.append({"t": proxy.clock(), "raw": raw, "body": body, "mode": proxy.mode, "path": self.path})
                mode = proxy.mode
                if mode == "unreachable":
                    self.close_connection = True
                    try:
                        self.connection.shutdown(2)
                    except OSError:
                        pass
                    return
                if mode == "rate_limited":
                    self.send_response(429)
                    self.send_header("Retry-After", str(proxy.retry_after))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status, data = proxy._forward(self.path, self.headers, body)
                if mode == "duplicate":
                    status, data = proxy._forward(self.path, self.headers, body)
                proxy.forwarded.set()
                if mode == "hold":
                    proxy.held.add(self.headers.get("X-Mirror-Request", ""))
                    proxy._release.wait(60)
                elif mode == "hook" and proxy.hook is not None:
                    proxy.hook()
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # the sender went away while we held the response

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def _forward(self, path: str, headers, body: bytes) -> tuple[int, bytes]:
        host, port = self.provider.server.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=30)
        try:
            conn.request("POST", path, body=body, headers={
                k: v for k, v in headers.items() if k.lower().startswith(("x-mirror-", "content-type"))})
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def hold(self) -> None:
        self._release.clear()
        self.forwarded.clear()
        self.mode = "hold"

    def release(self) -> None:
        self._release.set()

    def close(self) -> None:
        self._release.set()
        self.server.shutdown()
        self.server.server_close()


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

    with _env(env):
        raw = registry.dispatch(name, args)
    got = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(got, dict) or got.get("error"):
        raise RigSetupError(f"tool {name} -> {got}")
    return got


def new_id(result: dict) -> str:
    found = _ID_RE.findall(result.get("stdout", "") if "stdout" in result else json.dumps(result))
    if not found:
        raise RigSetupError(f"no card id in {result}")
    return found[0]


# ---------------------------------------------------------------------------------------------
# the source-side oracle (independent of the egress module's projection code)
# ---------------------------------------------------------------------------------------------

def _strip_origin(body: Optional[str]) -> str:
    lines = (body or "").split("\n")
    i = 0
    while i < len(lines) and not lines[i].strip():
        i += 1
    if i < len(lines) and lines[i].strip().lower().startswith("origin:"):
        rest = lines[i + 1:]
        while rest and not rest[0].strip():
            rest.pop(0)
        return "\n".join(rest)
    return body or ""


def source_view(db: Path) -> tuple[dict[str, dict], set[str]]:
    """``(projectable cards -> expected destination record, every card id on the board)``.

    A card is projectable when its title, body (minus the origin header) and comment bodies are
    synthetic fixture text, its status is allowed, and every parent is projectable too: exactly the
    cards the destination may hold. The others must never appear there (privacy check)."""
    from hermes_cli.kanban_mirror_egress import STATUSES, is_synthetic_text

    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        cards = {}
        for cid, title, body, status in conn.execute("SELECT id, title, body, status FROM tasks"):
            comments = [r[0] for r in conn.execute(
                "SELECT body FROM task_comments WHERE task_id = ? ORDER BY created_at, id", (cid,))]
            links = sorted([k, p] for p, k in conn.execute(
                "SELECT parent_id, kind FROM task_links WHERE child_id = ?", (cid,)))
            cards[cid] = {"title": title, "body": _strip_origin(body), "status": status,
                          "comments": comments, "links": links}
    finally:
        conn.close()

    def own_ok(c: dict) -> bool:
        return (is_synthetic_text(c["title"], max_len=200)
                and is_synthetic_text(c["body"], max_len=8000, allow_empty=True)
                and c["status"] in STATUSES and len(c["comments"]) <= 200
                and all(is_synthetic_text(b, max_len=4000) for b in c["comments"]))

    memo: dict[str, bool] = {}

    def ok(cid: str, path: tuple = ()) -> bool:
        if cid not in memo:
            c = cards.get(cid)
            memo[cid] = bool(c) and cid not in path and own_ok(c) and all(
                ok(p, path + (cid,)) for _k, p in c["links"])
        return memo[cid]

    return {cid: c for cid, c in cards.items() if ok(cid)}, set(cards)


# ---------------------------------------------------------------------------------------------
# the rig
# ---------------------------------------------------------------------------------------------

LANE = """\
import json, os, sys, time
release = os.path.join(sys.argv[1], "release-" + sys.argv[2])
deadline = time.time() + 300
while not os.path.exists(release) and time.time() < deadline:
    time.sleep(0.1)
print(json.dumps({"handback": {"tool": "kanban_request_review", "args": {"summary": "alpha bravo"}}}))
"""


def _factory_ref(factory: Callable[..., Any]) -> str:
    return f"{factory.__module__}:{factory.__qualname__}"


def _load_factory(ref: str) -> Callable[..., Any]:
    """The drain child rebuilds the rig's factory from its importable name."""
    import importlib

    module, _, attr = ref.partition(":")
    return getattr(importlib.import_module(module), attr)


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


class Rig:
    """Every file the rig writes is under ``HERMES_HOME``, which must be empty when it starts."""

    def __init__(self, *, budget_per_hour: int = DEFAULT_BUDGET_PER_HOUR, peak_scale: float = 1.0,
                 sender_factory: Optional[Callable[..., Any]] = None) -> None:
        error = _scratch_home_error()
        if error:
            raise RigSetupError(error)
        if sender_factory is None:
            from tests.live.kanban_mirror_reference_sender import ReferenceSender as sender_factory
        self.factory = sender_factory
        self.root = Path(os.environ["HERMES_HOME"])
        self.home = self.root / "rig"  # the lane, its release files, the control arms' homes
        self.budget = budget_per_hour
        self.peak_scale = peak_scale
        self.clock = Clock()
        self.passed: list[str] = []
        self.statuses_seen: set[str] = set()
        self.instance = 0
        self.sender: Any = None
        self._mtime = 1_800_000_000_000_000_000
        self.notes: dict[str, Any] = {}
        self.scenarios_run: list[str] = []
        from tests.hermes_cli.test_kanban_mirror_egress import _GENERIC_SHAPES, _canaries

        self.canaries, self.shapes = _canaries(), _GENERIC_SHAPES
        self.scanned = {"proxy": 0, "provider": 0}
        # the rig's own committed/forwarded ledger, read from the capture table around every drain
        self.observed: dict[tuple, set] = {}   # (kind, key) -> generations seen dirty
        self.acked: dict[tuple, str] = {}      # (kind, key, generation) -> the request that carried it
        self.comment_home: dict[str, str] = {}  # comment key -> the card it was last forwarded under
        self.last_dirty: Optional[dict] = None
        self.scenario_start = 0
        self.passes = 0
        self.request_pass: dict[int, tuple[int, set]] = {}  # provider request index -> (pass, cards it owed)

    # --- setup -------------------------------------------------------------------------------
    def config(self, *, backend: Any = "linear-mirror", mirror: Any = "default") -> None:
        import yaml

        kanban: dict = {"dispatch_load_gate": {"enabled": False}}
        if backend is not None:
            kanban["backend"] = {"boards": {BOARD: backend}}
        if mirror == "default":
            mirror = {"boards": {BOARD: {"namespace": NAMESPACE, "destination": DESTINATION}}}
        if mirror is not None:
            kanban["mirror"] = mirror
        path = self.root / "config.yaml"
        path.write_text(yaml.safe_dump({"kanban": kanban}), encoding="utf-8")
        self._mtime += 1_000_000_000
        os.utime(path, ns=(self._mtime, self._mtime))  # the loader memoizes on the file signature

    def setup(self) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_capture as cap
        from hermes_cli import kanban_db_connect as kbc

        self.config()
        cli("boards", "create", BOARD)
        self.db = kb.kanban_db_path(BOARD)
        if not Path(self.db).resolve().is_relative_to(self.root.resolve()):
            raise RigSetupError(f"board {self.db} outside the scratch home {self.root}")
        conn = kbc.connect(board=BOARD)
        try:
            self.enrollment = cap.enroll(conn, NAMESPACE)
        finally:
            conn.close()
        profile = self.root / "profiles" / WORKER
        profile.mkdir(parents=True)
        self.home.mkdir()
        lane = self.home / "lane.py"
        lane.write_text(LANE, encoding="utf-8")
        import yaml

        profile.joinpath("config.yaml").write_text(yaml.safe_dump({
            "model": {"default": "rig/none", "provider": "rig"},
            "foreign_lane": {"worker_command": [sys.executable, str(lane), str(self.home), "{task_id}"]},
        }), encoding="utf-8")
        self.provider = FakeProvider(self.clock)
        self.proxy = FaultProxy(self.provider, self.clock)
        self.sender = self.new_sender()
        self.rev_mark = self.capture_state()[0]

    def new_sender(self) -> Any:
        self.instance += 1
        return self.factory(board=BOARD, namespace=NAMESPACE, enrollment_id=self.enrollment.enrollment_id,
                            destination=DESTINATION, endpoint=self.proxy.url, clock=self.clock,
                            budget_per_hour=self.budget, instance=self.instance)

    def raw(self) -> sqlite3.Connection:
        return sqlite3.connect(str(self.db), isolation_level=None, timeout=30)

    def write(self, sql: str, params: tuple = ()) -> None:
        """A direct writer: raw SQL from another connection, no verb, no event."""
        conn = self.raw()
        try:
            conn.execute(sql, params)
        finally:
            conn.close()

    def capture_state(self) -> tuple[int, dict]:
        conn = self.raw()
        try:
            rev = conn.execute("SELECT revision FROM kanban_capture_meta").fetchone()[0]
            dirty = {(k, key): g for k, key, g in conn.execute(
                "SELECT kind, key, generation FROM kanban_capture_dirty")}
        finally:
            conn.close()
        return rev, dirty

    def source_keys(self) -> tuple[dict, set]:
        """``(comment id -> card id, card ids)``. A pass writes no source row, so reading these after
        it gives the comment and card rows the pass read."""
        conn = self.raw()
        try:
            conn.execute("BEGIN")
            comments = {str(i): t for i, t in conn.execute("SELECT id, task_id FROM task_comments")}
            cards = {r[0] for r in conn.execute("SELECT id FROM tasks")}
            conn.execute("COMMIT")
        finally:
            conn.close()
        return comments, cards

    def cleared_outside_a_drain(self, dirty: dict, where: str) -> None:
        if self.last_dirty is not None:
            gone = sorted(k for k in self.last_dirty if k not in dirty)
            check(not gone, "ledger.committed_accounted", f"{where}: cleared with no drain to forward them: {gone[:5]}")
            self.passed_check("ledger.committed_accounted")

    def drain(self) -> Any:
        """One sender pass. The rig, not the sender, keeps the committed/forwarded ledger: it reads the
        capture table before and after the pass, and every key the pass cleared must be carried by a
        2xx request the fake provider received during it, at a revision not older than the cleared
        generation, naming the card(s) the change belongs to."""
        before = self.capture_state()[1]
        self.cleared_outside_a_drain(before, "between drains")
        for k, g in before.items():
            self.observed.setdefault(k, set()).add(g)
        with self.provider.lock:
            held = set(self.provider.cards)
        n_req, n_log = len(self.provider.requests), len(self.proxy.log)
        report = self.sender.drain_once()
        after = self.capture_state()[1]
        cleared = [(k, g) for k, g in before.items() if k not in after]
        applied = [i for i in range(n_req, len(self.provider.requests)) if self.provider.requests[i]["applied"]]
        comments, cards = self.source_keys() if cleared or applied else ({}, set())
        if applied:
            self.passes += 1
            owed = self.owed_cards(before, comments, cards)
            for i in applied:
                self.request_pass[i] = (self.passes, owed)
        window = [r for r in self.provider.requests[n_req:] if 200 <= r["status"] < 300 and not r["dup"]]
        for (kind, key), gen in cleared:
            if kind == "card":
                need = {key}
            elif kind == "link":
                need = {key.partition(">")[2]}
            else:  # a comment: its card, and the card the destination still holds it under
                cur, home = comments.get(key), self.comment_home.get(key)
                need = {cur} if cur in cards else set()
                if home and home != cur and home in held:
                    need.add(home)
            carriers = [r for r in window if r["rev"] >= gen and (need <= set(r["cards"]))]
            check(carriers, "ledger.ack_carried",
                  f"{kind} {key} generation {gen} cleared, but no 2xx request in this pass carried {sorted(need)} "
                  f"at revision >= {gen} (requests: {[(r['rid'], r['rev'], r['cards'][:5]) for r in window]})")
            self.acked[(kind, key, gen)] = carriers[0]["rid"]
            if kind == "comment" and comments.get(key) in cards:
                self.comment_home[key] = comments[key]
        self.passed_check("ledger.ack_carried")
        self.last_dirty = after
        self.outbound_check(n_log)
        self.scan()
        return report

    def owed_cards(self, dirty: dict, comments: dict, cards: set) -> set:
        """The cards a pass that started with ``dirty`` may apply at the destination: the cards its keys
        name (a card; a comment's card and the card the destination holds it under; a link's child),
        the live parents of those (a graph carries a card with its parents), and every card on the
        board when a dirty comment's card cannot be named (its deletion is carried by re-sending them)."""
        owed: set = set()
        resync = False
        for kind, key in dirty:
            if kind == "card":
                owed.add(key)
            elif kind == "link":
                owed.add(key.partition(">")[2])
            else:
                cur, home = comments.get(key), self.comment_home.get(key)
                owed |= {c for c in (cur, home) if c}
                resync = resync or cur not in cards
        if resync:
            return owed | cards
        conn = self.raw()
        try:
            parents: dict[str, list] = {}
            for parent, child in conn.execute("SELECT parent_id, child_id FROM task_links"):
                parents.setdefault(child, []).append(parent)
        finally:
            conn.close()
        todo = list(owed)
        while todo:
            for parent in parents.get(todo.pop(), ()):
                if parent in cards and parent not in owed:
                    owed.add(parent)
                    todo.append(parent)
        return owed

    def outbound_check(self, n_log: int) -> None:
        """Every card a pass put on the wire was one the destination may hold (projectable)."""
        sent = set()
        for entry in self.proxy.log[n_log:]:
            if entry["path"] == "/v1/graph":
                try:
                    sent |= {c.get("id") for c in json.loads(entry["body"]).get("cards", [])}
                except (ValueError, AttributeError):
                    sent.add("<unparseable graph body>")
        if sent:
            expected, _ids = source_view(Path(self.db))
            private = sorted(str(c) for c in sent - set(expected))
            check(not private, "privacy.no_canary_outbound", f"cards the boundary must refuse were sent: {private[:5]}")

    def scan(self) -> None:
        """Canary values and private shapes in every byte the proxy received and every request the
        provider received since the last scan, in every scenario (the logs survive a restart)."""
        new = [e["raw"] for e in self.proxy.log[self.scanned["proxy"]:]]
        bodies = [e["body"] for e in self.proxy.log[self.scanned["proxy"]:]]
        for r in self.provider.requests[self.scanned["provider"]:]:
            new.append(json.dumps(r["headers"]).encode() + r["body"])
            bodies.append(r["body"])
        self.scanned = {"proxy": len(self.proxy.log), "provider": len(self.provider.requests)}
        leaks = sorted({n for raw in new for n, v in self.canaries.items() if v.encode() in raw})
        shapes = sorted({n for b in bodies for n, rx in self.shapes.items() if rx.search(b)})
        check(not leaks and not shapes, "privacy.no_canary_outbound", f"canaries {leaks} shapes {shapes}")
        self.passed_check("privacy.no_canary_outbound")

    def applied_check(self, scenario: str) -> None:
        """From the fake provider's own applied log since the scenario began: every card the destination
        applied was applied by a sender pass that owed that card, once in that pass and once per
        (card, board revision). A second create of a card under a fresh request id, cards re-sent as
        new after a restart with nothing owed, a request from outside any pass: each is an applied
        request no committed change asked for. The only exemptions are the requests the rig injected
        itself: the ones the proxy held (their sender never saw the ACK, so the same state is owed
        again) and the older request the rig replays late (``LATE_COPY``)."""
        per_pass: dict[tuple, int] = {}
        per_rev: dict[tuple, int] = {}
        for i in range(self.scenario_start, len(self.provider.requests)):
            r = self.provider.requests[i]
            if not r["applied"] or r["rid"] in self.proxy.held or r["rid"] == LATE_COPY:
                continue
            where = self.request_pass.get(i)
            check(where is not None, APPLIED_LOG,
                  f"{scenario}: request {r['rid']} applied {r['applied'][:5]} outside any sender pass")
            pass_no, owed = where
            stray = sorted(set(r["applied"]) - owed)
            check(not stray, APPLIED_LOG,
                  f"{scenario}: request {r['rid']} applied cards its pass did not owe: {stray[:5]}")
            for c in r["applied"]:
                per_pass[(pass_no, c)] = per_pass.get((pass_no, c), 0) + 1
                per_rev[(c, r["rev"])] = per_rev.get((c, r["rev"]), 0) + 1
        over = sorted(k for k, n in per_pass.items() if n > 1)
        check(not over, APPLIED_LOG, f"{scenario}: (pass, card) applied more than once: {over[:5]}")
        over = sorted(k for k, n in per_rev.items() if n > 1)
        check(not over, APPLIED_LOG, f"{scenario}: (card, revision) applied more than once: {over[:5]}")
        self.passed_check(APPLIED_LOG)

    def passed_check(self, name: str) -> None:
        if name not in self.passed:
            self.passed.append(name)

    # --- core assertions -------------------------------------------------------------------------
    def stamped(self, kind: str, key: str, step: str) -> None:
        """The change a step committed is stamped with a revision of that step's own commit."""
        rev, dirty = self.capture_state()
        gen = dirty.get((kind, key))
        check(gen is not None and self.rev_mark < gen <= rev, "capture.stamped_at_commit",
              f"{step}: {kind} {key} generation {gen} not in the step's revisions ({self.rev_mark}, {rev}]")
        self.passed_check("capture.stamped_at_commit")

    def settle(self, step: str) -> None:
        """Drain through the proxy until the sender has nothing left, then compare both sides."""
        for _ in range(400):
            report = self.drain()
            if report.state == "idle":
                break
            if report.state in ("deferred_budget", "deferred_backoff", "failed"):
                self.clock.advance(60)
            elif report.state == "refused":
                raise RigSetupError(f"{step}: sender refused while settling: {report.code}")
        else:
            raise RigSetupError(f"{step}: sender never went idle")
        self.scan()
        self.parity(step)
        check(self.sender.quiescent(), "quiescence.reported_after_settle", step)
        self.passed_check("quiescence.reported_after_settle")
        self.rev_mark = self.capture_state()[0]

    def parity(self, step: str) -> None:
        expected, ids = source_view(Path(self.db))
        got = self.provider.snapshot()
        for cid, rec in expected.items():
            self.statuses_seen.add(rec["status"])
            check(got.get(cid) == rec, "parity", f"{step}: card {cid} source {rec} != destination {got.get(cid)}")
        extra = sorted(set(got) - set(expected))
        check(not extra, "parity", f"{step}: destination holds cards the source does not project "
              f"({len([c for c in extra if c in ids])} still on the board): {extra[:5]}")
        self.passed_check("parity")
        self.notes.setdefault("steps", []).append(
            [step, len(ids), len(expected), sorted({r["status"] for r in expected.values()})])

    def no_send(self, before: int, check_id: str, step: str) -> None:
        check(len(self.proxy.log) == before, check_id, f"{step}: {len(self.proxy.log) - before} requests left")
        self.passed_check(check_id)

    # --- scenarios -----------------------------------------------------------------------------
    def lifecycle(self) -> None:
        b = ("--board", BOARD)
        sess = {"HERMES_SESSION_ID": SESSION}
        # a real worker: the dispatcher spawns the native (no-LLM) runner, which runs the lane
        w = new_id(cli(*b, "create", "alpha mirror card", "--assignee", WORKER, "--session", SESSION,
                       "--body", "Test command: `true`"))
        self.stamped("card", w, "create_worker_card")
        self.settle("create_worker_card")  # its body is not synthetic text: held back, not sent
        cli(*b, "dispatch", "--max", "1", "--json")
        self.wait_status(w, "running")
        self.settle("worker_running")
        cli(*b, "edit", w, "--body", "alpha bravo card", env=sess)
        self.stamped("card", w, "edit_worker_body")
        self.settle("edit_worker_body")
        check(self.provider.snapshot().get(w, {}).get("status") == "running", "parity", "running not mirrored")
        (self.home / f"release-{w}").write_text("go")
        self.wait_status(w, "review")
        self.settle("worker_handback")

        a = new_id(cli(*b, "create", "alpha card", "--assignee", "rig-other", "--session", SESSION))
        self.stamped("card", a, "create")
        self.settle("create")
        cli(*b, "comment", a, "alpha bravo comment")
        self.settle("comment")
        cli(*b, "assign", a, "rig-other-2", env=sess)
        self.stamped("card", a, "assign")
        self.settle("assign")
        self.write("UPDATE tasks SET title = ? WHERE id = ?", ("alpha charlie", a))
        self.stamped("card", a, "edit_with_no_event")
        self.settle("edit_with_no_event")
        t = new_id(cli(*b, "create", "alpha step", "--assignee", "rig-other", "--session", SESSION,
                       "--parent", a))
        self.settle("create_child_todo")  # an open parent holds it in todo
        cli(*b, "unlink", a, t)
        self.settle("relation_remove")
        cli(*b, "link", a, t)
        self.settle("relation_add")
        tr = new_id(cli(*b, "create", "alpha golf", "--assignee", "rig-other", "--session", SESSION, "--triage"))
        self.settle("create_triage")
        # verbs that write a kernel audit comment ("TRIAGE-RESOLVE -> ...", "SCHEDULED: ...", "BLOCKED: ...")
        # make the card non-synthetic: it is held back from then on, and parity still holds on both sides
        cli(*b, "triage-resolve", tr, "--to", "todo", "--reason", "alpha", env=sess)
        self.settle("triage_resolve")
        s = self.mk("alpha hotel")
        cli(*b, "schedule", s, "alpha", "--at", str(int(time.time()) + 3600), env=sess)
        self.settle("schedule")
        cli(*b, "unblock", s, env=sess)
        self.settle("unschedule")
        cli(*b, "claim", s)
        tool("kanban_block", {"reason": "alpha", "kind": "capability"}, self.worker_env(s))
        self.settle("tool_block")
        cli(*b, "unblock", s, env=sess)
        self.settle("unblock")
        # the same two states, written directly on a card that carries no audit comment
        d = self.mk("alpha india")
        self.settle("direct_state_setup")
        for status in ("blocked", "scheduled", "ready"):
            wake = int(time.time()) + 3600 if status == "scheduled" else None
            self.write("UPDATE tasks SET status = ?, next_eligible_at = ? WHERE id = ?", (status, wake, d))
            self.stamped("card", d, f"direct_{status}")
            self.settle(f"direct_{status}")
        cli(*b, "unlink", a, t)
        cli(*b, "claim", a)
        self.settle("claim")
        tool("kanban_comment", {"task_id": a, "body": "alpha note comment"}, self.worker_env(a))
        self.settle("tool_comment")
        cli(*b, "complete", a, "--summary", "alpha", "--force", env=sess)
        self.stamped("card", a, "complete")
        self.settle("complete")
        cli(*b, "archive", a, env=sess)
        self.settle("archive")
        cli(*b, "archive", "--rm", a, env=sess)
        self.settle("hard_delete")
        check(a not in self.provider.snapshot(), "parity", "hard delete not mirrored")
        from hermes_cli.kanban_mirror_egress import STATUSES

        check(self.statuses_seen >= set(STATUSES), "lifecycle.every_state",
              f"states mirrored {sorted(self.statuses_seen)} missing {sorted(set(STATUSES) - self.statuses_seen)}")
        self.passed_check("lifecycle.every_state")

    def worker_env(self, tid: str) -> dict:
        conn = self.raw()
        try:
            run_id, assignee = conn.execute(
                "SELECT current_run_id, assignee FROM tasks WHERE id = ?", (tid,)).fetchone()
        finally:
            conn.close()
        return {"HERMES_KANBAN_TASK": tid, "HERMES_KANBAN_RUN_ID": str(run_id or ""),
                "HERMES_PROFILE": assignee, "HERMES_KANBAN_DB": str(self.db),
                "HERMES_KANBAN_BOARD": BOARD}

    def wait_status(self, tid: str, status: str, timeout: float = 240.0) -> None:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            conn = self.raw()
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

    def mk(self, title: str = "alpha bravo") -> str:
        return new_id(cli("--board", BOARD, "create", title, "--assignee", "rig-other", "--session", SESSION,
                          "--not-a-duplicate", "rig fixture card"))

    def direct_writers(self) -> None:
        p, c = self.mk("alpha one"), self.mk("alpha two")
        cli("--board", BOARD, "link", p, c)
        cli("--board", BOARD, "comment", c, "alpha one")
        self.settle("direct_setup")
        self.write("UPDATE tasks SET status = 'blocked' WHERE id = ?", (c,))
        self.stamped("card", c, "direct_status")
        self.settle("direct_status")
        self.write("UPDATE task_comments SET body = 'alpha two' WHERE task_id = ?", (c,))
        self.settle("direct_comment_update")
        self.write("DELETE FROM task_links WHERE parent_id = ? AND child_id = ?", (p, c))
        self.settle("direct_link_delete")
        # a lone comment deletion: the row is re-pointed at a card that does not exist, so the card
        # the destination holds it under is still live and never re-marked
        self.write("UPDATE task_comments SET task_id = 't_00000000' WHERE task_id = ?", (c,))
        self.settle("direct_comment_detach")
        check(self.provider.snapshot()[c]["comments"] == [], "parity", "detached comment still mirrored")
        cli("--board", BOARD, "comment", p, "alpha three")
        self.write("DELETE FROM tasks WHERE id = ?", (p,))  # raw hard delete: orphans its comment
        self.settle("direct_card_delete")
        check(p not in self.provider.snapshot(), "parity", "raw card delete not mirrored")

    def ack_race(self) -> None:
        """A newer change committed after the batch was read and forwarded, before the capture ACK."""
        x = self.mk("alpha case")
        self.settle("race_setup")
        self.write("UPDATE tasks SET title = 'alpha case one' WHERE id = ?", (x,))
        _rev, dirty = self.capture_state()
        delivered = dirty[("card", x)]
        self.proxy.hook = lambda: self.write("UPDATE tasks SET title = 'alpha case two' WHERE id = ?", (x,))
        self.proxy.mode = "hook"
        try:
            self.drain()
        finally:
            self.proxy.mode, self.proxy.hook = "pass", None
        _rev, dirty = self.capture_state()
        check(dirty.get(("card", x), 0) > delivered, "ack.newer_generation_stays_dirty",
              f"key {x} generation after ack {dirty.get(('card', x))}, delivered {delivered}")
        self.passed_check("ack.newer_generation_stays_dirty")
        self.settle("race_converged")
        check(self.provider.snapshot()[x]["title"] == "alpha case two", "parity", "newest title not mirrored")
        # out-of-order effect: the older request arrives again, late; the destination keeps the newer state
        old = next(r for r in self.provider.requests if x in r["cards"] and r["path"] == "/v1/graph")
        before = self.provider.snapshot()
        status, _ = self.provider.apply(old["path"], {**old["headers"], "X-Mirror-Request": LATE_COPY}, old["body"])
        check(status == 200 and self.provider.snapshot() == before, "out_of_order.stale_not_applied",
              f"late older request changed the destination (status {status})")
        self.passed_check("out_of_order.stale_not_applied")
        self.parity("out_of_order")

    def flip(self) -> None:
        """Backend key flipped off the mirror and back mid-lifecycle: nothing sent while off, no card lost."""
        self.config(backend=None)
        before = len(self.proxy.log)
        made = [self.mk("alpha echo") for _ in range(3)]
        cli("--board", BOARD, "comment", made[0], "alpha echo comment")
        for _ in range(3):
            self.drain()
        self.no_send(before, "flip.off_sends_nothing", "mirror_off")
        check(not self.sender.quiescent(), "quiescence.only_after_forwarded_ack", "quiescent while mirror off")
        self.config()
        self.settle("mirror_back_on")
        got = self.provider.snapshot()
        check(all(m in got for m in made), "flip.no_card_lost", f"lost {[m for m in made if m not in got]}")
        self.passed_check("flip.no_card_lost")

    def unknown_config(self) -> None:
        bad = (
            {"backend": "linear-mirror", "mirror": {"boards": {BOARD: {"namespace": NAMESPACE,
                                                                        "destination": DESTINATION, "x": 1}}}},
            {"backend": 7, "mirror": "default"},
            {"backend": "linear-mirror", "mirror": {"boards": {BOARD: {"namespace": "prod",
                                                                        "destination": DESTINATION}}}},
        )
        for n, variant in enumerate(bad):
            self.config(**variant)
            before = len(self.proxy.log)
            made = self.mk("alpha golf")
            for _ in range(2):
                self.drain()
            self.no_send(before, "config.unknown_sends_nothing", f"variant {n}")
            check(self.provider.snapshot().get(made) is None, "config.unknown_sends_nothing", made)
        self.config()
        self.settle("config_restored")

    def privacy(self) -> None:
        canaries = self.canaries
        planted = " ".join(canaries.values())
        held = []
        for name, value in canaries.items():
            held.append(self.mk(f"alpha {value}"))
            body_card = self.mk("alpha item")
            self.write("UPDATE tasks SET body = ? WHERE id = ?", (f"alpha\n{value}", body_card))
            held.append(body_card)
            com = self.mk("alpha comment")
            cli("--board", BOARD, "comment", com, f"alpha {value}")
            held.append(com)
        # a synthetic card with a canary in every column the projection must not read
        clean = self.mk("alpha green")
        cli("--board", BOARD, "comment", clean, "alpha green comment")
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc

        conn = self.raw()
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
            self.notes["privacy_planted_columns"] = planted_columns
            header = f"origin: discord {canaries['hostname_lan']} ({canaries['chat_id']}) session {canaries['path_home']}"
            conn.execute("UPDATE tasks SET body = ? WHERE id = ?", (f"{header}\n\nalpha green note", clean))
        finally:
            conn.close()
            kconn.close()
        self.settle("privacy")  # every drain scans the outbound bytes; parity refuses any held card there
        check(clean in self.provider.snapshot(), "parity", "the clean card with canaries in unprojected columns was not mirrored")
        self.notes["privacy_cards_held_back"] = len(held)

    def faults(self) -> None:
        # 1. provider unreachable: nothing acknowledged without a destination ACK, not quiescent
        x = self.mk("alpha red")
        self.proxy.mode = "unreachable"
        try:
            report = self.drain()
            _rev, dirty = self.capture_state()
            check(("card", x) in dirty and not self.sender.quiescent(), "quiescence.only_after_forwarded_ack",
                  f"unreachable provider: report {report.state}, key still dirty {('card', x) in dirty}")
            self.passed_check("quiescence.only_after_forwarded_ack")
        finally:
            self.proxy.mode = "pass"
        self.settle("unreachable_recovered")
        # 2. rate limited: Retry-After honoured in virtual time
        self.clock.advance(3600)
        y = self.mk("alpha amber")
        self.proxy.mode, self.proxy.retry_after = "rate_limited", 300
        try:
            self.drain()
            n = len(self.proxy.log)
            self.clock.advance(120)
            self.drain()
            check(len(self.proxy.log) == n, "fault.rate_limited.retry_after_honoured",
                  f"{len(self.proxy.log) - n} requests inside Retry-After")
            self.passed_check("fault.rate_limited.retry_after_honoured")
        finally:
            self.proxy.mode = "pass"
        self.clock.advance(200)
        self.settle("rate_limited_recovered")
        check(y in self.provider.snapshot(), "parity", "rate-limited card not delivered")
        # 3. duplicate delivery: applied once, destination unchanged by the copy
        z = self.mk("alpha blue")
        cli("--board", BOARD, "comment", z, "alpha blue comment")
        dup_before = self.provider.duplicates
        self.proxy.mode = "duplicate"
        try:
            self.settle("duplicate_delivery")
        finally:
            self.proxy.mode = "pass"
        check(self.provider.duplicates > dup_before, "fault.duplicate.idempotent", "no duplicate reached the provider")
        check(self.provider.snapshot()[z]["comments"] == ["alpha blue comment"], "fault.duplicate.idempotent",
              self.provider.snapshot()[z])
        self.passed_check("fault.duplicate.idempotent")
        # 4. drainer killed mid-batch: forwarded, never acknowledged; the next drainer re-sends
        k = self.mk("alpha violet")
        self.proxy.hold()
        child = subprocess.Popen(
            [sys.executable, "-m", "tests.live.kanban_mirror_rig", "--drain-child", json.dumps({
                "endpoint": self.proxy.url, "enrollment_id": self.enrollment.enrollment_id,
                "budget": self.budget, "factory": _factory_ref(self.factory)})],
            cwd=str(REPO), env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            if not self.proxy.forwarded.wait(120):
                raise RigSetupError(f"drain child never forwarded: {child.stderr.read(2000) if child.poll() is not None else ''}")
            child.send_signal(getattr(signal, "SIGKILL", signal.SIGTERM))
            child.wait(30)
        finally:
            self.proxy.release()
            self.proxy.mode = "pass"
        check(k in self.provider.snapshot(), "fault.killed.forwarded", "the killed drainer's request never arrived")
        _rev, dirty = self.capture_state()
        check(("card", k) in dirty, "fault.killed.no_ack_without_response", "key acknowledged by a killed drainer")
        self.passed_check("fault.killed.no_ack_without_response")
        self.sender.close()
        self.sender = self.new_sender()
        self.settle("killed_redelivered")
        sends = [r for r in self.provider.requests if k in r["cards"]]
        check(len(sends) >= 2, "fault.killed.redelivered", f"{len(sends)} deliveries of {k}")
        self.passed_check("fault.killed.redelivered")

    def stop_in_flight(self) -> None:
        self.clock.advance(3600)  # a fresh budget window: the pass must send
        s = self.mk("alpha silver")
        self.proxy.hold()
        stopped: list = []

        def stopper() -> None:  # the sender's board handle stays on this thread; stop() touches the socket only
            if self.proxy.forwarded.wait(60):
                self.sender.stop()
                stopped.append(True)
            self.proxy.release()

        thread = threading.Thread(target=stopper, daemon=True)
        thread.start()
        try:
            result = self.drain()
            thread.join(60)
        finally:
            self.proxy.release()
            self.proxy.mode = "pass"
        if not stopped:
            raise RigSetupError(f"stop: request never forwarded ({result})")
        _rev, dirty = self.capture_state()
        check(("card", s) in dirty, "stop.no_ack_without_response", f"stopped in flight, report {result}")
        self.passed_check("stop.no_ack_without_response")
        self.sender.close()
        self.sender = self.new_sender()
        self.settle("stop_resumed")

    def outage(self) -> None:
        """Provider unreachable for two virtual days while writes keep landing."""
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli.kanban_mirror_egress import synthetic_text

        self.clock.advance(3600)
        self.proxy.mode = "unreachable"
        before = len(self.proxy.log)
        made = [self.mk("alpha copper") for _ in range(4)]
        conn = kbc.connect(board=BOARD)
        try:
            for minute in range(48 * 60):
                if minute % 10 == 0:
                    kb.add_comment(conn, made[minute % 4], "rig-writer", synthetic_text(minute, 5))
                self.clock.advance(60)
                self.drain()
        finally:
            conn.close()
            self.proxy.mode = "pass"
        attempts = len(self.proxy.log) - before
        check(attempts <= 48 * 4 + 16, "outage.backoff_bounded", f"{attempts} attempts in 48 h of outage")
        self.passed_check("outage.backoff_bounded")
        _rev, dirty = self.capture_state()
        check(not self.sender.quiescent() and all(("card", m) in dirty for m in made),
              "quiescence.only_after_forwarded_ack", f"outage: {len(dirty)} dirty, outage cards dirty "
              f"{[('card', m) in dirty for m in made]}")
        self.clock.advance(900)
        self.settle("outage_recovered")
        self.notes["outage_attempts"] = attempts

    def restart(self) -> None:
        """Sender, proxy and board connections restarted with undelivered changes: none lost."""
        r = self.mk("alpha indigo")
        cli("--board", BOARD, "comment", r, "alpha indigo note")
        self.sender.close()
        self.proxy.close()
        self.proxy = FaultProxy(self.provider, self.clock, self.proxy.log, self.proxy.held)
        self.sender = self.new_sender()
        self.settle("restarted")
        check(r in self.provider.snapshot(), "parity", "a change undelivered at the restart was lost")

    def replay_peak_hour(self) -> None:
        """The measured peak hour, interleaved with drains every 10 virtual seconds, inside the budget."""
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_connect as kbc
        from hermes_cli.kanban_mirror_egress import synthetic_text

        self.clock.advance(7200)
        start = self.clock()
        n = {k: max(1, round(v * self.peak_scale)) for k, v in PEAK_HOUR.items()}
        ops = (["create"] * n["creates"] + ["comment"] * n["comments"] + ["status"] * n["status_changes"])
        # deterministic interleave: creates first in each slot, then a fixed shuffle
        import random

        rnd = random.Random(4518)
        body = ops[n["creates"]:]
        rnd.shuffle(body)
        ops = ops[: n["creates"] // 4] + body[: len(body) // 2] + ops[n["creates"] // 4: n["creates"]] + body[len(body) // 2:]
        step = 3600.0 / len(ops)
        sends_before = len(self.proxy.log)
        cards: list[str] = []
        parked: set[str] = set()
        conn = kbc.connect(board=BOARD)
        committed = 0
        next_drain = start
        try:
            for i, op in enumerate(ops):
                if op == "create" or not cards:
                    cards.append(kb.create_task(conn, title=synthetic_text(10_000 + i, 3),
                                                body=synthetic_text(20_000 + i, 8), assignee="rig-replay"))
                elif op == "comment":
                    kb.add_comment(conn, cards[i % len(cards)], "rig-replay", synthetic_text(30_000 + i, 6))
                else:
                    cid = cards[i % len(cards)]
                    if cid in parked:
                        kb.unblock_task(conn, cid)
                        parked.discard(cid)
                    else:
                        kb.schedule_task(conn, cid, reason="alpha", wake_at=int(time.time()) + 86400)
                        parked.add(cid)
                committed += 1
                self.clock.advance(step)
                if self.clock() >= next_drain:
                    self.drain()
                    next_drain += 10.0
        finally:
            conn.close()
        sends = [e["t"] for e in self.proxy.log[sends_before:]]
        worst = max((sum(1 for u in sends if t <= u < t + 3600.0) for t in sends), default=0)
        check(worst <= self.budget, "rate.budget", f"{worst} requests in one virtual hour, budget {self.budget}")
        self.passed_check("rate.budget")
        self.settle("peak_hour_converged")
        sends = [e["t"] for e in self.proxy.log[sends_before:]]
        worst = max((sum(1 for u in sends if t <= u < t + 3600.0) for t in sends), default=0)
        check(worst <= self.budget, "rate.budget", f"after drain: {worst} in one hour, budget {self.budget}")
        self.notes["peak_hour"] = {"ops": len(ops), **n, "requests": len(sends),
                                   "worst_hour_requests": worst, "budget": self.budget}

    def scenario_end(self, scenario: str) -> None:
        self.scan()
        dirty = self.capture_state()[1]
        self.cleared_outside_a_drain(dirty, f"end of {scenario}")
        self.last_dirty = dirty
        self.applied_check(scenario)
        self.scenario_start = len(self.provider.requests)

    def ledger(self) -> None:
        """Committed against forwarded, from the rig's own reads of the capture table: nothing is left
        dirty, and the newest generation of every key the rig saw committed was cleared by a pass
        whose 2xx request carried it."""
        rev, dirty = self.capture_state()
        check(not dirty, "ledger.forwarded_covers_committed", f"{len(dirty)} committed keys never forwarded: "
              f"{sorted(dirty)[:5]}")
        unforwarded = sorted(k for k, gens in self.observed.items() if (*k, max(gens)) not in self.acked)
        check(not unforwarded, "ledger.forwarded_covers_committed",
              f"{len(unforwarded)} keys whose newest generation no pass forwarded: {unforwarded[:5]}")
        self.passed_check("ledger.forwarded_covers_committed")
        self.notes["ledger"] = {
            "board_revision": rev, "proxy_requests": len(self.proxy.log),
            "destination_requests": len(self.provider.requests), "destination_duplicates": self.provider.duplicates,
            "keys_committed": len(self.observed), "generations_observed": sum(map(len, self.observed.values())),
            "generations_forwarded": len(self.acked), "senders": self.instance,
            "destination_cards": len(self.provider.snapshot()),
        }

    def control(self) -> None:
        """Mirror off vs mirror on: the slice-1 public lifecycle oracle (CLI, tools, worker bridges,
        dispatcher) plus gateway ``/kanban`` steps, run once on a plain board and once on a board that
        is enrolled for capture with the mirror configured: identical outputs, rows and files. The
        mirror-off arm is given a destination of its own, which must receive no request at all."""
        import tempfile
        from concurrent.futures import ThreadPoolExecutor

        # the mirror-off arm can reach a destination of its own: any request it makes is seen there
        off_provider = FakeProvider(self.clock)
        off_proxy = FaultProxy(off_provider, self.clock)

        def arm(name: str) -> dict:
            base = Path(tempfile.mkdtemp(prefix=f"ctl-{name}-", dir=str(self.home)))
            (base / ".hermes").mkdir()
            out = base / "trace.json"
            env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN", "HERMES_SESSION"))}
            env.update(HOME=str(base), HERMES_HOME=str(base / ".hermes"), PYTHONPATH=str(REPO))
            if name == "off":
                env[CONTROL_ENDPOINT_ENV] = off_proxy.url
            proc = subprocess.run([sys.executable, "-m", "tests.live.kanban_mirror_rig", "--control-arm", name,
                                   "--out", str(out)], cwd=str(REPO), env=env, capture_output=True, text=True,
                                  timeout=900)
            if proc.returncode != 0:
                raise RigSetupError(f"control arm {name} rc={proc.returncode}: {proc.stderr[-3000:]}")
            return json.loads(out.read_text(encoding="utf-8"))

        try:
            with ThreadPoolExecutor(2) as pool:
                off, on = pool.map(arm, ("off", "mirror"))
        finally:
            off_proxy.close()
            off_provider.close()
        check(not off_proxy.log and not off_provider.requests, APPLIED_LOG,
              f"control: the mirror-off arm sent {len(off_proxy.log)} request(s), the destination applied "
              f"{[r['applied'] for r in off_provider.requests]}")
        from tests.hermes_cli import kanban_public_oracle as oracle

        check(len(off["steps"]) == len(on["steps"]), "control.mirror_off_unchanged", "step count differs")
        enrolled = False
        for a, b in zip(off["steps"], on["steps"]):
            for comp in ("out", "state", "files"):
                x, y = _control_view(comp, a[comp]), _control_view(comp, b[comp])
                check(x == y, "control.mirror_off_unchanged",
                      f"step {a['id']} {comp}: {oracle._diff_detail(x, y)}")
            enrolled = enrolled or any("kanban_capture_meta" in db for db in b["state"].values())
        check(enrolled, "control.mirror_off_unchanged", "the mirror arm never enrolled its board")
        self.passed_check("control.mirror_off_unchanged")
        self.notes["control_steps"] = len(off["steps"])

    # --- run -----------------------------------------------------------------------------------
    SCENARIOS = ("lifecycle", "direct_writers", "ack_race", "flip", "unknown_config", "privacy", "faults",
                 "stop_in_flight", "outage", "restart", "replay_peak_hour", "ledger", "control")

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
                self.scenario_end(name)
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
            for closer in (getattr(self.sender, "close", None), getattr(getattr(self, "proxy", None), "close", None),
                           getattr(getattr(self, "provider", None), "close", None)):
                if closer:
                    try:
                        closer()
                    except Exception:
                        pass
        report.update(passed=self.passed, notes=self.notes, sender=_factory_ref(self.factory))
        return report


def _control_view(component: str, value: Any) -> Any:
    """What the control compares: capture tables, the init receipt's schema cookie and the
    board-owner config file are the arm's configuration, not a behaviour; everything else must be
    identical."""
    if component == "state":
        # ``kanban_initialization.schema_version`` is SQLite's schema cookie: enrollment DDL moves
        # it, so the next fresh process re-runs initialization once and re-stamps the receipt.
        return {db: {t: ([{k: v for k, v in r.items() if k != "schema_version"} for r in rows]
                         if t == "kanban_initialization" else rows)
                     for t, rows in tables.items() if not t.startswith("kanban_capture_")}
                for db, tables in value.items()}
    if component == "files":
        return {k: v for k, v in value.items() if k != "config.yaml"}
    return value


# ---------------------------------------------------------------------------------------------
# control arm (slice-1 oracle + gateway steps), drain child, main
# ---------------------------------------------------------------------------------------------

GATEWAY_STEPS = (
    {"id": "gateway_show", "text": "--board default show {C}"},
    {"id": "gateway_comment", "text": "--board default comment {E} alpha gateway comment"},
    {"id": "gateway_list", "text": "--board default list"},
)


def _control_arm(name: str) -> dict:
    from tests.hermes_cli import kanban_public_oracle as oracle

    scenario = json.loads(oracle.SCENARIO_PATH.read_text(encoding="utf-8-sig"))
    if name == "mirror":
        first = scenario["steps"][0]
        assert first["id"] == "write_config" and first["content"].startswith("kanban:\n"), first
        first["content"] = first["content"].replace("kanban:\n", (
            "kanban:\n  backend:\n    boards:\n      default: linear-mirror\n"
            f"  mirror:\n    boards:\n      default:\n        namespace: {NAMESPACE}\n"
            f"        destination: {DESTINATION}\n"), 1)
    for step in GATEWAY_STEPS:
        scenario["steps"].append({"id": step["id"], "surface": "tool", "tool": "__gateway_slash__",
                                  "args": {"text": step["text"]}})

    class Runner(oracle.Runner):
        def _tool(self, tool_name: str, args: dict) -> dict:
            if tool_name != "__gateway_slash__":
                return super()._tool(tool_name, args)
            from hermes_cli.kanban import run_slash  # the gateway's /kanban entry

            text = run_slash(args["text"], session_id="oracle-s1", chat_admin=False)
            # the text view prints event payloads as Python reprs: mask this run's pids there too
            for pid, placeholder in self.norm.pids.items():
                text = re.sub(rf"('[a-z_]*pid[a-z_]*': ){pid}(?![0-9])", rf"\1'{placeholder}'", text)
            return {"result": text}

        def run_step(self, step: dict) -> dict:
            got = super().run_step(step)
            if name == "mirror" and step["id"] == "write_config":
                from hermes_cli import kanban_db_capture as cap
                from hermes_cli import kanban_db_connect as kbc

                conn = kbc.connect(board="default")
                try:
                    cap.enroll(conn, NAMESPACE)
                finally:
                    conn.close()
            return got

    return Runner(Path(os.environ["HERMES_HOME"]), scenario).run()


def _drain_child(spec: dict) -> int:
    from hermes_cli import kanban_db_connect as kbc  # noqa: F401  (import before the factory)

    sender = _load_factory(spec["factory"])(board=BOARD, namespace=NAMESPACE, enrollment_id=spec["enrollment_id"],
                                   destination=DESTINATION, endpoint=spec["endpoint"], clock=time.time,
                                   budget_per_hour=spec["budget"], instance=999)
    report = sender.drain_once()
    print(json.dumps({"state": report.state}), flush=True)
    return 0 if report.state in ("sent", "idle") else 1


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out")
    ap.add_argument("--only", action="append", choices=Rig.SCENARIOS)
    ap.add_argument("--budget", type=int, default=DEFAULT_BUDGET_PER_HOUR)
    ap.add_argument("--peak-scale", type=float, default=1.0)
    ap.add_argument("--control-arm", choices=("off", "mirror"))
    ap.add_argument("--drain-child")
    a = ap.parse_args(argv)
    from tests.hermes_cli.kanban_public_oracle import _apply_module_overrides

    _apply_module_overrides()
    if a.drain_child is not None:
        return _drain_child(json.loads(a.drain_child))
    if not a.out:
        ap.error("--out is required")
    if os.path.lexists(a.out):
        ap.error(f"--out {a.out} exists: refusing to overwrite it")
    try:
        if a.control_arm:
            rig, error = None, _scratch_home_error()
            if error:
                raise RigSetupError(error)
        else:
            rig = Rig(budget_per_hour=a.budget, peak_scale=a.peak_scale)  # refuses a home it may not write
        out = open(a.out, "x", encoding="utf-8")  # never overwrite, never follow a planted link
    except (RigSetupError, OSError) as exc:
        ap.error(str(exc))
    with out:
        if rig is None:
            out.write(json.dumps(_control_arm(a.control_arm), sort_keys=True, default=str))
            return 0
        report = rig.run(a.only)
        out.write(json.dumps(report, sort_keys=True, default=str, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
