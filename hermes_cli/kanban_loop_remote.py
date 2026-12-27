"""Pool-host side of a worker whose agent loop runs on its card's host (``hermes_cli.kanban_loop_stub`` starts it).

stdin and stdout are the connection to the stub, one JSON line per message; the loop's own output goes to stderr, which
ssh carries into the card's run log. The first line holds the commit, the per-run home and the environment. After
that the loop asks and the stub answers, one request at a time. A board write either went down this live connection or
the run is over: nothing is buffered or sent twice. When the input closes, this process group ends.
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
REGISTRY = "usage-registry.json"
NO_BOARD = "/dev/null/no-board-on-a-pool-host"     # a board open fails here and creates nothing
CODE_REMOVED = "code_generation_removed"     # failure reason of a failed exit whose own source tree is gone


class LinkClosed(Exception):
    """The connection is gone (or busy past the caller's wait): the request was not answered."""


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


def end_process_group() -> None:
    os.killpg(0, signal.SIGTERM)  # windows-footgun: ok — pool hosts are POSIX; this process leads the group
    time.sleep(END_GRACE_SECONDS)
    os.killpg(0, signal.SIGKILL)  # windows-footgun: ok — as above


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


def send_transcript_home(link: Link, home: Path) -> None:
    """Send a snapshot of the per-run store over ``link`` for the stub to import. Never raises: a store that was not
    imported stays on this host, at the path in the card's ``loop_host_started`` event."""
    store = home / "state.db"
    if not store.exists():
        return
    try:
        from persistence_assembly import AdminUnsupported, open_store_admin
        admin = open_store_admin(store)
        with tempfile.TemporaryDirectory(prefix="transcript-", dir=home) as tmp:
            copy = Path(tmp) / "state.db"           # one file: the live store keeps recent rows in its WAL
            if isinstance(admin, AdminUnsupported) or not admin.backup_to(copy):
                raise OSError("no snapshot of the store")
            packed = base64.b64encode(gzip.compress(copy.read_bytes())).decode()
        why = "" if link.request("transcript", store=packed) else "the stub refused it"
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
    link = Link(os.dup(0), os.dup(1))       # dup'd descriptors are not inherited by children
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    os.dup2(2, 1)
    with contextlib.suppress(PermissionError):
        # detached-spawn: ok — no child: this process leads the group it ends itself when its connection closes
        os.setsid()  # windows-footgun: ok — pool hosts are POSIX
    start = link.read_start()
    check_ready(start)
    protect_loop()      # before this process starts anything
    home = make_home(start, Path.home() / ".hermes-worker" / "runs")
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
