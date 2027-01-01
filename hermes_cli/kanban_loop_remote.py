"""Pool-host side of a worker whose agent loop runs on its card's host (``hermes_cli.kanban_loop_stub`` starts it).

``hermes_cli.kanban_loop_attach`` starts this process in a session of its own, so it outlives the stub's ssh
connection. Its input is one line, the start: the commit, the per-run home and the environment. After that the loop
asks and the stub answers, one request at a time, through two files of this host that the attach carries
(:class:`Spool`); what the loop prints reaches the card's run log the same way. A request is written once and waits
for its answer for as long as the stub is away: a board write is made once, by the stub, which sends an answer again
after a lost connection and never the write. A board call waits for its answer until the link closes, and the
executor's own deadline is raised over that wait, so the model is never told a call timed out that can still be
applied.

The stub may be gone for good while this process cannot know it, and the card's next run starts once this host has
proven this run dead, or 16 minutes after the stub was last known alive. So once the stub has proven nothing for
``kanban_loop_attach.HOLD_SECONDS`` this process starts no tool call (:meth:`Spool.hold`; one that runs already is left
alone). A call that was held is started only on a new proof of the stub; when its wait ends any other way it is
refused, never started late. Every tool call goes through one of three places, and all three wait
(:func:`hold_tool_calls`): the agent's own calls, whatever serves them (the registry, an agent-level tool such as
``memory`` or ``manage_connections``, a memory provider, a context engine, a connector); the calls made for a running
tool or a plugin (an ``execute_code`` script, a connector batch, ``ctx.call_tool``); and a plugin's direct dispatch.

What is no tool call goes on during the hold: model calls, a child agent (whose own tool calls are held), and commands
already running, in the background or not. They are this run's own and end with it. Nor do the requests to the stub
wait here, the exit, the transcript, the heartbeat: the attach hands them on only to a stub that has just proven
itself, and to none once this run has given up.

The run ends when the stub says stop, when a write of the run's files fails, or after
``kanban_loop_attach.ORPHAN_SECONDS`` of that silence, and always the same way (:meth:`Spool._end`): every process it
started, whatever process group or session it moved to, then this process and its group. On a host that gives the run
no cgroup those processes are found by the run's name in their environment, so this process puts it into the
environment of every process it starts (:func:`carry_fence`), whatever environment the caller built for it.
"""
from __future__ import annotations

import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import queue
import re
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Optional

from terminal_backends.loop_oom_order import protect_loop

TICK_SECONDS = 20.0         # one request for the operator's new comments and the heartbeat
END_GRACE_SECONDS = 30.0    # after the input closes: SIGTERM, this long to finish, SIGKILL
END_OTHERS_SECONDS = 5.0    # a run that ends itself: what it started has this long between its SIGTERM and SIGKILL
HELD_SECONDS = 240.0        # a tool call waits this long for the stub's proof, then is refused: under the executor's deadline
REGISTRY = "usage-registry.json"
NO_BOARD = "/dev/null/no-board-on-a-pool-host"     # a board open fails here and creates nothing
CODE_REMOVED = "code_generation_removed"     # failure reason of a failed exit whose own source tree is gone


class LinkClosed(Exception):
    """The connection is gone (or busy past the caller's wait): the request was not answered."""


class Held(Exception):
    """A tool call may not start, and why: the stub has proven nothing for too long, or this run is over."""


