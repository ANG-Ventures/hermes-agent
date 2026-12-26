"""The kanban board and its dispatcher on another computer, by a planned move (FAST-4, t_5eb5b001).

    hermes kanban coordinator move --to <ssh destination> [--remote-cmd "hermes"]     away from this computer
    hermes kanban coordinator move --to here                                         back to this computer
    hermes kanban coordinator status

One file says where the board lives: ``<kanban home>/kanban/coordinator.json``. Absent, or ``state: here``, is the
behaviour before this module existed: the board is this computer's and nothing here runs. ``state: away`` names the
computer that has it; on this computer the dispatcher then starts nothing, every writable open of a board database
raises :class:`KanbanBoardAway`, and ``hermes kanban ...`` and the ``kanban_*`` tools run on the home over ssh
(:func:`kanban_entry`, :func:`tool_door`). ``state: moving`` is the minutes of the move: writers are refused and told
to try again.

The move, run on a computer that is one of its two ends (the other is reached by ssh):

1. copy while everything runs: an online backup of every ``kanban.db`` under the kanban home (the default board's and
   every named board's), then rsync of those copies, the attachment trees and the boards' own files;
2. stop: the old home's pointer goes to ``moving``, running cards are refused (or reclaimed with
   ``--release-running``), the databases are backed up again and rsync sends what changed since step 1;
3. the new home rewrites each attachment row from the old root to its own, opens a sample of them, and only then puts
   the databases in place and writes ``state: here``. A sample that does not open ends the move: the old home goes
   back to ``here`` and nothing on the new home changed;
4. the old home's pointer goes to ``away``; ``--start-cmd`` runs on the new home.

A dead old home is not handled here (no takeover, no witness): every step needs both ends.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import select
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

POINTER = "coordinator.json"
STAGING = "coordinator-move"
HERE, MOVING, AWAY = "here", "moving", "away"
SAMPLE = 20                # attachment rows opened per database before the new home takes the board
MOVING_EXIT = 75           # EX_TEMPFAIL: the board is between homes, the same call works in a minute
SSH = ("ssh", "-o", "BatchMode=yes")
STEP_S = 3600              # one step on one end: a backup of every database, or the checks before the board is taken
COPY_S = 6 * 3600          # one rsync pass; the first one carries every attachment
CALL_S = 600               # one forwarded `hermes kanban` or tool call
# Beside a kanban.db and part of its board: history moved out of it (sqlite), and the files its writers keep.
SIBLING_DBS = ("kanban-archive.db", "kanban-events-archive.db")
SIDECARS = ("kanban.db.linear-checkpoint.json", "kanban.db.mint-cap.jsonl")
# What a forwarded call carries from the caller's environment: who is calling, never which card it works.
FORWARDED_ENV = ("KANBAN_OPERATOR_TOKEN", "HERMES_SESSION_ID", "HERMES_PROFILE", "HERMES_SESSION_SOURCE",
                 "HERMES_TENANT", "HERMES_CRON_JOB_ID")
# Verbs that are one request and one answer about the board, with every input in argv, stdin or a carried file.
# Only these are sent to the board's home. Any other verb works on the files or processes of the computer it is typed
# on (a dispatcher, a workspace sweep, an export to a local path, a stream), so away from the board it is refused
# with the command to run there; a verb added later is refused until it is listed here.
FORWARDED_VERBS = frozenset({
    "create", "swarm", "list", "ls", "show", "locate", "pins", "assign", "set-model", "lane-model", "reclaim",
    "reassign", "diagnostics", "diag", "allocation", "placement-holds", "dispatch-pause", "dispatch-resume", "link",
    "unlink", "comment", "attach", "attachments", "attach-rm", "complete", "priority", "edit", "update", "block",
    "schedule", "unblock", "requeue", "reopen", "request-review", "request-changes", "sendback", "promote",
    "triage-resolve", "archive", "studio-override", "stats", "notify-subscribe", "notify-list", "notify-unsubscribe",
    "log", "runs", "heartbeat", "context", "assignees", "obligation", "home-lint"})
LOCAL_VERBS = frozenset({"clone", "base-check"})     # git on this computer; they read no board
CARRIED_MAX = 25 * 1024 * 1024                      # one --body-file or attached file sent with a forwarded call
# Under kanban/boards but not carried by rsync: the databases (copied by backup), and what is this computer's own.
NOT_COPIED = ("kanban*.db*", "workspaces/", "worktrees/", "logs/")

_own_move: ContextVar[bool] = ContextVar("kanban_coordinator_own_move", default=False)
_served = False            # this process answers a forwarded call: it never forwards again


def _run(argv: list, *, timeout: float, capture: bool = True, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=stdin, capture_output=capture, timeout=timeout, text=True, encoding="utf-8",
                          errors="replace", check=False)


class KanbanBoardAway(RuntimeError):
    """The board database on this computer is not the live one: it moved, or is moving."""


class MoveRefused(RuntimeError):
    """The move stopped before the new home took the board."""


@dataclass(frozen=True)
class Pointer:
    state: str = HERE
    home: str = ""          # host name of the computer that has the board
    ssh: str = ""           # how THIS computer reaches it; empty when it has no route
    remote_cmd: str = ""    # the hermes command there
    epoch: int = 0          # goes up by one with every move
    since: int = 0

    def line(self) -> str:
        where = self.home or "another computer"
        if self.state == MOVING:
            return f"the kanban board is moving to {where}; try again in a minute"
        return f"the kanban board is on {where} since epoch {self.epoch}" + (
            "" if self.ssh else "; this computer has no route to it (kanban/coordinator.json has no ssh)")


# -- the pointer ------------------------------------------------------------------------------------------------

def pointer_path(root: Path) -> Path:
    return Path(root) / "kanban" / POINTER


def read_pointer(root: Path) -> Pointer:
    """The pointer of the kanban home ``root``. A file that cannot be read as a pointer raises: guessing ``here``
    would make this computer a second writer."""
    try:
        doc = json.loads(pointer_path(root).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return Pointer()
    known = {k: doc[k] for k in Pointer.__dataclass_fields__ if k in doc}
    pointer = Pointer(**known)
    if pointer.state not in (HERE, MOVING, AWAY):
        raise ValueError(f"{pointer_path(root)}: state {pointer.state!r} is not here, moving or away")
    return pointer


def write_pointer(root: Path, pointer: Pointer) -> Pointer:
    path = pointer_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(asdict(pointer), indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return pointer


def _home() -> Path:
    from hermes_cli import kanban_db as kb
    return kb.kanban_home()


def away(root: Optional[Path] = None) -> Optional[Pointer]:
    """The pointer when the board is not this computer's (away or moving), else None."""
    pointer = read_pointer(root if root is not None else _home())
    return None if pointer.state == HERE else pointer