class Unattached:
    """Files of this host whose ``kanban_attach`` failed. The run's workspace is not kept once its card is done, so a
    handback waits for them: refused as done, and named in the reason when the card is blocked."""

    def __init__(self):
        self._failed: dict[str, set[str]] = {}      # path -> its own name and the names it was to be attached under

    def note(self, args: dict, answer: str) -> None:
        raw = str(args.get("path") or "").strip()
        path = os.path.normpath(os.path.expanduser(raw)) if raw else ""
        names = {n for n in (os.path.basename(path), str(args.get("filename") or "")) if n}
        if json.loads(answer).get("ok"):
            self._failed = {p: known for p, known in self._failed.items()
                            if not (self._is_copy(p, known, path, names) if path else self._has_digest(p, args))}
        elif path:
            self._failed.setdefault(path, set()).update(names)

    @staticmethod
    def _is_copy(failed: str, known: set[str], path: str, names: set[str]) -> bool:
        """The file itself, or beside it report.csv.gz, report.csv.zip or a part, report-1.csv, of report.csv."""
        if path == failed:
            return True
        copies = []
        for stem, ext in map(os.path.splitext, known):
            part = re.escape(stem) + r"[-_.]\d{1,3}" + re.escape(ext)
            copies.append(rf"{re.escape(stem + ext)}\.(gz|zip)|{part}(\.(gz|zip))?")
        return os.path.dirname(path) == os.path.dirname(failed) and any(
            re.fullmatch(copy, name) for copy in copies for name in names)

    @staticmethod
    def _has_digest(failed: str, args: dict) -> bool:
        """An attach as base64 names no path; the board checked its digest, so equal bytes are the same file."""
        with contextlib.suppress(OSError):
            digest = hashlib.sha256(Path(failed).read_bytes()).hexdigest()
            return digest == str(args.get("expected_sha256")).strip().lower()
        return False

    def left(self) -> str:
        return ", ".join(f"{os.uname().nodename}:{p}" for p in self._failed if os.path.isfile(p))


class Link:
    def __init__(self, rfd: int, wfd: int):
        self._in, self._out = os.fdopen(rfd, "rb"), os.fdopen(wfd, "wb")
        self._lock, self._answers = threading.Lock(), queue.SimpleQueue()
        self.closed = False
        self.receipt = False        # the stub has answered this run's exit receipt

    def read_start(self) -> dict:
        return json.loads(self._in.readline())

    def watch(self, on_close=None) -> None:
        threading.Thread(target=self._read, args=(on_close or end_process_group,), daemon=True).start()

    def _read(self, on_close) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in self._in:
                self._answers.put(json.loads(line))
        self.closed = True
        self._answers.put(None)
        on_close()

    def request(self, op: str, *, wait: float = -1, **fields: Any) -> Any:
        """Send one request and block for its answer. ``wait`` bounds only the wait for another request in flight."""
        if self.closed or not self._lock.acquire(timeout=wait):
            raise LinkClosed(op)
        try:
            self._out.write(json.dumps({"op": op, **fields}, default=str).encode() + b"\n")
            self._out.flush()
            reply = self._answers.get()
        except (OSError, ValueError) as exc:
            raise LinkClosed(op) from exc
        finally:
            self._lock.release()
        if reply is None:
            self._answers.put(None)     # every later caller sees the end too
            raise LinkClosed(op)
        return reply["answer"]

    def hold(self) -> None:
        """Return when a tool call may start; raise :class:`Held` when it may not. Nothing to wait for here: this
        link ends with its connection, and this process with it."""


class Spool(Link):
    """The link as files of the run's directory on this host: requests are appended to one, answers are read from
    the other as the attach appends them. Requests are numbered and carry the run's fence, and only the answer that
    carries the number of the request in flight is taken: one the stub sent twice is taken once, and one to another
    request never. The link closes on a ``stop`` line, on a write that failed, or once the stub has proven nothing
    for ``ORPHAN_SECONDS`` (``heard``, see ``kanban_loop_attach``). Closing removes ``live`` first: the attach hands
    no request of this run to the stub after that, so one answered here with "not retried" is never applied."""

    def __init__(self, directory: str):
        from hermes_cli.kanban_loop_attach import bell, clock_ns
        self._at, self._clock = Path(directory), clock_ns
        self._bell, self._answered = bell(self._at, "asked"), bell(self._at, "answered")
        self._req = os.open(self._at / "req", os.O_WRONLY | os.O_APPEND)
        self._ans, self._heard = os.open(self._at / "ans", os.O_RDONLY), os.open(self._at / "heard", os.O_RDONLY)
        self._lock, self._answers = threading.Lock(), queue.SimpleQueue()
        self.closed = self.receipt = False
        self.why = ""               # why the link closed
        self._sent = self._taken = 0
        self._asked, self._born = threading.Event(), clock_ns()

    def read_start(self) -> dict:
        return json.loads(sys.stdin.buffer.readline())     # the attach wrote it and closed the pipe

    def watch(self, on_close=None) -> None:
        super().watch(on_close or self._end)

    def silent(self) -> float:
        """Seconds since the stub last proved it was there; before its first proof, longer than any limit."""
        return (self._clock() - os.fstat(self._heard).st_mtime_ns) / 1e9

    def hold(self) -> None:
        """Return when a tool call may start: the stub has proven itself within ``HOLD_SECONDS``. Waits up to
        :data:`HELD_SECONDS` for that proof, and nothing else lets a call that waited start: when the link closes
        meanwhile (a stop, the 15-minute end) or the time is up, :class:`Held` is raised and the call is refused. So is
        one that was given up while it waited: the executor interrupts a call's thread before it tells the model that
        the call timed out. An exception, not a return value: a caller that forgets to look cannot start the call."""
        from tools.context import is_interrupted
        from hermes_cli.kanban_loop_attach import HOLD_SECONDS
        until, held = time.monotonic() + HELD_SECONDS, False
        while not self.closed and self.silent() > HOLD_SECONDS:
            if time.monotonic() >= until:
                raise Held(f"the board's host has proven nothing for {self.silent():.0f} s, and this run starts no "
                           "tool call until it does. Not started; call it again")
            if not held:
                held = True
                print(f"loop host: nothing from the stub for {HOLD_SECONDS} s; no tool call starts until it is back",
                      file=sys.stderr, flush=True)
            time.sleep(0.5)
            if is_interrupted():
                raise Held("it timed out or was cancelled while it waited for the board's host. Not started")
        if self.closed:
            raise Held(f"this run is over ({self.why}). Not started")
        if held:
            print("loop host: the stub is back; tool calls go on", file=sys.stderr, flush=True)

    def request(self, op: str, *, wait: float = -1, **fields: Any) -> Any:
        from hermes_cli.kanban_loop_attach import ring
        if self.closed or not self._lock.acquire(timeout=wait):
            raise LinkClosed(op)
        try:
            self._sent += 1
            self._asked.set()
            data = json.dumps({"op": op, "seq": self._sent, "fence": self._at.name, **fields}, default=str).encode() + b"\n"
            try:
                while data:
                    data = data[os.write(self._req, data):]
                ring(self._bell)
            except OSError as exc:      # a full disk: what was written of the line is never completed nor sent again
                self._fail(f"could not write a request ({exc})")
                raise LinkClosed(op) from exc
            reply = self._answers.get()
        finally:
            self._lock.release()
        if reply is None:
            self._answers.put(None)     # every later caller sees the end too
            raise LinkClosed(op)
        return reply["answer"]

    def _over(self, why: str) -> None:
        """Close the link. ``live`` goes first (removing needs no space): from here on no request is handed on."""
        if self.closed:
            return
        self.why = why
        with contextlib.suppress(OSError):
            os.unlink(self._at / "live")
        self.closed = True
        with contextlib.suppress(OSError):
            (self._at / "why").write_text(why, encoding="utf-8")
        with contextlib.suppress(OSError):
            print(f"loop host: {why}; this run ends", file=sys.stderr, flush=True)

    def _fail(self, why: str) -> None:
        """End this run on a failed write of its files: say why where the stub will find it, and close the link, which
        ends the run (:meth:`_read`)."""
        from hermes_cli.kanban_loop_attach import fault
        fault(self._at)
        self._over(why)

    def _read(self, on_close) -> None:
        from hermes_cli.kanban_loop_attach import CHUNK, ORPHAN_SECONDS, POLL_SECONDS, rung
        rest, why = b"", "a write of its files failed"
        while not self.closed:
            data = os.read(self._ans, CHUNK)
            if not data:
                if min(self.silent(), (self._clock() - self._born) / 1e9) > ORPHAN_SECONDS:
                    why = f"its stub proved nothing for {ORPHAN_SECONDS // 60} minutes, so it ended itself"
                    break
                if self._sent > self._taken:
                    rung(self._answered, POLL_SECONDS)      # an answer is on its way
                elif self._asked.wait(1.0):         # nothing is: a stop is seen within the second
                    self._asked.clear()
                continue
            *lines, rest = (rest + data).split(b"\n")
            words = [w for w in map(_word, lines) if w]
            if any("stop" in w for w in words):
                why = "it was told to stop"
                break
            for word in words:
                if self._taken < self._sent == word.get("seq"):
                    self._taken = self._sent
                    self._answers.put(word)
        self._over(why)
        self._answers.put(None)
        on_close()

    def _end(self) -> None:
        """End the run from inside, as a host that proves it dead does (``kanban_loop_attach.reap``): every process
        it started, wherever that went, SIGTERM and :data:`END_OTHERS_SECONDS` later SIGKILL; then this process."""
        from hermes_cli.kanban_loop_attach import reap
        try:
            reap(self._at, self._at.name, END_OTHERS_SECONDS)
        finally:                    # whatever became of the others: this process and its group end
            end_process_group()