def refuse_if_away(db_path: Path) -> None:
    """Called by ``kanban_db_connect.connect`` before a writable open. The kanban home is read off the database's own
    path (``<root>/kanban.db``, ``<root>/kanban/boards/[_archived/]<slug>/kanban.db``), so a pinned or explicit path
    is judged by the home it lies in."""
    if _own_move.get():
        return
    parents = Path(db_path).parents
    for depth in (0, 3, 4):
        if depth < len(parents) and pointer_path(parents[depth]).is_file():
            pointer = read_pointer(parents[depth])
            if pointer.state != HERE:
                raise KanbanBoardAway(f"{pointer.line()}; {db_path} is not written here")
            return


def key_here(path: str) -> str:
    """A key path written for the board's previous home (``/Users/<name>/.ssh/<key>`` in fleet/kanban-pool.json): the
    same file under this user's home, when the written path does not exist on this computer and that one does."""
    if os.path.exists(path):
        return path
    here = re.sub(r"^/(?:Users|home)/[^/]+(?=/)", lambda _m: os.path.expanduser("~"), path)
    return here if os.path.exists(here) else path


# -- one end of a move ------------------------------------------------------------------------------------------

def board_dbs(root: Path) -> list[Path]:
    """Every board database of this kanban home: the default board's and each named or archived board's."""
    boards = root / "kanban" / "boards"
    found = [root / "kanban.db", *sorted(boards.glob("*/kanban.db")), *sorted(boards.glob("_archived/*/kanban.db"))]
    return [p for p in found if p.is_file() and p.stat().st_size]


def where(root: Path) -> dict:
    pointer = read_pointer(root)
    return {"root": str(root), "host": socket.gethostname(), "pointer": asdict(pointer)}


def _counts(db: Path) -> dict:
    with contextlib.closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)) as conn:
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("tasks", "task_attachments", "task_events")}