def _word(line: bytes) -> Optional[dict]:
    """One line of the answers file; None for a line a dead connection cut off (its answer comes again)."""
    try:
        word = json.loads(line)
    except ValueError:
        return None
    return word if isinstance(word, dict) else None


def _board_call_floor(_args: dict) -> float:
    """How long a board call may wait for its answer: until a link whose stub is gone has closed itself."""
    from hermes_cli.kanban_loop_attach import ORPHAN_SECONDS
    return ORPHAN_SECONDS + END_GRACE_SECONDS


_POPEN_ENV = 9      # where ``env`` is among ``Popen``'s arguments after ``args``, in every Python this runs on


def carry_fence() -> None:
    """Make every process this one starts carry the run's name (``kanban_loop_attach.FENCE_ENV``): the host's proof
    that the run is dead, where it has no cgroup, is that no process carries it. A child that is given this
    process's environment has it already. One that is given an environment built for it (``execute_code``, an MCP
    server, a PTY command: each from its own list of names) gets it added here, in the three calls every such start
    goes through: ``subprocess.Popen`` (``subprocess.run``, asyncio and anyio start their children with it),
    ``os.execve`` (``os.execvpe``, ``os.spawnve`` and a PTY's fork end in it) and ``os.posix_spawn``. No-op in a
    process that is not a run's."""
    from hermes_cli.kanban_loop_attach import FENCE_ENV
    at = os.environ.get(FENCE_ENV)
    if at is None:
        return

    def named(env: Any) -> Any:
        return env if env is None else {**env, FENCE_ENV: at}

    popen = subprocess.Popen.__init__

    def start(self: Any, args: Any, *rest: Any, **kw: Any) -> None:
        if len(rest) > _POPEN_ENV:          # ``env`` given by position
            rest = (*rest[:_POPEN_ENV], named(rest[_POPEN_ENV]), *rest[_POPEN_ENV + 1:])
        elif "env" in kw:
            kw["env"] = named(kw["env"])
        popen(self, args, *rest, **kw)

    def with_name(call: Any) -> Any:
        return lambda path, argv, env, **kw: call(path, argv, named(env), **kw)

    subprocess.Popen.__init__ = start       # type: ignore[method-assign]
    for name in ("execve", "posix_spawn", "posix_spawnp"):
        setattr(os, name, with_name(getattr(os, name)))


def end_process_group() -> None:
    os.killpg(0, signal.SIGTERM)  # windows-footgun: ok — pool hosts are POSIX; this process leads the group
    time.sleep(END_GRACE_SECONDS)
    os.killpg(0, signal.SIGKILL)  # windows-footgun: ok — as above


def hold_tool_calls(link: Link) -> None:
    """Make every tool call of this process pass :meth:`Link.hold` right before it starts, or be refused with the
    reason. The agent's own calls wait around ``execute``, the one callable its executor runs for a call whatever
    serves it, so a new kind of tool is held with no line here."""
    from agent import tool_executor
    from tools import calls
    from tools.registry import registry, tool_error

    def held(name: str, start: Any) -> Any:
        try:
            link.hold()
        except Held as why:
            return tool_error(f"{name}: {why}")
        return start()

    run, nested, dispatch = tool_executor._run_agent_tool_execution_middleware, calls._execute_tool, registry.dispatch

    def agent_call(agent: Any, *, function_name: str, execute: Any, **kw: Any) -> Any:
        return run(agent, function_name=function_name,
                   execute=lambda args: held(function_name, lambda: execute(args)), **kw)

    vars(tool_executor).update(_run_agent_tool_execution_middleware=agent_call)
    vars(calls).update(_execute_tool=lambda name, *args, **kw: held(name, lambda: nested(name, *args, **kw)))
    registry.dispatch = lambda name, args, **kw: held(name, lambda: dispatch(name, args, **kw))


def forward_board(link: Link) -> None:
    """Point every board call this process makes at the stub: the kanban toolset as registered (no list of verbs), the
    heartbeat and comment poll as one tick, and the four writes the turn code makes without a tool."""
    from agent import turn_finalizer
    from gateway.session_context import resolve_current_session_id
    from hermes_cli import kanban_worker_exit
    from hermes_cli.kanban_off_turn import OffTurn
    from tools import kanban_tools as kt
    from tools.registry import registry, tool_error

    unattached = Unattached()

    def forwarder(name: str):
        def handler(args: dict, **kw: Any) -> str:
            if not kt._is_dispatcher_owned_worker():     # the stub cannot see a delegate child's context
                return tool_error(f"{name} refused: only the card's own worker reaches the board")
            left = unattached.left()
            if left and name in ("kanban_complete", "kanban_request_review"):
                return tool_error(f"{name} refused, the card is unchanged: kanban_attach failed for {left}. Attach each "
                                  "file again, by path or, if that keeps failing, its same bytes as content_base64 with "
                                  "expected_sha256. Over the size limit: put report.csv.gz, report.csv.zip or parts "
                                  "report-1.csv, report-2.csv beside report.csv and attach those. Or call "
                                  "kanban_block: the operator gets these paths with the reason.")
            if left and name == "kanban_block" and args.get("reason"):
                args = {**args, "reason": f"{args['reason']}\nNot attached, still on the host: {left}"}
            try:
                answer = link.request("tool", name=name, args=args, session=resolve_current_session_id(),
                                      task_id=kw.get("task_id"))
                if name == "kanban_attach":
                    unattached.note(args, answer)
                return answer
            except LinkClosed:
                return tool_error(f"{name}: the board connection ended, so this run is over. Not retried.")
        return handler

    for entry in registry.get_all_entries():
        if entry.toolset == "kanban":
            entry.handler = forwarder(entry.name)
            entry.deadline_floor = _board_call_floor     # the answer or the link's end comes first, never a timeout
    hold_tool_calls(link)

    state: dict[str, Any] = {"due": 0.0, "progress_at": None}
    notes: list[str] = []
    off_turn = OffTurn("kanban-tick")

    def heartbeat(progress_at: Optional[float] = None) -> bool:
        state["progress_at"] = progress_at
        return False

    def ask() -> None:
        with contextlib.suppress(LinkClosed):
            notes.extend(link.request("tick", wait=0, progress_at=state["progress_at"]))

    def tick(agent: Any) -> bool:
        if not hasattr(agent, "steer") or not kt._is_dispatcher_owned_worker():
            return False
        now = time.monotonic()
        if now >= state["due"] and not off_turn.busy:    # still asking: stays due, asked again once that one is back
            state["due"] = now + TICK_SECONDS
            off_turn.run(ask)                            # a late answer is steered in at a later activity
        fresh = list(notes)                              # a late answer may add more while these are steered
        if not fresh or not agent.steer("\n\n".join(fresh)):
            return False                                 # refused between turns: offered again at the next activity
        del notes[:len(fresh)]
        return True

    vars(kt).update(heartbeat_current_worker_from_env=heartbeat, inject_new_comments_from_env=tick)

    def quiet(op: str, **fields: Any) -> Any:
        with contextlib.suppress(LinkClosed):
            return link.request(op, wait=3, **fields)    # may run in a signal handler that interrupted a request

    def exit_status(code, failure_reason=None, exit_class=None, model_turn_completed=False) -> None:
        if code and not os.path.exists(__file__):        # every import from here on failed (t_65898df2)
            failure_reason = CODE_REMOVED
        with contextlib.suppress(LinkClosed):            # not answered: main() reports again on its way out
            link.request("exit", wait=3, code=code, failure_reason=failure_reason, exit_class=exit_class,
                         model_turn_completed=model_turn_completed)
            link.receipt = True

    def refusal(result: Any) -> bool:
        if not (isinstance(result, dict) and result.get("failed")):
            return False
        return bool(quiet("refusal", result={k: result.get(k) for k in ("failed", "error_code", "error")}))

    vars(kanban_worker_exit).update(
        write_exit_status=exit_status, block_on_safeguard_refusal=refusal,
        block_on_rail_absent=lambda message: bool(quiet("absent", message=str(message or ""))))
    vars(turn_finalizer).update(
        _record_kanban_budget_exhausted=lambda _task, used, limit, _logger: quiet("budget", used=used, max=limit))