def _release_running(db: Path, release: bool) -> list[str]:
    """Running cards of one board: reclaimed (the worker is ended, the card goes back to its queue) or refused."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing(db) as conn:
        running = [r[0] for r in conn.execute("SELECT id FROM tasks WHERE status = 'running'")]
        if running and not release:
            raise MoveRefused(f"{len(running)} card(s) are running on {db} ({', '.join(running[:5])}); wait for them, "
                              "or pass --release-running to end their runs and put the cards back in their queue")
        kept = [t for t in running if not kb.reclaim_task(conn, t, reason="the board moves to another computer")]
        if kept:
            raise MoveRefused(f"not reclaimed, their workers are still alive: {', '.join(kept)}")
    return running


def pack(root: Path, *, final: bool, release_running: bool = False, to_home: str = "") -> dict:
    """Old home: a consistent copy of every board database under ``kanban/coordinator-move/out``. ``final`` first
    sets the pointer to ``moving`` and deals with running cards, so nothing is written after the copy."""
    from hermes_cli.kanban_transfer import _snapshot_db
    pointer = read_pointer(root)
    if pointer.state == AWAY:
        raise MoveRefused(f"nothing to pack: {pointer.line()}")
    out = root / "kanban" / STAGING / "out"
    released: list[str] = []
    token = _own_move.set(True)
    try:
        if final:
            write_pointer(root, Pointer(MOVING, to_home, "", "", pointer.epoch, int(time.time())))
            for db in board_dbs(root):
                released += _release_running(db, release_running)
        dbs, beside = {}, []
        for db in board_dbs(root):
            rel = db.relative_to(root)
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            siblings = [s for s in (db.with_name(n) for n in SIBLING_DBS) if s.is_file() and s.stat().st_size]
            for source in (db, *siblings):
                staged = out / source.relative_to(root)
                staged.unlink(missing_ok=True)
                _snapshot_db(source, staged)
            for side in (s for s in (db.with_name(n) for n in SIDECARS) if s.is_file()):
                shutil.copy2(side, out / side.relative_to(root))
                beside.append(str(side.relative_to(root)))
            beside += [str(s.relative_to(root)) for s in siblings]
            dbs[str(rel)] = _counts(out / rel)
    except BaseException:
        if final:
            write_pointer(root, pointer)
        raise
    finally:
        _own_move.reset(token)
    secret = root / "kanban" / "operator-token"
    if secret.is_file():
        shutil.copy2(secret, out / "operator-token")
    manifest = {"v": 1, "root": str(root), "host": socket.gethostname(), "epoch": pointer.epoch + 1,
                "packed_at": int(time.time()), "final": final, "dbs": dbs, "beside": beside, "released": released}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _reanchor(conn: sqlite3.Connection, old_root: str, new_root: str) -> tuple[int, int]:
    """Attachment rows under the old home's root now name the same file under this one: (moved, left alone)."""
    prefix = old_root.rstrip("/") + "/"
    moved = conn.execute(
        "UPDATE task_attachments SET stored_path = ? || substr(stored_path, ?) WHERE substr(stored_path, 1, ?) = ?",
        (new_root.rstrip("/") + "/", len(prefix) + 1, len(prefix), prefix)).rowcount
    total = conn.execute("SELECT COUNT(*) FROM task_attachments").fetchone()[0]
    return moved, total - moved


def _sample_opens(conn: sqlite3.Connection, new_root: str) -> tuple[int, list[str]]:
    """Open the newest and a random ``SAMPLE`` of the rows under this root: (opened, what did not open)."""
    rows = {r[0]: r for q in ("id DESC", "RANDOM()") for r in conn.execute(
        f"SELECT id, stored_path, size FROM task_attachments WHERE substr(stored_path, 1, ?) = ? ORDER BY {q} LIMIT ?",
        (len(new_root) + 1, new_root.rstrip("/") + "/", SAMPLE))}
    bad = []
    for att_id, stored, size in rows.values():
        try:
            with open(stored, "rb") as fh:
                got = os.fstat(fh.fileno()).st_size
                fh.read(1)
            if got != size:
                bad.append(f"attachment {att_id}: {stored} is {got} bytes, the row says {size}")
        except OSError as exc:
            bad.append(f"attachment {att_id}: {stored}: {exc.strerror}")
    return len(rows) - len(bad), bad