def pack_store(store: Path) -> str:
    """A snapshot of the per-run ``store`` as the stub imports it (``import_transcript``), packed for a JSON line."""
    from persistence_assembly import AdminUnsupported, open_store_admin
    admin = open_store_admin(store)
    with tempfile.TemporaryDirectory(prefix="transcript-", dir=store.parent) as tmp:
        copy = Path(tmp) / "state.db"           # one file: the live store keeps recent rows in its WAL
        if isinstance(admin, AdminUnsupported) or not admin.backup_to(copy):
            raise OSError("no snapshot of the store")
        return base64.b64encode(gzip.compress(copy.read_bytes())).decode()


def pack_turns(home: Path) -> dict[str, Optional[str]]:
    """The run's recorded turns (tokens and dollars per call), as the fields the board's host takes (``import_turns``):
    ``turns``, packed for a JSON line, None when the run has none; or ``turns_unread``, why they could not be read, so
    that the run still owes them. Never raises: what cannot be read must not keep the transcript here."""
    try:
        from plugins.blackbox.move import pack
        data = pack(home)
        return {"turns": None if data is None else base64.b64encode(gzip.compress(data)).decode()}
    except Exception as exc:  # health: allow BLE001 -- sent to the board's host, which has them fetched again
        return {"turns_unread": f"{type(exc).__name__}: {exc}"}


def send_transcript_home(link: Link, home: Path, **shown: Any) -> None:
    """Send a snapshot of the per-run store, and the run's turns, over ``link`` for the stub to import. Never raises: a
    store that was not imported stays on this host, and the dispatcher fetches it (``kanban_loop_transcript``).
    ``shown``: a helper's grant."""
    store = home / "state.db"
    if not store.exists():
        return
    try:
        why = "" if link.request("transcript", store=pack_store(store), **pack_turns(home), **shown) else "the stub refused it"
    except Exception as exc:
        why = f"{type(exc).__name__}: {exc}"
    if why:
        print(f"loop host: transcript not sent home ({why}); it stays at {store}", file=sys.stderr, flush=True)