def unpack(root: Path) -> dict:
    """New home: check the copies under ``kanban/coordinator-move/in``, then take the board. Nothing of this home
    changes unless every database's counts match the old home's and its attachment sample opens."""
    inbox = root / "kanban" / STAGING / "in"
    manifest = json.loads((inbox / "manifest.json").read_text(encoding="utf-8-sig"))
    pointer = read_pointer(root)
    if not manifest.get("final"):
        raise MoveRefused("these copies were taken while the old home was still writing; nothing was changed")
    if manifest["epoch"] <= pointer.epoch and pointer_path(root).is_file():
        raise MoveRefused(f"these copies are of epoch {manifest['epoch']}, this home is at {pointer.epoch}")
    report, problems = {}, []
    for rel, counts in manifest["dbs"].items():
        staged = inbox / rel
        with contextlib.closing(sqlite3.connect(staged)) as conn:
            moved, outside = _reanchor(conn, manifest["root"], str(root))
            conn.commit()
            opened, bad = _sample_opens(conn, str(root))
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        got = _counts(staged)
        if got != counts:
            bad.append(f"{rel}: holds {got}, the old home packed {counts}")
        problems += bad
        report[rel] = {**got, "attachments_reanchored": moved, "attachments_outside_root": outside, "sample_opened": opened}
    if problems:
        raise MoveRefused("the new home did not take the board: " + "; ".join(problems[:10]))
    for rel in (*manifest["dbs"], *manifest.get("beside", ())):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        for side in ("-wal", "-shm"):       # of the copy this home held before: they belong to the file replaced
            target.with_name(target.name + side).unlink(missing_ok=True)
        os.replace(inbox / rel, target)
    if (inbox / "operator-token").is_file():
        os.replace(inbox / "operator-token", root / "kanban" / "operator-token")
    write_pointer(root, Pointer(HERE, socket.gethostname(), "", "", manifest["epoch"], int(time.time())))
    return {"epoch": manifest["epoch"], "from": manifest["host"], "dbs": report}