def make_home(start: dict, runs: Path) -> Path:
    """The per-run home, mode 700, as ``<run dir>/profiles/<profile>`` so the profile keeps its name. The directory is
    named for the card plus a random tail, not for the run id, which the loop is not told."""
    runs.mkdir(parents=True, exist_ok=True)
    home = Path(tempfile.mkdtemp(prefix=f"{start['task']}-", dir=runs)) / "profiles" / start["profile"]
    home.mkdir(parents=True, mode=0o700)
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(start["home"])), mode="r:gz") as tar:
        tar.extractall(home, filter="data")
    slots = home.parents[1] / "config" / "model-slots.json"     # the run directory is this home's root
    slots.parent.mkdir()
    slots.write_text(json.dumps({"slots": start["slots"]}), encoding="utf-8")
    if start.get("meta"):       # which model is a flagship (``registry_tier``), and each model's window and price
        (slots.parent / "model-meta.json").write_text(json.dumps({"models": start["meta"]}), encoding="utf-8")
    for name, view in start.get("plugin_views", {}).items():    # the lane plugins' model lists (``PLUGIN_VIEWS``)
        (slots.parent / name).write_text(json.dumps(view), encoding="utf-8")
    if start["registry"]:       # none on the Studio: what this host declares itself (``pool-faces.json``) still counts
        (slots.parent / REGISTRY).write_text(start["registry"], encoding="utf-8")
    return home


def check_ready(start: dict) -> None:
    """Raise unless this tree is the named commit and its environment is whole; the stub reads that as a refusal."""
    from hermes_cli.kanban_loop_stub import runtime_commit
    if not start["commit"] or runtime_commit() != start["commit"]:
        raise SystemExit(f"loop host: this tree is {runtime_commit()}, not {start['commit']}")
    import aiohttp, anthropic, mcp, yaml  # noqa: E401,F401


def main() -> None:
    link = Spool(sys.argv[1])                   # the run's directory: this process leads its own session already
    start = link.read_start()
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    check_ready(start)
    protect_loop()      # before this process starts anything
    carry_fence()
    home = make_home(start, Path.home() / ".hermes-worker" / "runs")
    if start.get("helper"):     # a card-event helper: no card is its own
        from hermes_cli.kanban_helper_remote import run
        return run(link, start, home)
    os.environ.update(start["env"])
    # Set here, not sent: the marker only tells this process apart from its children. The grant is the stub's.
    os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_OWNER_PID=str(os.getpid()), HERMES_KANBAN_DB=NO_BOARD,
                      HERMES_KANBAN_EXIT_FILE="forwarded-to-the-stub",
                      HERMES_USAGE_REGISTRY=str(home.parents[1] / "config" / REGISTRY))
    from agent.redact_home_files import take_masks
    from hermes_constants import hermes_home_key
    take_masks(hermes_home_key(home), start.get("masks"), {name: start["env"][name] for name in start["secret_names"]})
    os.chdir(os.environ["HERMES_KANBAN_WORKSPACE"])
    link.watch()
    link.request("hello", home=str(home), transcript=str(home / "state.db"))
    sys.argv = ["hermes", *start["argv"]]
    ended: Optional[BaseException] = None
    try:
        from hermes_cli import main as cli
        from terminal_backends.local_env_policy import LOOP_SECRET_NAMES_ENV
        os.environ[LOOP_SECRET_NAMES_ENV] = " ".join(     # before the loop's first command
            [*start["secret_names"], "HERMES_USAGE_REGISTRY"])
        forward_board(link)
        cli.main()
    except BaseException as exc:
        ended = exc
        raise
    finally:
        send_transcript_home(link, home)
        if not link.receipt:
            from hermes_cli import kanban_worker_exit
            kanban_worker_exit.report_exit(ended)