def late_writes(root: Path) -> list[str]:
    """Databases of this (old) home that changed after their final copy: a writer that held a connection open across
    the stop. What it wrote is not on the new home."""
    try:
        manifest = json.loads((root / "kanban" / STAGING / "out" / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    return [f"{rel}: has {_counts(root / rel)}, the copy took {counts}"
            for rel, counts in manifest["dbs"].items() if (root / rel).is_file() and _counts(root / rel) != counts]


def point(root: Path, *, state: str, home: str = "", ssh: str = "", remote_cmd: str = "", epoch: int = 0) -> dict:
    pointer = read_pointer(root)
    if epoch < pointer.epoch:
        raise MoveRefused(f"epoch {epoch} is older than this home's {pointer.epoch}")
    late = late_writes(root) if state == AWAY and pointer.state == MOVING else []
    return {**asdict(write_pointer(root, Pointer(state, home, ssh, remote_cmd, epoch, int(time.time())))),
            "late_writes": late}


# -- the move ---------------------------------------------------------------------------------------------------

class End:
    """One end of a move: this computer (``ssh`` empty) or one reached by ssh."""

    def __init__(self, ssh: str = "", remote_cmd: str = "hermes"):
        self.ssh, self.remote_cmd = ssh, remote_cmd

    def call(self, *argv: str) -> dict:
        if not self.ssh:
            return _answer(argparse.Namespace(coordinator_action=argv[0], **_flags(argv[1:])))
        cmd = f"{self.remote_cmd} kanban coordinator {shlex.join(argv)}"
        done = _run([*SSH, self.ssh, cmd], timeout=STEP_S)
        if done.returncode:
            raise MoveRefused(f"{self.ssh}: {argv[0]} failed (rc {done.returncode}): {done.stderr.strip()[-600:]}")
        return json.loads(done.stdout.strip().splitlines()[-1])

    def shell(self, command: str) -> None:
        argv = [*SSH, self.ssh, command] if self.ssh else ["/bin/sh", "-c", command]
        done = _run(argv, timeout=STEP_S)
        if done.returncode:
            raise MoveRefused(f"{self.ssh or 'here'}: `{command}` failed (rc {done.returncode}): {done.stderr.strip()[-300:]}")

    def at(self, path: str) -> str:
        return f"{self.ssh}:{path}" if self.ssh else path


def _flags(argv: tuple) -> dict:
    """``--to-home x --final`` as the namespace fields the local answer reads."""
    out: dict[str, Any] = {}
    items = list(argv)
    while items:
        name = items.pop(0).lstrip("-").replace("-", "_")
        out[name] = items.pop(0) if items and not items[0].startswith("--") else True
    return out


def _rsync(src: End, dst: End, src_dir: str, dst_dir: str, *, exclude: tuple = (), delete: bool = False) -> None:
    """``src_dir``'s content into ``dst_dir``. Attachments are never deleted on the far side: a file is written once,
    and a home that had the board before may hold files the other never saw."""
    src.shell(f"mkdir -p {shlex.quote(src_dir)}")
    dst.shell(f"mkdir -p {shlex.quote(dst_dir)}")
    argv = ["rsync", "-a", "-e", " ".join(SSH), *(f"--exclude={e}" for e in exclude), *(["--delete"] if delete else []),
            src.at(src_dir + "/"), dst.at(dst_dir + "/")]
    done = _run(argv, timeout=COPY_S)
    if done.returncode not in (0, 24):      # 24: a file vanished while it was read; the final pass runs with no writer
        raise MoveRefused(f"rsync of {src_dir} failed (rc {done.returncode}): {done.stderr.strip()[-600:]}")


def _copy(src: End, dst: End, src_root: str, dst_root: str) -> None:
    for rel, exclude in (("kanban/attachments", ()), ("kanban/boards", NOT_COPIED)):
        _rsync(src, dst, f"{src_root}/{rel}", f"{dst_root}/{rel}", exclude=exclude)
    _rsync(src, dst, f"{src_root}/kanban/{STAGING}/out", f"{dst_root}/kanban/{STAGING}/in", delete=True)


@dataclass(frozen=True)
class MovePlan:
    to: str                       # an ssh destination, or "here"
    remote_cmd: str = "hermes"
    reach: str = ""               # how the old home and --also hosts reach the new one; default: ``to`` on a push
    release_running: bool = False
    stop_cmd: str = ""            # run on the old home before the final copy
    start_cmd: str = ""           # run on the new home once it has the board
    also: tuple = ()              # other computers whose pointer is set to the new home


def move(plan: MovePlan, clock: Callable[[], float] = time.monotonic) -> dict:
    """Run the planned move from this computer; returns what was measured."""
    local = read_pointer(_home())
    if plan.to == HERE:
        if local.state != AWAY or not local.ssh:
            raise MoveRefused(f"`--to here` brings the board back, but this computer's pointer says: {local.state}")
        src, dst = End(local.ssh, local.remote_cmd), End()
    elif local.state == HERE:
        src, dst = End(), End(plan.to, plan.remote_cmd)
    else:
        raise MoveRefused(f"{local.line()}; run the move on that computer, or bring the board back first (--to here)")
    old, new = src.call("where"), dst.call("where")
    if old["pointer"]["state"] != HERE:
        raise MoveRefused(f"the old home {old['host']} does not have the board (its pointer says {old['pointer']['state']})")
    reach = plan.reach or (plan.to if plan.to != HERE else "")
    t0 = clock()
    src.call("pack")
    _copy(src, dst, old["root"], new["root"])
    t1 = clock()
    if plan.stop_cmd:
        src.shell(plan.stop_cmd)
    packed = src.call("pack", "--final", "--to-home", new["host"], *(["--release-running"] if plan.release_running else []))
    try:
        _copy(src, dst, old["root"], new["root"])
        taken = dst.call("unpack")
    except BaseException:
        src.call("point", "--state", HERE, "--epoch", str(old["pointer"]["epoch"]), "--home", old["host"])
        raise
    away_args = ("--state", AWAY, "--home", new["host"], "--epoch", str(taken["epoch"]),
                 *(("--ssh", reach, "--remote-cmd", plan.remote_cmd) if reach else ()))
    late = src.call("point", *away_args)["late_writes"]
    if plan.start_cmd:
        dst.shell(plan.start_cmd)
    t2 = clock()
    for host in plan.also:
        End(host, plan.remote_cmd).call("point", *away_args)
    return {"from": old["host"], "to": new["host"], "epoch": taken["epoch"], "copy_while_running_s": round(t1 - t0, 2),
            "board_away_s": round(t2 - t1, 2), "runs_released": packed["released"], "dbs": taken["dbs"],
            "repointed": list(plan.also), "written_on_the_old_home_after_the_copy": late}


# -- callers on a computer the board has left ---------------------------------------------------------------------

def _forwarded_env() -> dict:
    return {k: os.environ[k] for k in FORWARDED_ENV if os.environ.get(k)}


def _not_forwarded(pointer: Pointer, verb: str = "") -> str:
    """Why a call made here does not go to the board's home, or "" when it does."""
    from agent.delegation_context import is_delegated_child_context, is_delegated_child_process_context
    if pointer.state == MOVING or not pointer.ssh:
        return pointer.line()
    if verb and verb not in FORWARDED_VERBS:
        return (f"{pointer.line()}; `kanban {verb}` works on the files or processes of the computer it runs on and "
                f"is not sent there. On {pointer.home}: {pointer.remote_cmd} kanban {verb} ...")
    if _served:
        return f"{pointer.line()}; a forwarded call is not forwarded again"
    if is_delegated_child_context() or is_delegated_child_process_context():
        # The far side cannot see this context, and a child must not write a card through it.
        return f"{pointer.line()}; a delegate child's calls are not forwarded"
    return ""


def _piped_stdin() -> str:
    """What the caller piped in, base64; empty for a terminal or when nothing is waiting."""
    try:
        if sys.stdin is None or sys.stdin.isatty() or not select.select([sys.stdin], [], [], 0)[0]:
            return ""
        return base64.b64encode(sys.stdin.buffer.read()).decode()
    except (OSError, ValueError):
        return ""


def _send(pointer: Pointer, verb: str, payload: dict, *, capture: bool) -> subprocess.CompletedProcess:
    return _run([*SSH, pointer.ssh, f"{pointer.remote_cmd} kanban coordinator {verb}"], timeout=CALL_S,
                capture=capture, stdin=json.dumps(payload) + "\n")


def _carried(args: argparse.Namespace) -> list[dict]:
    """The files of this computer a forwarded verb names: ``--body-file`` and ``attach``'s path."""
    named = [getattr(args, "body_file", None), getattr(args, "path", None) if args.kanban_action == "attach" else None]
    files = []
    for token in (t for t in named if t and t != "-"):
        path = Path(token).expanduser()
        if path.stat().st_size > CARRIED_MAX:
            raise MoveRefused(f"{token} is over {CARRIED_MAX} bytes; it is not sent to the board's home")
        files.append({"token": token, "name": path.name, "b64": base64.b64encode(path.read_bytes()).decode()})
    return files


def kanban_entry(args: argparse.Namespace) -> int:
    """``hermes kanban``: the coordinator's own verbs here, a board verb where the board is."""
    action = getattr(args, "kanban_action", None)
    if action == "coordinator":
        return run(args)
    pointer = away()
    if pointer is None or not action or action in LOCAL_VERBS:
        from hermes_cli.kanban import kanban_command
        return kanban_command(args)
    refusal = _not_forwarded(pointer, action)
    try:
        files = [] if refusal else _carried(args)
    except (OSError, MoveRefused) as exc:
        refusal = f"{action}: {exc}"
    if refusal:
        print(f"kanban: {refusal}", file=sys.stderr)
        return MOVING_EXIT if pointer.state == MOVING else 1
    argv = sys.argv[sys.argv.index("kanban") + 1:] if "kanban" in sys.argv else []
    payload = {"argv": argv, "env": _forwarded_env(), "stdin": _piped_stdin(), "files": files}
    return _send(pointer, "serve", payload, capture=False).returncode


def tool_door(name: str, handler: Callable[..., str]) -> Callable[..., str]:
    """A ``kanban_*`` tool handler that answers from the board's home when the board is not here."""
    def door(args: dict, **kw: Any) -> str:
        try:
            pointer = None if _served else away()
        except (OSError, ValueError, RuntimeError):
            pointer = None      # no kanban home to read a pointer from (an isolated test, a refused root): as before
        if pointer is None:
            return handler(args, **kw)
        from tools.registry import tool_error
        refusal = _not_forwarded(pointer)
        if refusal:
            return tool_error(f"{name}: {refusal}")
        if name == "kanban_attach" and str(args.get("path") or "").strip():
            try:        # the path is a file of THIS computer: its bytes go, checked there against their digest
                args = _attach_as_bytes(args)
            except (OSError, MoveRefused) as exc:
                return tool_error(f"kanban_attach: cannot read path: {exc}; nothing stored")
        from gateway.session_context import resolve_current_session_id
        env = {**_forwarded_env(), "HERMES_SESSION_ID": resolve_current_session_id() or ""}
        done = _send(pointer, "serve-tool", {"name": name, "args": args, "task_id": kw.get("task_id"), "env": env},
                     capture=True)
        if done.returncode:
            return tool_error(f"{name}: the board's home {pointer.home} did not answer (rc {done.returncode}): "
                              f"{done.stderr.strip()[-300:]}")
        return done.stdout.strip().splitlines()[-1] if done.stdout.strip() else tool_error(f"{name}: empty answer")
    return door


def _attach_as_bytes(args: dict) -> dict:
    path = Path(str(args["path"])).expanduser()
    if path.stat().st_size > CARRIED_MAX:
        raise MoveRefused(f"{path} is over {CARRIED_MAX} bytes")
    data = path.read_bytes()
    rest = {k: v for k, v in args.items() if k != "path"}
    return {**rest, "filename": args.get("filename") or path.name, "content_base64": base64.b64encode(data).decode(),
            "expected_sha256": hashlib.sha256(data).hexdigest()}


def _serve(payload: dict) -> int:
    """On the board's home: run one forwarded ``hermes kanban`` call as the caller made it."""
    os.environ.update(payload.get("env") or {})
    with tempfile.TemporaryDirectory(prefix="kanban-forwarded-") as tmp:
        argv = list(payload["argv"])
        for n, sent in enumerate(payload.get("files") or ()):
            landed = Path(tmp) / str(n) / Path(sent["name"]).name      # its own name: `attach` stores the basename
            landed.parent.mkdir()
            landed.write_bytes(base64.b64decode(sent["b64"]))
            argv = [str(landed) if a == sent["token"] else
                    a[:a.index("=") + 1] + str(landed) if a.startswith("--") and a.endswith("=" + sent["token"]) else a
                    for a in argv]
        return _serve_argv(argv, payload)


def _serve_argv(argv: list, payload: dict) -> int:
    with tempfile.TemporaryFile() as piped:     # the caller's stdin, as this process's
        piped.write(base64.b64decode(payload.get("stdin") or ""))
        piped.seek(0)
        os.dup2(piped.fileno(), 0)
    sys.argv = ["hermes", "kanban", *argv]
    from hermes_cli import main as cli
    return int(cli.main() or 0)


def _serve_tool(payload: dict) -> int:
    """On the board's home: run one forwarded ``kanban_*`` tool call and print its answer as the last line."""
    os.environ.update(payload.get("env") or {})
    import tools.kanban_tools  # registers the toolset
    from tools.registry import registry, tool_error
    entry = registry.get_entry(str(payload["name"]))
    kw = {"task_id": payload["task_id"]} if payload.get("task_id") else {}
    with contextlib.redirect_stdout(sys.stderr):
        if entry is None or entry.toolset != "kanban":
            answer = tool_error(f"{payload['name']} is not a board tool")
        else:
            answer = entry.handler(dict(payload["args"]), **kw)
    print(answer)
    return 0


# -- the verbs ----------------------------------------------------------------------------------------------------

def _answer(args: argparse.Namespace) -> dict:
    root, action = _home(), args.coordinator_action
    if action in ("where", "status"):
        return where(root)
    if action == "pack":
        return pack(root, final=bool(getattr(args, "final", False)),
                    release_running=bool(getattr(args, "release_running", False)), to_home=getattr(args, "to_home", "") or "")
    if action == "unpack":
        return unpack(root)
    if action == "point":
        return point(root, state=args.state, home=getattr(args, "home", "") or "", ssh=getattr(args, "ssh", "") or "",
                     remote_cmd=getattr(args, "remote_cmd", "") or "", epoch=int(getattr(args, "epoch", 0) or 0))
    return move(MovePlan(to=args.to, remote_cmd=args.remote_cmd, reach=args.reach or "",
                         release_running=args.release_running, stop_cmd=args.stop_cmd or "",
                         start_cmd=args.start_cmd or "", also=tuple(args.also or ())))


def run(args: argparse.Namespace) -> int:
    global _served
    action = getattr(args, "coordinator_action", None) or "status"
    args.coordinator_action = action
    if action in ("serve", "serve-tool"):
        _served = True
        payload = json.loads(sys.stdin.readline())
        return (_serve if action == "serve" else _serve_tool)(payload)
    try:
        print(json.dumps(_answer(args), indent=2 if action in ("status", "move") else None))
    except (MoveRefused, KanbanBoardAway, OSError, sqlite3.Error, ValueError) as exc:
        print(f"kanban coordinator {action}: {exc}", file=sys.stderr)
        return 1
    return 0
