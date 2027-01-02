"""The kanban board and its dispatcher on another computer, by a planned move (FAST-4, t_5eb5b001).

    hermes kanban coordinator move --to <ssh destination> [--remote-cmd "hermes"]     away from this computer
    hermes kanban coordinator move --to here                                         back to this computer
    hermes kanban coordinator status
    hermes kanban coordinator recover                                                ends a move that stopped half way

One file says where the board lives: ``<kanban home>/kanban/coordinator.json``. Absent, or ``state: here``, is the
behaviour before this module existed: the board is this computer's and nothing here runs. ``state: away`` names the
computer that has it; on this computer the dispatcher then starts nothing, every writable open of a board database
raises :class:`KanbanBoardAway`, and ``hermes kanban ...`` and the ``kanban_*`` tools run on the home over ssh
(:func:`kanban_entry`, :func:`tool_door`). ``state: moving`` is the minutes of the move: writers are refused and told
to try again. The readers that work inside a long-lived process ask the home too (:func:`at_home`, ``READERS``):
``/kanban`` typed in a chat (:func:`run_slash`), the gateway's notifier and the dashboard's board routes
(:func:`board_route_class`, :func:`board_events`, :func:`board_live`).

The move, run on a computer that is one of its two ends (the other is reached by ssh):

0. a new home (or an ``--also`` computer) that has cards of its own is refused before anything is copied: only a home
   without cards, or one the board has left, is written over. So is a new home that is not fit (:func:`fit`): a
   SQLite with the WAL-reset bug or one that opens a new board outside WAL, another runtime commit, a pool host's
   worker key missing, no pool host that answers it, or no pool at all on a computer that is not the board's first;
1. copy while everything runs: an online backup of every ``kanban.db`` under the kanban home (the default board's and
   every named board's), then rsync of those copies, the attachment trees and the boards' own files. The first copy
   reserves the old home for this move (``coordinator-move/reserved``), so a second move is refused;
2. stop: the old home's pointer goes to ``moving``, running cards are refused (or reclaimed with
   ``--release-running``), the databases are backed up again and rsync sends what changed since step 1;
3. the new home rewrites each attachment row from the old root to its own, opens a sample of them, and only then puts
   the databases in place and writes ``state: here``. What it held before goes to ``coordinator-move/replaced``. A
   sample that does not open ends the move and the old home goes back to ``here``. When the answer is lost, the new
   home is asked again (``settle``); if it cannot be reached the old home stays ``moving``, never a second writer;
4. the old home's pointer goes to ``away``; ``--start-cmd`` runs on the new home.

A move that stops (its process is killed, an end does not answer) leaves the old home closed, never two homes:
the old home keeps a record of the move it gave its board to (``coordinator-move/move.json``) and is ``here``
again only on the new home's own answer that it did not take it. :func:`recover` asks that and points the old home
either way; ``status`` names the move and says whether its process still runs. What a move brings besides the board
(``kanban_home_files``) waits in the new home's staging directory until the board is taken, so a refused move
changes nothing there.

A dead old home is not handled here (no takeover, no witness): every step needs both ends.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import errno
import itertools
import json
import math
import os
import random
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from functools import partial, wraps
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator, Optional

from agent import execution
from hermes_cli import kanban_identity
from hermes_cli import kanban_move_guard as guard
from hermes_cli import kanban_move_steps as steps
from hermes_cli import kanban_verb_input as kvi
from hermes_cli.kanban_move_steps import End, MoveRefused, MoveUnsettled, _ask, _asking, _copy, _reopen, _rsync, _tell

POINTER = "coordinator.json"
STAGING = "coordinator-move"
HERE, MOVING, AWAY = "here", "moving", "away"
SAMPLE = 20                # attachment rows opened per database before the new home takes the board
MOVING_EXIT = 75           # EX_TEMPFAIL: the board is between homes, the same call works in a minute
SSH = ("ssh", "-o", "BatchMode=yes")
WAITS = ".dispatcher.waits"  # <root>/kanban/: touched by this computer's dispatcher while it runs and the board is away
START_WAIT_S = 300         # `move --start-first` waits this long for the new home's dispatcher to run
CALL_S = 600               # one forwarded `hermes kanban` or tool call
NOTIFY_S = 120             # one question of a gateway's notifier tick: a home that hangs is a home that is silent
FEED_S = 90                # one send of the files the home's dispatcher reads: a connection that hangs ends well inside
#                            kanban_home_files.STALE_S, and the next tick sends again
READER_S = {"home-files": FEED_S}
RECORD = "move.json"       # <root>/kanban/coordinator-move/: the move this home gives its board to, until the board is back
MOVER = "mover.json"       # there too, on the computer a move is typed on, until that move is concluded
BEFORE = "before.json"     # in-<token>/ on the new home: its pointer before it began to take the board
RECOVER = "hermes kanban coordinator recover"
# Beside a kanban.db and part of its board: history moved out of it (sqlite), and the files its writers keep.
SIBLING_DBS = ("kanban-archive.db", "kanban-events-archive.db")
SIDECARS = ("kanban.db.linear-checkpoint.json", "kanban.db.mint-cap.jsonl")
# What a forwarded call carries from the caller's environment: who is calling, never which card it works.
FORWARDED_ENV = ("KANBAN_OPERATOR_TOKEN", "HERMES_SESSION_ID", "HERMES_PROFILE", "HERMES_SESSION_SOURCE",
                 "HERMES_TENANT", "HERMES_CRON_JOB_ID", "HERMES_KANBAN_WEB_CHAT")
# The chat a call is made from (what ``tools.kanban_tools._resolve_notify_target`` reads): a card created through
# the board's home subscribes that chat, as it does with the board here. Bound per turn in a gateway, so read
# through the session context, not this process's environment.
CHAT_ENV = tuple("HERMES_SESSION_" + name for name in (
    "PLATFORM", "CHAT_ID", "CHAT_TYPE", "THREAD_ID", "USER_ID", "USER_ID_ALT", "SCOPE_ID", "PARENT_CHAT_ID",
    "MESSAGE_ID", "PROFILE", "KEY"))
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
AT_PATH_FLAGS = {"--json": "json_input", "--coverage": "coverage"}     # flag -> argparse dest; the value may be @PATH
# rsync rules under kanban/boards, each anchored to a board's own directory: an attachment may have any name.
_BOARD_DIRS = ("/*", "/_archived/*")
# The boards' own files: not the databases (copied by backup), the attachments, or what is this computer's own.
BOARD_FILES = tuple(f"--exclude={b}/{n}" for b in _BOARD_DIRS
                    for n in ("kanban*.db*", "attachments/", "workspaces/", "worktrees/", "logs/"))
BOARD_ATTACHMENTS = (*(f"--include={b}/{n}" for b in _BOARD_DIRS for n in ("", "attachments/", "attachments/**")),
                     "--exclude=*")
# Tools that change nothing; the CLI's own list is kanban_read.READ_ACTIONS.
READ_TOOLS = frozenset({"kanban_show", "kanban_list", "kanban_attachments", "kanban_attachment_read"})
# What a reader inside a long-lived process (gateway, dashboard) asks the board's home: name -> "module:function".
# The function runs on the home with the caller's keyword arguments and returns something JSON can carry.
READERS = {
    "slash": "hermes_cli.kanban_slash_surface:forwarded_slash",
    "slash-created": "hermes_cli.kanban_slash_surface:forwarded_slash_created",
    "subscribe": "hermes_cli.kanban_db_notify:subscribe_chat",
    "notify-pending": "gateway.kanban_watchers_notifier:home_pending",
    "notify-claim": "gateway.kanban_watchers_notifier:home_claim",
    "gateway-wakes": "hermes_cli.kanban_wakes:gateway_op",
    "helper": "hermes_cli.kanban_helper_record:home_op",
    "notify-sub-op": "gateway.kanban_watchers_notifier:sub_op",
    "notify-facts": "gateway.kanban_watchers_notifier:home_facts",
    "notify-receipt": "gateway.kanban_notify_suppress:home_record_suppressed",
    "notify-owner-scan": "gateway.kanban_owner_wake:home_scan",
    "notify-wake-drop-reason": "gateway.kanban_wake_defer:home_drop_reason",
    "plugin-request": "hermes_cli.kanban_coordinator:_plugin_request",
    "events": "hermes_cli.kanban_coordinator:board_events",
    "board-live": "hermes_cli.kanban_coordinator:board_live",
    "home-files": "hermes_cli.kanban_home_files:taken",
}

_own_move: ContextVar[bool] = ContextVar("kanban_coordinator_own_move", default=False)
_served = False            # this process answers a forwarded call: it never forwards again
vouched_sessions: frozenset = frozenset()      # sessions of the caller's computer, checked in its own state.db


def _run(argv: list, *, timeout: float, capture: bool = True, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=stdin, capture_output=capture, timeout=timeout, text=True, encoding="utf-8",
                          errors="replace", check=False)


class KanbanBoardAway(RuntimeError):
    """The board database on this computer is not the live one: it moved, or is moving."""


class HomeUnanswered(KanbanBoardAway):
    """The board's home was asked and gave no answer within the time limit: it may have run the call."""


@dataclass(frozen=True)
class Pointer:
    state: str = HERE
    home: str = ""          # host name of the computer that has the board
    ssh: str = ""           # how THIS computer reaches it; empty when it has no route
    remote_cmd: str = ""    # the hermes command there
    epoch: int = 0          # goes up by one with every move
    since: int = 0
    move: str = ""          # the move that wrote this on the new home; ``moving`` with it: half in place there
    origin: str = ""        # host name of the computer the board was on before its first move (the Studio)

    def line(self) -> str:
        where = self.home or "another computer"
        if self.state == MOVING:
            return f"the kanban board is moving to {where}; try again in a minute"
        return f"the kanban board is on {where} since epoch {self.epoch}" + (
            "" if self.ssh else "; this computer has no route to it (kanban/coordinator.json has no ssh)")


# -- the pointer ------------------------------------------------------------------------------------------------

def pointer_path(root: Path) -> Path:
    return Path(root) / "kanban" / POINTER


def _written_pointer(root: Path) -> Optional[Pointer]:
    """The pointer file of the kanban home ``root`` as written, or None when there is none."""
    try:
        doc = json.loads(pointer_path(root).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    state = doc.get("state") if isinstance(doc, dict) else None
    if state not in (HERE, MOVING, AWAY):
        raise ValueError(f"{pointer_path(root)}: state {state!r} is not here, moving or away")
    pointer = Pointer(**{k: doc[k] for k in Pointer.__dataclass_fields__ if k in doc})
    return pointer


def _pointer_file(root: Path) -> Pointer:
    """The pointer as the file says it, for the move's own steps and ``status`` (:func:`read_pointer` for the rest)."""
    return _written_pointer(root) or Pointer()


def read_pointer(root: Path) -> Pointer:
    """The pointer of the kanban home ``root``. A file that cannot be read as a pointer raises: guessing ``here``
    would make this computer a second writer. So does a pointer that says ``here`` on a home that gave its board
    to another computer and was not told that the other did not take it (:func:`_gave`): the board may live there
    at a newer epoch, and this home neither dispatches nor writes until ``coordinator recover`` has asked."""
    pointer = _written_pointer(root)
    if pointer is not None and pointer.state == MOVING:
        pointer = guard.reopen(root, pointer)
    if pointer is None or pointer.state == HERE:        # no file reads as here: so a removed one is fenced too
        why = _gave(root)
        if why:
            raise ValueError(f"{pointer_path(root)} says here, but {why}")
    return pointer or Pointer()


def _read_json(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def _record(root: Path) -> dict:
    """The move this home gives (or gave) its board to: ``token``, ``to`` (the new home's host name), ``to_root`` (its
    kanban root there: one computer can hold several), ``ssh`` and
    ``remote_cmd`` (how this home reaches it), ``epoch`` (the board's there), ``back`` (this home's own), ``origin``,
    ``first`` (this is the board's first home), ``mover`` (the process the move was typed in), ``final`` (this home
    closed and its copies went out), ``asked`` (the new home is being asked to take them) and ``taken`` (it said that
    it has the board). Written by :func:`pack`, removed when the move is pointed back and when the board comes back
    (:func:`_unpack`)."""
    return _read_json(Path(root) / "kanban" / STAGING / RECORD)


def _write_record(root: Path, record: dict) -> None:
    steps.write_on_disk(Path(root) / "kanban" / STAGING / RECORD, json.dumps(record, indent=2) + "\n")


def _gave(root: Path) -> str:
    """Why a pointer that says ``here`` is not believed on this home, or ""."""
    record = _record(root)
    if not record.get("final"):
        return ""
    return (f"this computer gave the board to {record.get('to') or 'another computer'} in move {record.get('token')} "
            f"(epoch {record.get('epoch')}) and " + ("that computer took it" if record.get("taken") else
            "was not told that it was not taken") + f"; run `{RECOVER}`, never a second home")


def _me() -> dict:
    from gateway.status import get_process_start_time
    return {"host": socket.gethostname(), "pid": os.getpid(), "started": get_process_start_time(os.getpid())}


def _runs(mover: dict) -> Optional[bool]:
    """Whether the process a move was typed in still runs; None when that was on another computer."""
    if not mover.get("pid") or mover.get("host") != socket.gethostname():
        return None
    from gateway.status import get_process_start_time
    started = get_process_start_time(int(mover["pid"]))
    return started is not None and started == mover.get("started")


def write_pointer(root: Path, pointer: Pointer) -> Pointer:
    steps.write_on_disk(pointer_path(root), json.dumps(asdict(pointer), indent=2) + "\n")
    return pointer


def _home() -> Path:
    from hermes_cli import kanban_db as kb
    return kb.kanban_home()


def away(root: Optional[Path] = None) -> Optional[Pointer]:
    """The pointer when the board is not this computer's (away or moving), else None."""
    pointer = read_pointer(root if root is not None else _home())
    return None if pointer.state == HERE else pointer


def guest_home(root: Optional[Path] = None) -> str:
    """Why the dispatcher on this computer starts no card on the computer itself, or "" when it may: the board is
    here by a move and was first another computer's (the Studio). A card routed to the dispatcher's own computer
    names the Studio's files, accounts or devices; here it waits, and pool hosts take the rest."""
    root = root if root is not None else _home()
    pointer = read_pointer(root)
    if pointer.state != HERE or not pointer.origin or same_host(pointer.origin, socket.gethostname(), root):
        return ""
    return f"the board's home is {socket.gethostname()}, not {pointer.origin}"


def _registry_ids(root: Optional[Path]) -> dict:
    """``{name: registry id}`` for the host names the fleet's host registry holds, exactly as it holds them."""
    from hermes_cli import kanban_worker_pool as kwp
    return kwp.pin_aliases((root if root is not None else _home()) / "fleet", first_labels=False)


def same_host(one: str, other: str, root: Optional[Path] = None) -> bool:
    """Whether two host names are one computer. Two names the fleet's host registry holds (pool ids, ssh aliases,
    host labels, declared aliases, each exactly as written there) are compared by its id. Any other name is the same
    host as its exact self and nothing else: no name is known by its first label, because two computers may share
    one (``node.prod.example``, a guest that calls itself ``node``), and a card that names the first home's files
    must not start on the other. So a computer whose name changes with its network (``My-Mac.local``,
    ``My-Mac.lan``) is known again only when the registry lists both; otherwise it is a guest and its cards
    wait."""
    names = [str(name).strip().lower() for name in (one, other)]
    if names[0] == names[1]:
        return bool(names[0])
    ids = [_registry_ids(root).get(name, "") for name in names]
    return all(ids) and ids[0] == ids[1]


def own_pool_host(root: Optional[Path] = None) -> str:
    """The id of the pool host that is this computer, or "": this host name as the fleet's host registry holds it
    (:func:`same_host`). On a home the board moved to that entry is no destination for a loop, and no worker the
    move can count on: a loop placed on it runs here."""
    from hermes_cli import kanban_worker_pool as kwp
    canon = _registry_ids(root).get(socket.gethostname().strip().lower(), "")
    return "" if canon == kwp.PIN_STUDIO else canon


def fed(path: Path) -> Path:
    """``path``, a pool file under a kanban home's ``fleet/``, when that home's dispatcher may place cards by it. On
    a home the board moved to, OSError while the first home has not just confirmed the files it reads
    (``kanban_home_files.fault``): the pool then reads as refused and says why."""
    from hermes_cli import kanban_home_files
    why = kanban_home_files.fault(Path(path).parent.parent)
    if why:
        raise OSError(why)
    return path


def refuse_if_away(db_path: Path) -> None:
    """Called by ``kanban_db_connect.connect`` before a writable open. The kanban home is read off the database's own
    path (``<root>/kanban.db``, ``<root>/kanban/boards/[_archived/]<slug>/kanban.db``), so a pinned or explicit path
    is judged by the home it lies in."""
    if _own_move.get():
        return
    # The path as named (board storage may be a symlink out of the home) and as resolved (a link or a relative path in).
    for parents in (Path(os.path.abspath(db_path)).parents, Path(db_path).resolve().parents):
        for depth in (0, 3, 4):
            if depth < len(parents) and (pointer_path(parents[depth]).is_file()
                                         or (parents[depth] / "kanban" / STAGING / RECORD).is_file()):
                pointer = read_pointer(parents[depth])
                if pointer.state != HERE:
                    raise KanbanBoardAway(f"{pointer.line()}; {db_path} is not written here")
                break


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


def _counts(db: Path) -> dict:
    from hermes_cli.sqlite_safe_read import connect_tracked
    # Not mode=ro: a closed WAL database without its -shm (an archived board) cannot be opened that way.
    with contextlib.closing(connect_tracked(db)) as conn:
        conn.execute("PRAGMA query_only = ON")
        return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("tasks", "task_attachments", "task_events")}


def own_boards(root: Path, pointer: Optional[Pointer] = None) -> list[str]:
    """The boards a copy would destroy here: with cards or archived history, unreadable, or named. Empty when the board
    has left this home (what it holds is an old copy) or a move to it stopped half way."""
    pointer = pointer or _pointer_file(root)
    if pointer.state == AWAY or (pointer.state == MOVING and pointer.move):
        return []
    held = []
    for db in board_dbs(root):
        try:
            cards = _counts(db)["tasks"]
        except sqlite3.Error as exc:
            held.append(f"{db.relative_to(root)} ({exc})")
            continue
        if cards or db.parent != root or any(db.with_name(n).is_file() for n in SIBLING_DBS):
            held.append(f"{db.relative_to(root)} ({cards} cards)")
    boards, with_db = root / "kanban" / "boards", {db.parent for db in board_dbs(root)}
    for folder in (root, *boards.glob("*"), *boards.glob("_archived/*")):       # history whose board database is gone
        held += [f"{(folder / n).relative_to(root)} (history without a board)" for n in SIBLING_DBS
                 if folder not in with_db and (folder / n).is_file() and (folder / n).stat().st_size]
    return held


def _move_report(root: Path) -> dict:
    """For ``status``: the move that is under way or stopped on this computer, whether the process it was typed
    in still runs, and the one command that concludes it when it does not."""
    record, mover = _record(root), _read_json(root / "kanban" / STAGING / MOVER)
    if not mover and (not record or record.get("taken")):
        return {}
    who = mover.get("mover") or record.get("mover") or {}
    runs = _runs(who)
    out = {"token": mover.get("token") or record.get("token"), "to": mover.get("to") or record.get("to"),
           "typed_on": who.get("host"), "pid": who.get("pid"), "mover_runs": runs}
    if runs is False:
        out["recover"] = f"the move's own process is dead: run `{RECOVER}` on this computer"
    elif runs is None:
        out["recover"] = (f"`hermes kanban coordinator status` on {who.get('host') or 'the computer the move was typed on'} "
                          f"says whether the move still runs; when it is dead, run `{RECOVER}` there, or here")
    return {"move": out}


def status(root: Path) -> dict:
    from hermes_cli import kanban_home_files
    pointer = guard.reopen(root, _pointer_file(root))
    try:        # seconds since this computer's dispatcher last said that it runs and waits for the board; None: it does not
        waits: Optional[float] = round(time.time() - (root / "kanban" / WAITS).stat().st_mtime, 1)
    except OSError:
        waits = None
    # resolved: two logins of one computer may both name their home `board`, and `recover` tells homes apart by it
    return {"root": str(Path(root).resolve()), "host": socket.gethostname(), "pointer": asdict(pointer),
            "own_boards": own_boards(root),
            "late_writes": late_writes(root) if pointer.state == AWAY else [],
            "home_files": kanban_home_files.report(root, pointer, bool(_record(root).get("first"))),
            "dispatcher_waits_s": waits,
            **({"stale": _gave(root)} if pointer.state == HERE and _gave(root) else {}),
            **({"gave": _record(root)} if _record(root) else {}), **_move_report(root)}


@contextlib.contextmanager
def _fleet_as_sent(root: Path, token: str) -> Iterator[Path]:
    """``<root>/fleet`` as the pool will read it once the files the move ``token`` staged here are in place
    (``kanban_home_files.stage``): a view with the staged roles, their state and the staged profiles' ``config.yaml``, links to
    everything else. Without staged files, the directory itself. Nothing under ``root`` is written but the view."""
    from hermes_cli import kanban_home_files as khf
    from hermes_cli.kanban_worker_pool import ROLES_FILE
    sent = khf.staged(root, token)
    if sent is None:
        yield root / "fleet"
        return
    with tempfile.TemporaryDirectory(dir=root / "kanban" / STAGING, prefix="view-") as tmp:
        fleet, profiles, unit = Path(tmp) / "fleet", Path(tmp) / "profiles", f"fleet/{ROLES_FILE}"
        fleet.mkdir()
        profiles.mkdir()
        for held in (root / "fleet").glob("*"):
            if held.name != ROLES_FILE or unit not in sent["digests"]:
                (fleet / held.name).symlink_to(held)
        if unit in sent["content"]:
            (fleet / ROLES_FILE).write_bytes(base64.b64decode(sent["content"][unit]["b64"]))
        state = Path(tmp) / khf.ROLES_STATE         # read beside fleet/; a drained host must not read as active here
        state.parent.mkdir()
        if khf.ROLES_STATE in sent["content"]:
            state.write_bytes(base64.b64decode(sent["content"][khf.ROLES_STATE]["b64"]))
        elif khf.ROLES_STATE not in sent["digests"] and (root / khf.ROLES_STATE).exists():
            state.symlink_to(root / khf.ROLES_STATE)
        for held in (root / "profiles").glob("*"):
            if not khf.retired(held):       # sent again: its settings are the staged ones
                (profiles / held.name).symlink_to(held)
        for name, content in sent["content"].items():
            if name.startswith("profile:") and "config.yaml" in content.get("texts", {}):
                home = profiles / Path(name[len("profile:"):]).name
                if not home.exists():
                    home.mkdir()
                    (home / "config.yaml").write_bytes(base64.b64decode(content["texts"]["config.yaml"]))
        if (root / "config").exists():
            (Path(tmp) / "config").symlink_to(root / "config")
        yield fleet


def fit(root: Path, token: str = "") -> dict:
    """What the board's home needs, as this computer has it (``token``: with the files that move staged here, as
    they will be once it takes the board). Both ends answer before a move stops the old home:
    a SQLite without the WAL-reset bug that opens a new board in WAL (the board's copy to the NAS reads the WAL),
    the runtime commit, for a home with pool hosts other than itself each one's worker key and an active one that
    answers it, and why its dispatcher would place nothing on the pool (``pool_off``: the operator's switch, or a
    refused pool; ``guest_off``: what stops it only on a home the board moved to, which this computer is not yet
    when it is asked)."""
    from hermes_cli import kanban_db_connect as kbc, kanban_home_files, kanban_worker_pool as kwp
    from hermes_cli.fleet_placement.placement import admission_mode
    from hermes_cli.kanban_load_gate import unified_admit
    from hermes_cli.kanban_loop_stub import runtime_commit
    from hermes_cli.sqlite_runtime import is_sqlite_wal_reset_vulnerable
    problems = []
    if is_sqlite_wal_reset_vulnerable(sqlite3.sqlite_version_info):
        problems.append(f"{sys.executable} links SQLite {sqlite3.sqlite_version}, which has the WAL-reset bug "
                        "(fixed in 3.51.3, 3.50.7 and 3.44.6)")
    (root / "kanban" / STAGING).mkdir(parents=True, exist_ok=True)
    own = _own_move.set(True)       # a probe file of this module, on the board's filesystem; no board is opened
    try:
        with tempfile.TemporaryDirectory(dir=root / "kanban" / STAGING, prefix="probe-") as tmp, \
                kbc.connect_closing(Path(tmp) / "kanban.db") as conn:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
    finally:
        _own_move.reset(own)
    if mode != "wal":
        problems.append(f"a new board opens in journal_mode={mode} here, not wal")
    from hermes_cli.config import cfg_get, load_config
    kanban_cfg = cfg_get(load_config(), "kanban", default=None)
    kanban_cfg = kanban_cfg if isinstance(kanban_cfg, dict) else {}
    with _fleet_as_sent(root, token) as fleet:
        pool = kwp.read_pool(fleet, kanban_cfg=kanban_cfg)             # as the dispatcher's tick reads it
    pool_off = ("kanban.worker_pool.enabled is false" if cfg_get(kanban_cfg, "worker_pool", "enabled", default=True) is False
                else "; ".join(pool.warnings) if pool.refused else "")
    own = own_pool_host(root)       # not a worker of this home's dispatcher (guest_home)
    others = [h for h in pool.pool_hosts if h.name.lower() != own]
    keyed = [h for h in others if h.ssh_identity and os.access(os.path.expanduser(h.ssh_identity), os.R_OK)]
    problems += [f"pool host {h.name}: its worker key {h.ssh_identity} is not readable here"
                 for h in others if h not in keyed]
    keyed = [h for h in keyed if h.state == "active"]       # a drained one answers too, and takes no card
    answered = next((h.name for h in keyed if not _run(kwp._ssh_argv(h, "true"), timeout=60).returncode), "")
    if keyed and not answered:
        problems.append(f"no pool host answers the worker key from here (asked {', '.join(h.name for h in keyed)})")
    return {"host": socket.gethostname(), "python": sys.executable, "sqlite": sqlite3.sqlite_version, "journal_mode": mode,
            "commit": runtime_commit(), "pool_hosts": len(others), "pool_host_that_answered": answered,
            "pool_off": pool_off, "problems": problems, "unified": unified_admit() and admission_mode() == "utilization",
            "guest_off": kanban_home_files.guest_off(root, others)}


def _refuse_unfit(old: dict, new: dict, origin: str = "") -> None:
    """``origin``: the computer the board first lived on (the old home's pointer; empty before a first move). Any
    other new home starts no card on itself (:func:`guest_home`), so without a pool its dispatcher starts none. A
    return to the first computer is never refused for its count of pool hosts: it starts its own cards."""
    problems = list(new["problems"])
    home_again = bool(origin) and same_host(new["host"], origin)
    if new.get("guest_off") and not same_host(new["host"], origin or old["host"]):
        problems.append(f"its dispatcher would place no card once the board is there: {new['guest_off']}")
    if new["commit"] != old["commit"]:
        problems.append(f"it runs commit {new['commit']}, the old home {old['host']} runs {old['commit']}")
    if old.get("unified") and not new.get("unified") and new["pool_hosts"]:       # a pin there would be booked unjudged
        problems.append(f"{old['host']} places cards by kanban.admission: utilization and the dispatcher there would not")
    if old["pool_hosts"] and new.get("pool_off"):
        problems.append(f"{old['host']} places cards on {old['pool_hosts']} pool host(s) and the dispatcher there "
                        f"would place none: {new['pool_off']}")
    elif old["pool_hosts"] and not new["pool_hosts"] and not home_again:
        problems.append(f"{old['host']} places cards on {old['pool_hosts']} pool host(s); fleet/kanban-pool.json and "
                        "fleet/fleet-roles.json name none there")
    elif not same_host(new["host"], origin or old["host"]) and (new.get("pool_off") or not new["pool_hosts"]):
        problems.append("its dispatcher would start no card: a home the board moved to starts none on itself, and it "
                        "places none on a pool host ("
                        + (new.get("pool_off") or "fleet/kanban-pool.json and fleet/fleet-roles.json name none there") + ")")
    if problems:
        raise MoveRefused(f"{new['host']} is not fit to be the board's home; nothing was changed: " + "; ".join(problems))


def _refuse_pin(root: Path) -> None:
    """A database pinned outside this home's layout is no part of the move: its cards would stay, open to writes."""
    from hermes_cli.kanban_db import raw_db_pin
    pin = raw_db_pin()
    if pin and Path(pin).expanduser().resolve() not in [db.resolve() for db in board_dbs(root)]:
        raise MoveRefused(f"HERMES_KANBAN_DB names {pin}, which is not one of the boards under {root}; unset it")


def _reservation(root: Path) -> Path:
    return root / "kanban" / STAGING / "reserved"


def _reserve(root: Path, token: str) -> None:
    """This home for one move until :func:`point` ends it: every step of the move carries the token."""
    path = _reservation(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "x", encoding="utf-8") as fh:
            fh.write(token)
    except FileExistsError:
        _check_reserved(root, token)


def _check_reserved(root: Path, token: str) -> None:
    path = _reservation(root)
    if path.is_file() and path.read_text(encoding="utf-8-sig") != token:
        raise MoveRefused(f"another move of this board has begun ({path}); `hermes kanban coordinator status` says "
                          f"whether it still runs, and `{RECOVER}` on {socket.gethostname()} ends one that is dead. "
                          "Nothing was changed")


def _release(root: Path, token: str) -> None:
    """Drop this home's reservation when the move ``token`` holds it (a kill can leave it behind)."""
    path = _reservation(root)
    if token and path.is_file() and path.read_text(encoding="utf-8-sig") == token:
        path.unlink()


@contextlib.contextmanager
def _taking(root: Path, lock: str = "lock") -> Iterator[None]:
    """One :func:`unpack` or :func:`settle` at a time on a home, so settle's answer is final. ``lock``
    ``recover.lock``: one :func:`recover` at a time on a computer."""
    import fcntl
    path = root / "kanban" / STAGING / lock
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield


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


def _below(path: Path, root: Path) -> Path:
    """``path`` relative to ``root``, refusing ``root`` itself: what is deleted or moved by that name is one file
    of the board, never the home or a staging directory whole."""
    if path == root:
        raise MoveRefused(f"{path} is the directory itself, not a file below it")
    return path.relative_to(root)


def pack(root: Path, *, final: bool, release_running: bool = False, to_home: str = "", token: str = "",
         route: Optional[dict] = None) -> dict:
    """:func:`_pack`, one at a time: a pack whose move gave up may still run here."""
    with _taking(root, "pack.lock"):
        return _pack(root, final=final, release_running=release_running, to_home=to_home, token=token, route=route)


def _pack(root: Path, *, final: bool, release_running: bool, to_home: str, token: str, route: Optional[dict]) -> dict:
    """Old home: a consistent copy of every board database under ``kanban/coordinator-move/out``. ``final`` first
    sets the pointer to ``moving`` and deals with running cards, so nothing is written after the copy. ``route``:
    how this home reaches the new one and who runs the move, kept in the move's record (:func:`_record`)."""
    from hermes_cli.kanban_transfer import _snapshot_db
    pointer = read_pointer(root)
    if pointer.state == AWAY:
        raise MoveRefused(f"nothing to pack: {pointer.line()}")
    _refuse_pin(root)
    _reserve(root, token)
    record = {**(_record(root) if _record(root).get("token") == token else {}), **(route or {}), "token": token,
              "to": to_home or _record(root).get("to", ""), "epoch": pointer.epoch + 1, "back": pointer.epoch,
              "origin": pointer.origin or socket.gethostname(), "final": False, "taken": False, "at": int(time.time()),
              "first": not pointer.origin or same_host(pointer.origin, socket.gethostname(), root)}
    _write_record(root, record)
    out = root / "kanban" / STAGING / "out"
    out.mkdir(parents=True, exist_ok=True)
    released: list[str] = []
    own = _own_move.set(True)
    try:
        if final:
            record = {**record, "reopens_at": time.time() + steps.CLOSED_S}
            _write_record(root, record)     # before the pointer: a kill between the two opens again too
            write_pointer(root, Pointer(MOVING, to_home, "", "", pointer.epoch, int(time.time()), origin=pointer.origin))
            _write_record(root, {**record, "final": True})      # from here a `here` pointer needs this move's answer
            for db in board_dbs(root):
                guard.still_closed(root, token)
                released += _release_running(db, release_running)
        dbs, beside, samples, witnessed = {}, [], {}, {}
        for db in board_dbs(root):
            rel = _below(db, root)
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            siblings = [s for s in (db.with_name(n) for n in SIBLING_DBS) if s.is_file() and s.stat().st_size]
            for source in (db, *siblings):
                staged = out / _below(source, root)
                staged.unlink(missing_ok=True)
                _snapshot_db(source, staged)
            for side in (s for s in (db.with_name(n) for n in SIDECARS) if s.is_file()):
                shutil.copy2(side, out / _below(side, root))
                beside.append(str(_below(side, root)))
            beside += [str(_below(s, root)) for s in siblings]
            dbs[str(rel)] = _counts(out / rel)
            samples[str(rel)] = _sample(out / rel, root, rel)
            witnessed[str(rel)] = db.resolve().stat().st_ino
    except BaseException:
        if final and _record(root).get("token") == token:       # else this home opened again and may be in another move
            _write_record(root, {**record, "reopens_at": None})
            write_pointer(root, pointer)
        raise
    finally:
        _own_move.reset(own)
    secret = root / "kanban" / "operator-token"
    (out / "operator-token").unlink(missing_ok=True)       # an earlier pass's: the token may have been removed since
    if secret.is_file():
        shutil.copy2(secret, out / "operator-token")
    manifest = {"root": str(root), "host": socket.gethostname(), "epoch": pointer.epoch + 1, "final": final, "dbs": dbs,
                "origin": pointer.origin or socket.gethostname(),
                "beside": beside, "released": released, "samples": samples, "witnessed": witnessed}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _reanchor(conn: sqlite3.Connection, old_root: str, new_root: str) -> tuple[int, int]:
    """Attachment rows and scratch workspaces under the old home's root now name the same path under this one:
    (attachment rows moved, left alone). A scratch directory is made again on the next start; its files stay on the
    old home, and its path is that home's again after a move back. A ``dir`` or ``worktree`` path names a directory
    that exists only there, so it is left as it is; the operator moves it or parks the card."""
    prefix, new = old_root.rstrip("/") + "/", new_root.rstrip("/") + "/"
    cut = (new, len(prefix) + 1, len(prefix), prefix)
    moved = conn.execute(
        "UPDATE task_attachments SET stored_path = ? || substr(stored_path, ?) WHERE substr(stored_path, 1, ?) = ?",
        cut).rowcount
    conn.execute("UPDATE tasks SET workspace_path = ? || substr(workspace_path, ?) WHERE substr(workspace_path, 1, ?) = ? "
                 "AND COALESCE(workspace_kind, 'scratch') = 'scratch'", cut)
    total = conn.execute("SELECT COUNT(*) FROM task_attachments").fetchone()[0]
    return moved, total - moved


def _archived_files(rel: Path) -> str:
    """Where an archived board's attachments lie. Its rows still name the directory it had before it was archived."""
    return f"{rel.parent}/attachments/" if rel.parent.parent.name == "_archived" else ""


def _find_archived_files(conn: sqlite3.Connection, root: str, files: str) -> None:
    boards = root.rstrip("/") + "/kanban/boards/"
    conn.execute("UPDATE task_attachments SET stored_path = ? || substr(stored_path, "
                 "? + instr(substr(stored_path, ?), '/attachments/') + 12) "
                 "WHERE substr(stored_path, 1, ?) = ? AND instr(substr(stored_path, ?), '/attachments/') > 0",
                 (f"{root.rstrip('/')}/{files}", len(boards) + 1, len(boards) + 1, len(boards), boards, len(boards) + 1))


def _opens(stored: str, size: int) -> str:
    try:
        with open(stored, "rb") as fh:
            fh.read(1)
            got = os.fstat(fh.fileno()).st_size
        return "" if got == size else f"{got} bytes, the row says {size}"
    except OSError as exc:
        return str(exc.strerror)


def _sample(staged: Path, root: Path, rel: Path) -> list[int]:
    """The newest and a random ``SAMPLE`` of the attachments that open on the old home. A live board has rows whose file
    is long gone; those say nothing about the copy."""
    from hermes_cli.sqlite_safe_read import connect_tracked
    with contextlib.closing(connect_tracked(staged)) as conn:
        if _archived_files(rel):
            _find_archived_files(conn, str(root), _archived_files(rel))
        rows = conn.execute("SELECT id, stored_path, size FROM task_attachments ORDER BY id DESC").fetchall()
        conn.rollback()
    picked: dict[int, None] = {}
    for order in (rows, random.sample(rows, len(rows))):
        good = (r[0] for r in order if r[1].startswith(f"{root}/") and not _opens(r[1], r[2]))
        picked.update(dict.fromkeys(itertools.islice(good, SAMPLE)))
    return list(picked)


def _sample_opens(conn: sqlite3.Connection, ids: list[int], root: Path, inbox: Path) -> tuple[int, list[str]]:
    """Open here what opened on the old home: (opened, what did not open). A file the move brought waits in its
    staging directory ``inbox`` until the board is taken (:func:`_copy`); any other is already in its place."""
    bad, kanban = [], f"{root}/kanban/"
    for att_id in ids:
        stored, size = conn.execute("SELECT stored_path, size FROM task_attachments WHERE id = ?", (att_id,)).fetchone()
        waits = inbox / stored[len(kanban):] if stored.startswith(kanban) else None
        why = _opens(str(waits) if waits is not None and waits.is_file() else stored, size)
        if why:
            bad.append(f"attachment {att_id}: {stored}: {why}")
    return len(ids) - len(bad), bad


def _inbox(root: Path, token: str) -> Path:
    return root / "kanban" / STAGING / f"in-{token}"


def unpack(root: Path, token: str = "") -> dict:
    """New home: check the copies under ``kanban/coordinator-move/in-<token>``, then take the board. Nothing of this
    home changes unless every database's counts match the old home's and its attachment sample opens."""
    with _taking(root):
        return _unpack(root, token)


def _refused(root: Path) -> Path:
    """The moves this home answered no to (:func:`settle`), one token a line: it never takes their board."""
    return root / "kanban" / STAGING / "refused"


def _unpack(root: Path, token: str) -> dict:
    from hermes_cli import kanban_home_files
    if _refused(root).is_file() and token in _refused(root).read_text(encoding="utf-8-sig").split():
        raise MoveRefused(f"this home already answered that it did not take the board of move {token}; nothing was changed")
    inbox = _inbox(root, token) / "db"
    manifest = json.loads((inbox / "manifest.json").read_text(encoding="utf-8-sig"))
    pointer = _pointer_file(root)
    if not manifest.get("final"):
        raise MoveRefused("these copies were taken while the old home was still writing; nothing was changed")
    if pointer.state != MOVING and manifest["epoch"] <= pointer.epoch:
        raise MoveRefused(f"these copies are of epoch {manifest['epoch']}, this home is at {pointer.epoch}")
    why = guard.stranger(root, pointer, manifest["host"], manifest.get("origin", ""))
    if why:
        raise MoveRefused(why)
    _refuse_pin(root)
    here = Pointer(HERE, socket.gethostname(), "", "", manifest["epoch"], int(time.time()), token,
                   manifest.get("origin", ""))
    known = pointer_path(root).is_file()
    if pointer.state != MOVING:         # a second try after a crash keeps what the first one found; settle's no reads it
        (_inbox(root, token) / BEFORE).write_text(json.dumps(asdict(pointer)) + "\n", encoding="utf-8")
    write_pointer(root, replace(here, state=MOVING))       # from here on this home writes nothing, also after a crash
    try:
        _refuse_own_boards({"host": here.home, "root": root, "own_boards": own_boards(root, pointer)})
        report = _check_copies(root, inbox, manifest)
        sent = kanban_home_files.staged(root, token)
        want = kanban_home_files.check(root, sent) if sent is not None else {}
        if want:
            raise MoveRefused("the new home did not take the board: the files its dispatcher reads cannot be written: "
                              + "; ".join(f"{unit}: {why}" for unit, why in sorted(want.items())))
    except BaseException:
        write_pointer(root, pointer) if known else pointer_path(root).unlink()
        raise
    _publish(root, inbox, (*manifest["dbs"], *manifest.get("beside", ())))
    from hermes_cli.kanban_linear_checkpoint import rebind_moved
    for rel, inode in manifest["witnessed"].items():
        rebind_moved(root / rel, inode)
    steps.add_on_disk(_accepted(root), f"{token} {here.epoch}")     # before this home may write: the answer to settle is on disk first
    _release(root, _record(root).get("token", ""))         # the board is back: what this home once gave is over
    steps.drop_on_disk(root / "kanban" / STAGING / RECORD)
    write_pointer(root, here)
    if sent is not None:
        # Only now: a move refused, or killed, before this line left this computer's own copies as they were. A
        # failure here does not undo the take: this home places nothing until the first home's next send.
        try:
            # stamped with the time they were staged: after a long copy this home waits for the first home's send
            kanban_home_files.take(root, sent, at=kanban_home_files.staged_path(root, token).stat().st_mtime)
        except (OSError, ValueError) as exc:
            print(f"kanban coordinator unpack: the files the dispatcher reads were not written ({exc}); "
                  f"{manifest.get('origin')} sends them again", file=sys.stderr)
    _discard(root, _inbox(root, token).name)
    return {"epoch": manifest["epoch"], "from": manifest["host"], "dbs": report}


def _accepted(root: Path) -> Path:
    """The moves that gave this home the board, one ``token epoch`` a line: still known after the board moved on."""
    return root / "kanban" / STAGING / "accepted"


def _discard(root: Path, name: str) -> None:
    """Delete one directory of the move's own staging area (``in-<token>`` or ``replaced``), never another path."""
    path = root / "kanban" / STAGING / name
    if Path(name).name != name or path.parent.name != STAGING or not (name.startswith("in-") or name == "replaced"):
        raise MoveRefused(f"{path} is not a staging directory of a move")
    shutil.rmtree(path, ignore_errors=True)


def _check_copies(root: Path, inbox: Path, manifest: dict) -> dict:
    report, problems = {}, []
    from hermes_cli.sqlite_safe_read import connect_tracked
    for rel, counts in manifest["dbs"].items():
        staged = inbox / rel
        with contextlib.closing(connect_tracked(staged)) as conn:
            moved, outside = _reanchor(conn, manifest["root"], str(root))
            if _archived_files(Path(rel)):
                _find_archived_files(conn, str(root), _archived_files(Path(rel)))
            conn.commit()
            opened, bad = _sample_opens(conn, manifest["samples"][rel], root, inbox.parent)
            stay = [r[0] for r in conn.execute(
                "SELECT id, workspace_path FROM tasks WHERE workspace_kind IN ('dir', 'worktree') AND workspace_path <> '' "
                "AND status IN ('ready', 'todo', 'scheduled', 'blocked', 'review')") if not os.path.isdir(r[1])]
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        got = _counts(staged)
        if got != counts:
            bad.append(f"{rel}: holds {got}, the old home packed {counts}")
        problems += bad
        report[rel] = {**got, "cards_whose_directory_is_not_here": stay, "attachments_reanchored": moved, "attachments_outside_root": outside, "sample_opened": opened}
    if problems:
        raise MoveRefused("the new home did not take the board: " + "; ".join(problems[:10]))
    return report


def _refuse_own_boards(there: dict) -> None:
    if there["own_boards"]:
        raise MoveRefused(f"{there['host']} has a board of its own under {there['root']}: "
                          f"{', '.join(there['own_boards'][:5])}. Nothing was changed there; move those files away first")


def _brought(src: Path, dst: Path, name: str) -> Iterator[tuple]:
    """``(source, target)`` for ``src/name`` into ``dst/name``. A directory that is not there yet goes in one rename:
    a first move brings every attachment the board ever had, while the board is closed to writes."""
    item, target = src / name, dst / name
    if item.is_dir() and not item.is_symlink() and target.is_dir():
        for below in sorted(os.listdir(item)):
            yield from _brought(item, target, below)
    elif item.exists() or item.is_symlink():
        yield item, target


def _publish(root: Path, inbox: Path, databases: tuple) -> None:
    """The checked copies into place. What this home held of the board before goes to ``coordinator-move/replaced``,
    so a board deleted since is not found here again."""
    replaced = root / "kanban" / STAGING / "replaced"
    _discard(root, replaced.name)
    boards = root / "kanban" / "boards"
    old = [db.with_name(n + side) for db in board_dbs(root) for n in ("kanban.db", *SIBLING_DBS) for side in ("", "-wal", "-shm")]
    old += [db.with_name(n) for db in board_dbs(root) for n in SIDECARS]
    old += [*boards.glob("*/board.json"), *boards.glob("_archived/*/board.json")]
    (root / "kanban" / "operator-token").unlink(missing_ok=True)       # the old home may have removed its own
    new = [pair for name in ("boards", "attachments") for pair in _brought(inbox.parent, root / "kanban", name)]
    new += [(inbox / rel, root / rel) for rel in databases]
    new += [(t, root / "kanban" / "operator-token") for t in (inbox / "operator-token",) if t.is_file()]
    for source, target in [(f, replaced / _below(f, root)) for f in old if f.is_file()] + new:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(source, target)


def settle(root: Path, token: str) -> dict:
    """Whether the move ``token`` gave this home the board. After a no, it never will: its copies are gone."""
    with _taking(root):
        pointer = _pointer_file(root)
        accepted = dict(line.split(" ") for line in _accepted(root).read_text(encoding="utf-8-sig").splitlines()) \
            if _accepted(root).is_file() else {}
        if token in accepted and pointer.state == MOVING and pointer.move == token:
            _release(root, _record(root).get("token", ""))                  # as _unpack: what it once gave is over
            steps.drop_on_disk(root / "kanban" / STAGING / RECORD)
            write_pointer(root, replace(pointer, state=HERE))       # it died between the receipt and the pointer
            _discard(root, _inbox(root, token).name)                # the first home's next send brings the files
        if token in accepted:
            return {"taken": True, "epoch": int(accepted[token]), "dbs": {}}
        if token and pointer.state == HERE and pointer.move == token:
            # A home taken by the earlier unpack, which wrote this pointer first and kept no receipt: it is
            # writable, so a no here would let the old home write again too.
            return {"taken": True, "epoch": pointer.epoch, "dbs": {}}
        steps.add_on_disk(_refused(root), token)        # first: a copy that arrives after this answer is not taken either
        before = _read_json(_inbox(root, token) / BEFORE)
        if pointer.state == MOVING and pointer.move == token and before.get("state") == AWAY:
            # It died while taking the board: it follows the old home again, and the first home sends to it again.
            # Never back to `here`: some of the copies may be in place, and that would be a second home.
            write_pointer(root, Pointer(**before))
        if _record(root).get("token") != token:
            _release(root, token)       # asked as the home that move would have left: it died before it was recorded here
        _discard(root, _inbox(root, token).name)        # with the files staged for it (a profile's .env)
        left = _inbox(root, token)
        return {"taken": False, **({"left": f"{socket.gethostname()}:{left}"} if left.exists() else {})}


def asking(root: Path, token: str) -> dict:
    """Old home: the new home is about to be asked to take the board of move ``token``. From here this home goes
    back to ``here`` only on the new home's own answer (:func:`point`), also after a crash: the word is on disk
    before this answers."""
    with _taking(root, "closed.lock"):          # or it opens again by itself (guard.reopen), never both
        record = _record(root)
        if record.get("token") != token or not record.get("final") or _pointer_file(root).state != MOVING:
            raise MoveRefused(f"this home is not closed for move {token} (it opens again after {steps.CLOSED_S} s); "
                              "nothing was changed")
        _write_record(root, {**record, "asked": True})
        return {"asked": True}


def late_writes(root: Path) -> list[str]:
    """Databases of this (old) home that changed after their final copy, up to now: a writer that held a connection open
    across the stop. What it wrote is not on the new home. A write after this call is seen by the next ``status``."""
    try:
        manifest = json.loads((root / "kanban" / STAGING / "out" / "manifest.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    return [f"{rel}: has {_counts(root / rel)}, the copy took {counts}"
            for rel, counts in manifest["dbs"].items() if (root / rel).is_file() and _counts(root / rel) != counts]


def point(root: Path, *, state: str, home: str = "", ssh: str = "", remote_cmd: str = "", epoch: int = 0,
          token: str = "", origin: str = "", not_moved: bool = False, giver: str = "") -> dict:
    """``origin`` with ``away``: the computer the board was first on. That one keeps sending the board's home what
    its dispatcher reads (``kanban_home_files``); any other computer pointed at the home sends nothing.
    ``not_moved`` with ``here``: no board came (a ``--start-first`` move that was refused), so this computer is
    no home a board moved to and keeps no first home's name. ``giver``: the home the board left for ``home``.
    Told twice (an answer was lost) is told once, and a call that comes late changes nothing of a later move."""
    _check_reserved(root, token)
    pointer, record = _pointer_file(root), _record(root)
    if state == HERE and token and pointer.state == HERE and not record:
        _release(root, token)
        return status(root)
    if epoch < pointer.epoch:
        raise MoveRefused(f"epoch {epoch} is older than this home's {pointer.epoch}")
    ours = bool(token) and record.get("token") == token
    if state == HERE and record.get("final") and (record.get("taken") or not ours):
        # the only proof that the board is not on the other computer is that computer's answer to this move
        raise MoveRefused(f"{_gave(root)}. Nothing was changed")
    if state == HERE and record.get("final") and record.get("asked") and record.get("ssh"):
        # whoever sends this, this home asks the other one itself: a home that took the board keeps it
        if _new_home(record, record["ssh"], record.get("remote_cmd") or "hermes").call("settle", "--token", token)["taken"]:
            _write_record(root, {**record, "taken": True})
            raise MoveRefused(f"{record.get('to')} took the board in move {token}; this computer stays closed. "
                              f"Run `{RECOVER}`. Nothing was changed")
    if state == AWAY and ours and not (record.get("asked") and epoch == record["epoch"] and same_host(home, record["to"], root)):
        raise MoveRefused(f"move {token} gives the board to {record['to'] or 'no named home'} at epoch {record['epoch']}, once that "
                          "home was asked to take it, and to no other; nothing was changed")
    if state == AWAY and pointer.state == HERE and not ours:    # ours: this home gave them in that move
        _refuse_own_boards(status(root))
    if state == AWAY and not ours and not (same_host(pointer.home, home, root) and (
            pointer.ssh, pointer.remote_cmd, pointer.origin, pointer.epoch) == (ssh, remote_cmd, origin, epoch)):  # knows it
        why = guard.stranger(root, pointer, giver)
        if why:
            raise MoveRefused(why)
    left: list = []
    with _taking(root, "closed.lock"):
        _check_reserved(root, token)
        if (_pointer_file(root), _record(root)) != (pointer, record):       # the question above can take minutes
            raise MoveRefused("this home's pointer or move changed while this call was under way; it changed nothing")
        if state == HERE and record:
            _write_record(root, {**record, "final": False})     # before the pointer: never `here` beside a given board
        write_pointer(root, Pointer(state, home, ssh, remote_cmd, epoch, int(time.time()),
                                    origin=origin if state == AWAY else "" if not_moved else pointer.origin))
        if state == AWAY and ours:
            from hermes_cli import kanban_home_files
            left = kanban_home_files.give_back(root)       # before the record: a kill here, and `recover` points again
            _write_record(root, {**record, "final": True, "taken": True})
        elif state == HERE:
            steps.drop_on_disk(root / "kanban" / STAGING / RECORD)
        _reservation(root).unlink(missing_ok=True)
    return {**status(root), **({"left": left} if left else {})}


# -- the move ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class MovePlan:
    to: str                       # an ssh destination, or "here"
    remote_cmd: str = "hermes"
    reach: str = ""               # how the old home and --also hosts reach the new one; default: ``to`` on a push
    no_route: bool = False        # ``--to here`` without ``reach``: the old home is left with no way to the board
    release_running: bool = False
    stop_cmd: str = ""            # run on the old home before the final copy
    start_cmd: str = ""           # run on the new home once it has the board
    start_first: bool = False     # run ``start_cmd`` before the first copy instead: the new home's pointer says away
    also: tuple = ()              # other computers whose pointer is set to the new home


def move(plan: MovePlan) -> dict:
    """Run the planned move from this computer; returns what was measured."""
    root = _home()
    local = read_pointer(root)
    if plan.to == HERE:
        if local.state != AWAY or not local.ssh:
            raise MoveRefused(f"`--to here` brings the board back, but this computer's pointer says: {local.state}")
        if not plan.reach and not plan.no_route:
            raise MoveRefused(f"`--to here` needs --reach <how {local.home} reaches this computer by ssh>, or --no-route: "
                              f"without a route every board call typed on {local.home} is refused, not sent here")
        src, dst = End(local.ssh, local.remote_cmd), End()
    elif local.state == HERE:
        src, dst = End(), End(plan.to, plan.remote_cmd)
    else:
        raise MoveRefused(f"{local.line()}; run the move on that computer, or bring the board back first (--to here). "
                          f"A move that stopped half way is ended by `{RECOVER}`")
    old, new, token = src.call("status"), dst.call("status"), uuid.uuid4().hex[:12]
    if plan.to == HERE and not same_host(old["host"], local.home, root):        # before it is sent the operator's token
        raise MoveRefused(f"`ssh {local.ssh}` answers as {old['host']}, and the board this computer follows is on {local.home}; "
                          "nothing was changed")
    others = _refuse_before_any_write(plan, src, (old, new))
    reach = plan.reach or (plan.to if plan.to != HERE else "")
    origin = old["pointer"]["origin"] or old["host"]
    _refuse_unreached(plan, src, reach, origin, (old, new, *others))
    src.call("consent", "--to-home", new["host"])
    for end in (dst, *(End(host, plan.remote_cmd) for host in plan.also)):
        end.call("consent", "--giver", old["host"], "--origin", origin)
    mover = root / "kanban" / STAGING / MOVER
    mover.parent.mkdir(parents=True, exist_ok=True)
    whole = mover.with_name(f"{MOVER}.{token}")
    whole.write_text(json.dumps({
        "token": token, "to": new["host"], "mover": _me(), "old": {"ssh": src.ssh, "remote_cmd": src.remote_cmd},
        "new": {"ssh": dst.ssh, "remote_cmd": dst.remote_cmd}, "also": list(plan.also),
        "remote_cmd": plan.remote_cmd, "start_cmd": plan.start_cmd}) + "\n", encoding="utf-8")
    try:
        os.link(whole, mover)       # never over another move's: it alone names its --also. Nor half written: a kill
    except FileExistsError:         # there left a file that refused every later move and that `recover` could not read
        raise MoveRefused(f"a move typed on this computer is not concluded ({mover}); `hermes kanban coordinator "
                          f"status` says whether it still runs, and `{RECOVER}` ends one that is dead. Nothing was "
                          "changed") from None
    finally:
        whole.unlink(missing_ok=True)
    try:
        done = _carry(plan, src, dst, (old, new), token, reach, origin)
    except MoveUnsettled:
        raise                       # the record of this move stays: `status` names it and `recover` ends it
    except BaseException:
        mover.unlink(missing_ok=True)
        raise
    mover.unlink(missing_ok=True)
    return done


def _refuse_before_any_write(plan: MovePlan, src: End, ends: tuple) -> list:
    """What can be refused by the two ends' status alone; returns the ``--also`` computers' status."""
    old, new = ends
    if old["pointer"]["state"] != HERE or old.get("stale"):
        raise MoveRefused(f"the old home {old['host']} does not have the board (its pointer says "
                          f"{old['pointer']['state']}{'; ' + old['stale'] if old.get('stale') else ''})")
    there = new["pointer"]
    if there["state"] == MOVING and not there["move"]:
        raise MoveRefused(f"{new['host']} is giving its own board to another computer")
    if there["state"] == AWAY and not old["own_boards"] and not same_host(there["home"], old["host"]):
        # typed on a computer that follows the board (or never had one), with the board's first home as --to
        raise MoveRefused(f"{old['host']} has no card to give, and {new['host']} says the board is on {there['home']}; "
                          f"nothing was changed. Run the move on {there['home']}")
    others = [End(host, plan.remote_cmd).call("status") for host in plan.also]
    for there in (new, *others):
        _refuse_own_boards(there)
    return others


def _carry(plan: MovePlan, src: End, dst: End, ends: tuple, token: str, reach: str, origin: str) -> dict:
    """The move itself, once nothing refuses it by status. Until the new home is asked to take the board, a
    refusal leaves both ends as they were: what was staged on the new home is removed, the old home is pointed
    back."""
    from hermes_cli import kanban_home_files
    old, new = ends
    clock, pointed, packs, asked = time.monotonic, "", False, False
    route = ("--to-home", new["host"], "--to-root", new["root"], "--mover", json.dumps({**_me(), "also": list(plan.also)}),
             "--remote-cmd", plan.remote_cmd,
             *(("--reach", reach) if reach else ()))
    back = ("--state", HERE, "--epoch", str(old["pointer"]["epoch"]), "--home", old["host"], "--token", token)
    t0, stopped = clock(), False
    try:
        try:
            if not same_host(new["host"], origin):
                _feed_new_home(src, dst, new["host"], token)
            _refuse_unfit(src.call("fit"), dst.call("fit", "--token", token), old["pointer"]["origin"])
            if plan.start_first and plan.start_cmd:
                if new["pointer"]["state"] == HERE:     # no board of its own (refused above): its dispatcher must start none
                    dst.call("point", "--state", AWAY, "--home", old["host"], "--epoch", str(old["pointer"]["epoch"]),
                             "--origin", origin)
                    pointed = str(old["pointer"]["epoch"])
                dst.shell(plan.start_cmd)
                _dispatcher_waits(dst, new["host"], plan.start_cmd)
            t0 = clock()
            src.call("pack", "--token", token, *route)
            packs = True            # the old home is reserved for this move, and no other
            _copy(src, dst, old["root"], new["root"], token)
            t1 = clock()
            if plan.stop_cmd:
                src.shell(plan.stop_cmd)
                stopped = True
            with steps.within(steps.CLOSED_S):
                packed = src.call("pack", "--final", "--token", token, *route,
                                  *(["--release-running"] if plan.release_running else []))
                _copy(src, dst, old["root"], new["root"], token)
                asked = True
                _asking(src, token)
        except BaseException as exc:       # the new home was never asked to take the board
            _undo(src, dst, new, token, back if packs else (), pointed, asked, exc)
            raise
        taken = _take(src, dst, new["host"], token, back)
    except MoveUnsettled:
        raise
    except MoveRefused as exc:
        if stopped:
            raise MoveRefused(f"{exc}. `{plan.stop_cmd}` had already run on {old['host']}: its dispatcher is stopped, "
                              "start it again") from exc
        raise
    away_args = ("--state", AWAY, "--home", new["host"], "--epoch", str(taken["epoch"]), "--origin", origin,
                 "--giver", old["host"], *(("--ssh", reach, "--remote-cmd", plan.remote_cmd) if reach else ()))
    try:
        pointed = _tell(src, *away_args, "--token", token)
        for host in plan.also:      # before --start-cmd: the board's first home must send to the new home whatever follows
            _tell(End(host, plan.remote_cmd), *away_args)
    except (*steps.LOST, KeyboardInterrupt) as exc:
        raise MoveUnsettled(f"{new['host']} has the board (epoch {taken['epoch']}), but not every computer was told "
                            f"({str(exc) or 'stopped by hand'}). Run `{RECOVER}` on this computer") from exc
    if plan.start_cmd and not plan.start_first:
        try:
            dst.shell(plan.start_cmd)
        except MoveRefused as exc:
            raise MoveRefused(f"the board is on {new['host']} (epoch {taken['epoch']}) and every computer points to it, "
                              f"but its dispatcher was not started: {exc}. Start it there by hand; do not move again") from exc
    t2 = clock()
    fed_by = {} if same_host(new["host"], origin) else {"fed_by": (
        f"{origin}'s gateway, on each tick of its dispatcher; {new['host']} places no card "
        f"{kanban_home_files.STALE_S:.0f} s after the last send, so that gateway must run")}
    return {"from": old["host"], "to": new["host"], "epoch": taken["epoch"], "copy_while_running_s": round(t1 - t0, 2),
            **fed_by,
            "board_away_s": round(t2 - t1, 2), "runs_released": packed["released"], "dbs": taken["dbs"],
            "repointed": list(plan.also), "written_on_the_old_home_after_the_copy_so_far": pointed["late_writes"],
            **({"profile_env_left_on_the_old_home": pointed["left"]} if pointed.get("left") else {})}


def _undo(src: End, dst: End, new: dict, token: str, back: tuple, pointed: str, asked: bool, why: BaseException) -> None:
    """A move that stops before the new home is asked to take the board: the new home forgets it (its answer is
    then no for good, and what was staged there is removed, a profile's ``.env`` with it), a pointer
    ``--start-first`` set there (``pointed``: at that epoch, the old home's) is set back, and the old home, once it was asked to pack (``back``), is pointed
    back. An end that cannot be told leaves the move to ``coordinator recover``. ``asked``: the old home may have been
    told that the new one is about to be asked, so it does not open itself (:func:`asking`)."""
    try:
        if back:                    # first: the old home works again whatever the new one answers
            _reopen(src, *back)
        with steps.within(steps.ASK_ONCE_S):
            dst.call("settle", "--token", token)
        if pointed:
            _tell(dst, "--state", HERE, "--epoch", pointed, "--home", new["pointer"]["home"], "--not-moved")
    except (*steps.LOST, KeyboardInterrupt) as exc:
        old = "may stay closed to writes until then" if asked else f"writes again, or does within {steps.CLOSED_S} s of its close"
        raise MoveUnsettled(f"the move stopped ({str(why) or 'by hand'}) and an end could not be told ({str(exc) or 'stopped by hand'}). The new home does not have "
                            f"the board; run `{RECOVER}` on this computer: it ends what is left and opens the old home, "
                            f"which {old}") from exc


def _refuse_unreached(plan: MovePlan, src: End, reach: str, origin: str, ends: tuple) -> None:
    """Refuse, before anything is changed, a move after which the new home (``ends[1]``) would not be called or fed:
    the old home (``ends[0]``) and the board's first home ``origin`` each reach it by ``reach``."""
    old, new, *others = ends
    if not reach and not same_host(origin, new["host"]):
        raise MoveRefused(f"--no-route would leave {origin}, the board's first home, with no way to send {new['host']} "
                          "the files its dispatcher reads; nothing was changed. Pass --reach")
    asks = ("reaches", "--ssh", reach, "--remote-cmd", plan.remote_cmd, "--home", new["host"])
    if reach and (plan.to == HERE or reach != plan.to):
        # the old home will call the new one by these two, and send it worker profiles: asked now, not after the move
        src.call(*asks)
    for host, there in zip(plan.also, others):      # the first home, when it is neither end: it is the one that sends
        if reach and same_host(origin, there["host"]) and not same_host(origin, new["host"]):
            End(host, plan.remote_cmd).call(*asks)
    if not any(same_host(origin, there["host"]) for there in ends):
        raise MoveRefused(f"the board was first on {origin}, which keeps sending the board's home the files its "
                          f"dispatcher reads and would go on sending them to {old['host']}; nothing was changed. Pass "
                          f"--also <how this computer reaches {origin} by ssh>")


def _dispatcher_waits(dst: End, new_host: str, start_cmd: str) -> None:
    """Return once the new home's dispatcher runs (it holds its lock and found the board away within the last 10 s):
    a gateway takes most of a minute to start, and until it has, the board must not close on the old home."""
    until = time.monotonic() + START_WAIT_S
    while True:
        waits = dst.call("status").get("dispatcher_waits_s")
        if waits is not None and waits < 10:
            return
        if time.monotonic() >= until:
            raise MoveRefused(f"`{start_cmd}` ran on {new_host} and no dispatcher there said within {START_WAIT_S} s that "
                              "it runs; no board file was changed and the old home keeps the board")
        time.sleep(2)   # health: allow HX002 -- a wait on another computer's process, bounded by START_WAIT_S


def _feed_new_home(src: End, dst: End, new_host: str, token: str) -> None:
    """The old home's copy of what a dispatcher reads (``kanban_home_files``) into the move's staging directory on
    the new home, before it is asked whether it is fit: its pool is read with these files. They are written into
    place when it takes the board. From the first home they are its own; from a home the board moved to, the
    copies it was sent."""
    got = dst.call("files-in", "--token", token, sent=src.call("files-out"))
    if got["want"]:
        raise MoveRefused(f"{new_host} did not take the files its dispatcher would read; no board was changed: "
                          + "; ".join(f"{unit}: {why}" for unit, why in sorted(got["want"].items())))


def reaches(ssh: str, remote_cmd: str, home: str) -> dict:
    """From this computer: the status ``remote_cmd`` prints over ``ssh``, when it is the status of ``home``. The old
    home's pointer is written with these two, and every board call typed there goes through them."""
    try:
        done = _run(["ssh", *steps.LINK[1:], ssh, f"{remote_cmd} kanban coordinator status"], timeout=steps.left(CALL_S))
    except subprocess.TimeoutExpired:
        raise MoveRefused(f"`ssh {ssh} {remote_cmd} kanban coordinator status` gave no answer") from None
    try:
        there = json.loads(done.stdout.strip().splitlines()[-1]) if not done.returncode else None
    except (ValueError, IndexError):
        there = None
    if not isinstance(there, dict) or there.get("host") != home:
        raise MoveRefused(
            f"{socket.gethostname()} does not reach the board's new home {home} with `ssh {ssh} {remote_cmd} kanban "
            f"coordinator status` (rc {done.returncode}: {(done.stderr.strip() or done.stdout.strip())[-300:]}); nothing "
            "was changed. Pass --reach and --remote-cmd as that computer must type them")
    return there


def _new_home(record: dict, ssh: str, remote_cmd: str) -> End:
    """The end ``ssh`` reaches, when that is the kanban home the move ``record`` gave the board to: that computer
    and that root. Any other home is refused (the name now ends elsewhere, another login, another root): its no to
    this move would open this home beside the one that has the board."""
    if record.get("to"):
        root_there = reaches(ssh, remote_cmd, record["to"])["root"]
        if record.get("to_root") and root_there != record["to_root"]:
            raise MoveRefused(
                f"`ssh {ssh} {remote_cmd}` answers for the kanban home {root_there} on {record['to']}, and the move "
                f"{record.get('token')} gave the board to {record['to_root']} there; nothing was changed")
    return End(ssh, remote_cmd)


def _take(src: End, dst: End, new_host: str, token: str, back: tuple) -> dict:
    """The new home takes the board. The old one writes again only when the new one has said that it did not. Stopped by
    hand before both are told, the move is unsettled like one whose link died: its record stays for ``recover``."""
    try:
        with steps.within(steps.TAKE_S):
            return dst.call("unpack", "--token", token)
    except BaseException as exc:
        try:
            answer = _ask(dst, token)
        except (*steps.LOST, KeyboardInterrupt) as lost:
            raise MoveUnsettled(
                f"{new_host} did not say whether it took the board ({exc}; {str(lost) or 'stopped by hand'}). The old home stays closed to writes. "
                f"When {new_host} answers again, run `{RECOVER}` on this computer: it asks {new_host} and points the "
                "old home to wherever the board is") from exc
        if answer["taken"]:
            return answer
        try:
            _reopen(src, *back)
        except (*steps.LOST, KeyboardInterrupt) as lost:
            raise MoveUnsettled(f"{new_host} did not take the board ({exc}) and the old home could not be pointed "
                                f"back ({str(lost) or 'stopped by hand'}). Run `{RECOVER}` on this computer") from exc
        raise


def recover(root: Path, *, ssh: str = "", remote_cmd: str = "") -> dict:
    """End a move that stopped (its process was killed, or an end did not answer), from either of its two ends.
    One :func:`recover` at a time on a computer; a move whose own process still runs here is left alone. The new
    home is asked whether it took the board (:func:`settle`: under its lock, and its no is for good), and only by
    that answer is the old home pointed: to the new home with the route and the first home's name the move would
    have written, or back to itself. Then the ``--also`` computers of the move follow, when it was typed here.
    ``ssh``: how this computer reaches the new home, for a move that planned no route."""
    with _taking(root, "recover.lock"):
        mover_path = root / "kanban" / STAGING / MOVER
        mover = _read_json(mover_path)
        if mover.get("old", {}).get("ssh"):     # typed here, and this computer was to be the new home
            src, dst = End(mover["old"]["ssh"], mover["old"]["remote_cmd"]), End()
        else:
            src, dst = End(), None
        there = src.call("status")
        record = there.get("gave") or {}
        if mover and mover.get("token") != record.get("token"):
            record = {}             # the move typed here never closed the old home: only what it staged is left
        elif not mover and record.get("taken") and there["pointer"]["state"] == AWAY:
            record = {}             # a move that ended long ago: the board may have moved on since
        token = record.get("token") or mover.get("token")
        held = _reservation(root)
        if not token and held.is_file():
            # this home was reserved and the move died before it was recorded here: it never closed for it. What the
            # move staged on the other computer is ended there, on the computer it was typed on
            token = held.read_text(encoding="utf-8-sig")
            _release(root, token)
            return {"move": token, "taken": bool((there.get("gave") or {}).get("taken")),
                    "home": there["pointer"]["home"] or there["host"], "repointed": []}
        if not token:
            raise MoveRefused("no move of this board stopped on this computer; nothing was changed. A move is ended "
                              "on the computer it was typed on, or on the one the board was moving from")
        if any(_runs(who) for who in (mover.get("mover"), record.get("mover")) if who):
            raise MoveRefused(f"the move {token} still runs on this computer; nothing was changed")
        if dst is None:
            reach = ssh or record.get("ssh") or mover.get("new", {}).get("ssh") or ""
            if not reach:
                raise MoveRefused(f"pass --ssh <how this computer reaches {record.get('to') or 'the new home'}>: the "
                                  "move planned no route; nothing was changed")
            # typed or stored, the route is checked: a name that now ends on another home must not answer for this one
            dst = _new_home(record, reach, remote_cmd or record.get("remote_cmd") or mover.get("new", {}).get("remote_cmd")
                            or "hermes")
        try:
            answer = {"taken": True, "epoch": record["epoch"]} if record.get("taken") else dst.call("settle", "--token", token)
        except MoveRefused as exc:
            raise MoveRefused(f"{exc}. What the move staged on {record.get('to') or mover.get('to') or 'the new home'} "
                              f"(a profile's .env with it) is still there, under kanban/{STAGING}/in-{token}; run this "
                              "again when it answers") from exc
        taken = bool(record) and bool(answer["taken"])
        away_args = ("--state", AWAY, "--home", record.get("to", ""), "--epoch", str(answer.get("epoch", 0)),
                     "--origin", record.get("origin", ""), "--giver", there["host"],
                     *(("--ssh", record["ssh"], "--remote-cmd", record.get("remote_cmd") or "hermes")
                       if record.get("ssh") else ()))
        kept = []
        if taken:       # also an old home that died after its pointer: its record, its reservation, the profiles
            kept = src.call("point", *away_args, "--token", token).get("left") or []
        elif record and not taken:
            src.call("point", "--state", HERE, "--epoch", str(record.get("back", 0)), "--home", there["host"],
                     "--token", token)
        elif not record:
            src.call("settle", "--token", token)        # the old home never recorded the move: its reservation goes
        repointed = []
        for host in (mover.get("also") or ()) if taken else ():
            End(host, mover.get("remote_cmd") or "hermes").call("point", *away_args)
            repointed.append(host)
        # recovered on the old home: only the computer the move was typed on knows how to reach these
        typed = record.get("mover") or {} if taken and not mover else {}
        mover_path.unlink(missing_ok=True)
        home = record["to"] if taken else there["host"] if record or there["pointer"]["state"] == HERE else there["pointer"]["home"]
        return {"move": token, "taken": taken, "home": home, "repointed": repointed,
                **({"left": [*kept, *filter(None, [answer.get("left")])]} if kept or answer.get("left") else {}),
                **({"not_repointed": typed["also"], "then": f"run `{RECOVER}` on {typed.get('host')} too: until then these "
                    f"computers follow the old home, and {record['to']} places no card when its first home is one of them"}
                   if typed.get("also") else {}),
                **({"not_run": mover["start_cmd"]} if taken and mover.get("start_cmd") else {})}


# -- callers on a computer the board has left ---------------------------------------------------------------------

def _forwarded_env() -> dict:
    from hermes_cli.profiles import current_profile_name
    from gateway.session_context import get_session_env
    env = {k: os.environ[k] for k in FORWARDED_ENV if os.environ.get(k)}
    env.update({k: str(v) for k in CHAT_ENV if (v := get_session_env(k, ""))})
    # `-p` and a gateway turn's profile are not in this environment; the far side would answer as its own profile.
    return {**env, "HERMES_PROFILE": current_profile_name() or env.get("HERMES_PROFILE", "")}


def _caller_chats(session: Optional[str]) -> dict:
    """``{session: the ids of the chat that calls}`` by this side's conversation store: the gateway here writes it, and
    the board's home may have none, or one that has not seen the chat's last ``/new``."""
    from hermes_cli import conversations, kanban_db_notify as kbn
    try:
        ids = kbn.caller_chat(session) if session else ()
    except (conversations.ConversationConflict, conversations.ConversationStoreUnavailable):
        ids = ()
    return {session: ids} if ids else {}


def _caller(session: Optional[str] = None) -> dict:
    """What a forwarded call says about its caller. ``hand``: a person typed it (this side's terminal is not there)."""
    from hermes_cli import kanban_db as kb
    return {"env": _forwarded_env(), "chats": _caller_chats(session), "hand": kb.classify_create_origin() == kb.CREATE_ORIGIN_HAND,
            "external_server": kanban_identity.external_server}


def _as_caller(payload: dict) -> None:
    """This process answers for the caller: what the caller did not send is unset, not this computer's own."""
    global vouched_sessions
    from hermes_cli import kanban_db as kb, kanban_db_notify as kbn
    env = payload.get("env") or {}
    kbn.forwarded_chats = {sid: tuple(ids) for sid, ids in (payload.get("chats") or {}).items()}
    kb.HAND_TYPED_SLASH.set(bool(payload.get("hand")))
    vouched_sessions = frozenset(payload.get("sessions") or ())
    kanban_identity.external_server = bool(payload.get("external_server"))
    kvi.caller_typed = bool(payload.get("typed"))
    for name in (*FORWARDED_ENV, *CHAT_ENV, "HERMES_PROFILE_NAME", "HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        os.environ.pop(name, None)
    os.environ.update({k: env[k] for k in (*FORWARDED_ENV, *CHAT_ENV) if env.get(k)})
    execution.enter_process_from_env()  # it was entered from this computer's own variables


def _not_forwarded(pointer: Pointer, verb: str = "", *, reads: bool) -> str:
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
    if os.environ.get("HERMES_KANBAN_DB", "").strip():
        return f"{pointer.line()}; HERMES_KANBAN_DB names a file of this computer, so the call is not forwarded"
    if not reads and kanban_identity.inherited_card():
        # Nor can it see which card and run this process may write: without them it would allow every card.
        return f"{pointer.line()}; a write from inside a card's run is not forwarded"
    return ""


def _send(pointer: Pointer, verb: str, payload: dict, *, capture: bool,
          timeout: float = CALL_S) -> subprocess.CompletedProcess:
    return _run([*SSH, pointer.ssh, f"{pointer.remote_cmd} kanban coordinator {verb}"], timeout=timeout,
                capture=capture, stdin=json.dumps(payload) + "\n")


def _named_files(args: argparse.Namespace) -> dict:
    """``{option: token}`` for the files of this computer a verb names: ``--body-file``, ``--json @PATH``,
    ``request-changes --coverage @PATH``, ``allocation --fleet --gate`` and ``attach``'s path (option ``""``)."""
    at_path = {flag: value if (value := str(getattr(args, dest, None) or "")).startswith("@")
               and value not in kvi.STDIN_TOKENS else None
               for flag, dest in AT_PATH_FLAGS.items()}
    named = {"--body-file": getattr(args, "body_file", None), **at_path,
             "": getattr(args, "path", None) if args.kanban_action == "attach" else None}
    named = {option: token for option, token in named.items() if token != "-"}
    if getattr(args, "fleet", False) and not getattr(args, "task_id", None):    # one card's block reads no gate file
        named["--gate"] = getattr(args, "gate", None)       # here `-` is a file's name
    return {option: token for option, token in named.items() if token}


def _carried(args: argparse.Namespace) -> list[dict]:
    """The files of this computer a forwarded verb names, with their bytes. For one that cannot be read, why: the
    home then answers as it would for a file of its own. A call its arguments refuse opens none of them."""
    refused, files = kvi.input_refusal(args, args.kanban_action), []
    for option, token in _named_files(args).items():
        named = token[1:] if option in AT_PATH_FLAGS else token
        path, sent = Path(os.path.expanduser(Path(named))), {"option": option, "token": token}
        try:
            if refused:
                raise OSError(errno.ECANCELED, f"not opened ({refused})", named)
            if path.stat().st_size > CARRIED_MAX:
                raise MoveRefused(f"{token} is over {CARRIED_MAX} bytes; it is not sent to the board's home")
            files.append({**sent, "name": path.name, "b64": base64.b64encode(path.read_bytes()).decode()})
        except OSError as exc:
            if not option:
                raise           # `attach` words a missing file itself
            if option == "--gate":      # the verb takes a gate file it cannot read as one that holds no state
                files.append({**sent, "name": "gate", "b64": ""})
                continue
            files.append({**sent, "path": named, "error": [exc.errno, exc.strerror, exc.filename]})
    return files


# A ``serve-piped`` call may read its caller's stdin. The home asks for it (the call's ``ask`` line on stderr) when the
# verb there reads its stdin, and only then does the caller read its own. Which calls do is said by the verb's code and
# nowhere else: one that is refused, or whose option is text, neither waits for a stdin nor takes it from the next command.
def _own_stdin() -> dict:
    """This process's stdin to its end, or why it cannot be read."""
    if sys.stdin is None:
        return {"error": [kvi.STDIN_CLOSED]}
    try:
        return {"b64": base64.b64encode(sys.stdin.buffer.read()).decode()}
    except OSError as exc:
        return {"error": list(exc.args)}


def _callers_stdin(wire: BinaryIO, ask: str) -> str:
    """On the board's home: the text of the caller's stdin, decoded as this process's own would be. A connection that
    breaks off is an error, never a shorter text."""
    print(ask, file=sys.stderr, flush=True)
    line = wire.readline()
    if not line.endswith(b"\n"):
        raise OSError("the connection to the caller ended before its stdin did")
    answer = json.loads(line)
    if "error" in answer:
        raise OSError(*answer["error"])
    _stdin_holds(base64.b64decode(answer["b64"]))
    return sys.stdin.read()


def _send_piped(pointer: Pointer, payload: dict) -> int:
    """:func:`_send` of one ``hermes kanban`` call that gets this process's stdin if it asks. The time limit does not
    run while that stdin is read; it does while the request or the stdin is sent, for a home may stop taking them."""
    ask = uuid.uuid4().hex
    proc = subprocess.Popen([*SSH, pointer.ssh, f"{pointer.remote_cmd} kanban coordinator serve-piped"],
                            stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    to_home, said = proc.stdin, proc.stderr
    assert to_home is not None and said is not None      # PIPE

    ended_by_limit = threading.Event()

    def give_up() -> None:
        ended_by_limit.set()
        proc.kill()

    def tell(message: dict) -> threading.Timer:
        limit = threading.Timer(CALL_S, give_up)
        limit.daemon = True
        limit.start()
        with contextlib.suppress(BrokenPipeError):      # the home is gone: its exit code says so
            to_home.write(json.dumps(message).encode() + b"\n")
            to_home.flush()
        return limit

    limit = tell({**payload, "ask": ask})
    try:
        for line in said:
            text, asked, _ = line.decode("utf-8", "replace").partition(ask)
            if text and sys.stderr is not None:
                with contextlib.suppress(OSError):
                    print(text, end="", file=sys.stderr, flush=True)
            if asked:
                limit.cancel()
                limit = tell(_own_stdin())
        code = proc.wait(CALL_S)
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        limit.cancel()
    if ended_by_limit.is_set():     # said after the kill: a stderr nobody reads must not hold the kill up
        with contextlib.suppress(OSError):
            print(f"kanban: {pointer.home} did not answer within {CALL_S} s; it may have run the call", file=sys.stderr,
                  flush=True)
    return code


def kanban_entry(args: argparse.Namespace) -> int:
    """``hermes kanban``: the coordinator's own verbs here, a board verb where the board is."""
    action = getattr(args, "kanban_action", None)
    if action == "coordinator":
        return run(args)
    pointer = away()
    if pointer is None or not action or action in LOCAL_VERBS:
        from hermes_cli.kanban import kanban_command
        return kanban_command(args)
    from hermes_cli import kanban
    from hermes_cli.kanban_read import is_read
    refusal = _not_forwarded(pointer, action, reads=is_read(args))
    try:
        files = [] if refusal else _carried(args)
    except (OSError, MoveRefused) as exc:
        refusal = f"{action}: {exc}"
    if refusal:
        print(f"kanban: {refusal}", file=sys.stderr)
        return MOVING_EXIT if pointer.state == MOVING else 1
    argv = sys.argv[sys.argv.index("kanban") + 1:] if "kanban" in sys.argv else []
    payload = {"argv": argv, **_caller(kanban._caller_session_id()), "files": files, "typed": kvi._typed_in_agent_shell()}
    code = _send_piped(pointer, payload) if kvi.names_stdin(args) else _send(pointer, "serve", payload, capture=False).returncode
    if code == 255:     # ssh's own exit code: no connection, or one that broke off
        print(f"kanban: board {getattr(args, 'board', None) or 'default'}: {pointer.line()}; `ssh {pointer.ssh}` ended "
              f"with 255, so its home gave no answer to `kanban {action}` (it may not have run)", file=sys.stderr)
    return code


def tool_door(name: str, handler: Callable[..., str]) -> Callable[..., str]:
    """A ``kanban_*`` tool handler that answers from the board's home when the board is not here."""
    @wraps(handler)
    def door(args: dict, **kw: Any) -> str:
        try:
            pointer = away()
        except (OSError, ValueError, RuntimeError):
            pointer = None      # no kanban home to read a pointer from (an isolated test, a refused root): as before
        if pointer is None:
            return handler(args, **kw)
        from tools.registry import tool_error
        refusal = _not_forwarded(pointer, reads=name in READ_TOOLS)
        if refusal:
            return tool_error(f"{name}: {refusal}")
        if name == "kanban_attach" and str(args.get("path") or "").strip() and not args.get("content_base64"):
            from tools.kanban_attach_source import Unreadable, path_as_bytes
            try:        # the path is a file of THIS side: its bytes go, under the digest the caller gave
                args = path_as_bytes(args, kw.get("task_id"))
            except Unreadable as exc:
                return tool_error(f"kanban_attach: {exc}")
        from tools.kanban_tools import caller_sessions
        session, vouched = caller_sessions(args)
        caller = _caller(session)
        caller["env"]["HERMES_SESSION_ID"] = session
        done = _send(pointer, "serve-tool", {"name": name, "args": args, "task_id": kw.get("task_id"), **caller,
                                             "sessions": vouched}, capture=True)
        if done.returncode:
            return tool_error(f"{name}: the board's home {pointer.home} did not answer (rc {done.returncode}): "
                              f"{done.stderr.strip()[-300:]}")
        return done.stdout.strip().splitlines()[-1] if done.stdout.strip() else tool_error(f"{name}: empty answer")
    return door


def _with_file(argv: list, option: str, token: str, landed: str) -> list:
    """``argv`` with the one argument that names the file: ``option``'s value (argparse takes a shortened name too), or
    without an option the last positional. The same text elsewhere, a title or a ``--name``, stays."""
    out = list(argv)
    for n in range(len(out) - 1, -1, -1):
        name, joined, value = out[n].partition("=")
        before = out[n - 1] if n else ""
        if option and joined and value == token and name.startswith("--") and option.startswith(name):
            out[n] = f"{name}={landed}"
        elif out[n] == token and (option.startswith(before) and before.startswith("--") if option
                                  else before == "--" or "=" in before or not before.startswith("--")):
            out[n] = landed
        else:
            continue
        break
    return out


def _serve(payload: dict) -> int:
    """On the board's home: run one forwarded ``hermes kanban`` call as the caller made it."""
    _as_caller(payload)
    with tempfile.TemporaryDirectory(prefix="kanban-forwarded-") as tmp:
        argv = list(payload["argv"])
        for n, sent in enumerate(payload.get("files") or ()):
            if "error" in sent:
                kvi.NOT_SENT[sent["path"]] = OSError(*sent["error"])
                continue
            landed = Path(tmp) / str(n) / Path(sent["name"]).name      # its own name: `attach` stores the basename
            landed.parent.mkdir()
            landed.write_bytes(base64.b64decode(sent["b64"]))
            here = ("@" if sent["option"] in AT_PATH_FLAGS else "") + str(landed)
            argv = _with_file(argv, sent["option"], sent["token"], here)
        # A caller of a version before `serve-piped` has read its stdin already and sent it with the request.
        return _serve_argv(argv, base64.b64decode(payload.get("stdin") or ""))


def _serve_piped() -> int:
    """:func:`_serve` of a call whose verb may ask for the caller's stdin."""
    fd = os.dup(0)
    wire = open(fd, "rb")
    payload = json.loads(wire.readline())
    kvi.stdin_text = partial(_callers_stdin, wire, payload["ask"])
    return _serve(payload)


def _stdin_holds(data: bytes) -> None:
    with tempfile.TemporaryFile() as piped:
        piped.write(data)
        piped.seek(0)
        os.dup2(piped.fileno(), 0)


def _serve_argv(argv: list, stdin: bytes) -> int:
    _stdin_holds(stdin)     # no child of the verb gets the connection as its stdin
    sys.argv = ["hermes", "kanban", *argv]
    from hermes_cli import main as cli
    return int(cli.main() or 0)


def _serve_tool(payload: dict) -> int:
    """On the board's home: run one forwarded ``kanban_*`` tool call and print its answer as the last line."""
    _as_caller(payload)
    import tools.kanban_tools  # registers the toolset
    from tools import kanban_external_session as external
    from tools.registry import registry, tool_error
    entry = registry.get_entry(str(payload["name"]))
    kw = {"task_id": payload["task_id"]} if payload.get("task_id") else {}
    with contextlib.redirect_stdout(sys.stderr):
        if entry is None or entry.toolset != "kanban":
            answer = tool_error(f"{payload['name']} is not a board tool")
        elif kanban_identity.external_server and not external.enabled():
            answer = tool_error(external.OFF_MESSAGE)       # the asking computer reads its own switch, not this one
        else:
            answer = entry.handler(dict(payload["args"]), **kw)
    print(answer)
    return 0


# -- readers inside a long-lived process ------------------------------------------------------------------------------

_ANSWER_BY: ContextVar[float] = ContextVar("kanban_answer_by", default=math.inf)


@contextlib.contextmanager
def answer_by(deadline: float) -> Iterator[None]:
    """Inside, no :func:`at_home` call waits past ``deadline`` (``time.monotonic()``), and none starts after it: one
    limit for a caller that asks several times."""
    token = _ANSWER_BY.set(deadline)
    try:
        yield
    finally:
        _ANSWER_BY.reset(token)


def at_home(reader: str, pointer: Optional[Pointer] = None, /, **kwargs: Any) -> Any:
    """The answer of ``READERS[reader]`` run on the board's home. Raises :class:`KanbanBoardAway` when the home cannot be
    asked (the board is moving, this computer has no route) or does not answer; nothing is read from the copy here."""
    pointer = pointer or away()
    if pointer is None:
        raise ValueError(f"at_home({reader}): the board is on this computer")
    if pointer.state == MOVING or not pointer.ssh:
        raise KanbanBoardAway(pointer.line())
    typed = reader.startswith("slash") and kvi._typed_in_agent_shell()
    left = _ANSWER_BY.get() - time.monotonic()
    if left <= 0:
        raise KanbanBoardAway(f"{pointer.line()}; {reader} was not sent: the calls before it used up its time")
    limit = NOTIFY_S if reader.startswith("notify-") else READER_S.get(reader, CALL_S)
    try:
        done = _send(pointer, "serve-reader", {"reader": reader, "kwargs": kwargs, "env": _forwarded_env(), "typed": typed,
                                                "chats": _caller_chats(kwargs.get("session_id"))},
                     capture=True, timeout=min(limit, left))
    except subprocess.TimeoutExpired as exc:    # the home may have run it: for the caller, an answer that was lost
        raise HomeUnanswered(f"{pointer.line()}; it did not answer {reader} within {exc.timeout:.0f} s") from None
    except OSError as exc:                      # ssh did not start (no file handle, no process slot): not asked
        raise KanbanBoardAway(f"{pointer.line()}; {reader} could not be sent: {exc}") from None
    if done.returncode or not done.stdout.strip():
        raise KanbanBoardAway(f"{pointer.line()}; it did not answer {reader} (rc {done.returncode}): "
                              f"{done.stderr.strip()[-300:]}")
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except ValueError:
        raise KanbanBoardAway(f"{pointer.line()}; its answer to {reader} cannot be read") from None


def slash_created_here(rest: str, **kw: Any) -> list:
    """``hermes_cli.kanban.run_slash`` on this computer, as ``[text, id of the card a create made or None]``."""
    from hermes_cli import kanban
    from hermes_cli.kanban_output import with_created
    return with_created(partial(kanban.run_slash, rest, **kw))


def run_slash(rest: str, **kw: Any) -> str:
    """``/kanban <rest>`` typed in a chat or the CLI: the text of :func:`run_slash_created`."""
    return run_slash_created(rest, **kw)[0]


def run_slash_created(rest: str, *, session_id: Optional[str] = None, chat_admin: Optional[bool] = None,
                      chat_admin_key: Optional[str] = "allow_admin_from", host_paths: bool = True) -> tuple[str, Optional[str]]:
    """``/kanban <rest>``: :func:`slash_created_here`, or the same on the board's home when the board is away. The verbs sent are those of :data:`FORWARDED_VERBS`, as for ``hermes kanban``. ``(text, card id)``: the id
    of the card a ``create`` made, None for anything else, a refusal included whatever its text repeats."""
    from hermes_cli import kanban
    pointer = away()
    action = kanban.slash_action(rest) if pointer is not None else None
    if pointer is None or action is None or action == "coordinator" or action in LOCAL_VERBS:    # None: help, usage error
        return tuple(slash_created_here(rest, session_id=session_id, chat_admin=chat_admin,
                                        chat_admin_key=chat_admin_key, host_paths=host_paths))
    # First: what is refused for the board's sake is refused in a terminal too, so no terminal command is named.
    from hermes_cli.kanban_read import READ_ACTIONS
    refusal = _not_forwarded(pointer, action, reads=action in READ_ACTIONS and action != "placement-holds")
    if refusal:
        return f"kanban: {refusal}", None
    # Only the text goes: a path in it would be opened on the board's home, where it is another file or none.
    files = _named_files(kanban._slash_parser()[0].parse_args(kanban._slash_tokens(rest)))
    if files:
        return (f"kanban: {action}: {', '.join(files.values())} is a file of this computer and /kanban sends only "
                f"its text to the board's home ({pointer.home}), so nothing was sent. In a terminal here, "
                f"`hermes kanban {action} ...` carries the file."), None
    from hermes_cli.kanban_slash_surface import WEB_CHAT, slash_surface
    surface = slash_surface()               # read where the chat is: the home's own process has no surface
    if chat_admin is None and surface == WEB_CHAT:
        chat_admin, chat_admin_key = False, None
    try:
        return tuple(at_home("slash-created", pointer, rest=rest, surface=surface,
                             session_id=session_id or kanban._caller_session_id(), chat_admin=chat_admin,
                             chat_admin_key=chat_admin_key, **({} if host_paths else {"host_paths": False})))
    except KanbanBoardAway as exc:
        return f"kanban: {exc}", None


def _plugins_dir() -> Path:
    # Where the loader takes bundled plugins from: a packaged install keeps them outside the project root.
    from hermes_cli.plugin_identity import bundled_plugins_dir
    return bundled_plugins_dir().resolve()


def board_route_class(plugin_file: str, mount: str, this_computer: tuple, not_sent: tuple = ()) -> type:
    """The route class of a dashboard plugin's board router. While the board is away, a request is answered by the
    same router on the board's home; paths under ``this_computer`` (relative to ``mount``) are about the computer the
    dashboard runs on and stay here. A path matching one of the ``not_sent`` patterns reads the board and writes a
    file where it runs: away from the board it is refused (409), never run on either computer."""
    from fnmatch import fnmatchcase
    from fastapi.responses import JSONResponse, Response
    from fastapi.routing import APIRoute
    file, plugins = Path(plugin_file).resolve(), _plugins_dir()
    # Never a raise at import: a file the home cannot be asked for by name still serves the board while it is here.
    rel = file.relative_to(plugins).as_posix() if plugins in file.parents else ""

    class BoardRoute(APIRoute):
        def get_route_handler(self) -> Callable:
            local = super().get_route_handler()

            async def handler(request: Any) -> Any:
                path = request.scope["path"]
                path = path[path.find(mount):] if mount in path else mount + path
                sub = path[len(mount):]
                if _served or away() is None:
                    return await local(request)
                if any(fnmatchcase(sub, pattern) for pattern in not_sent):   # first: a board may be named like a local path
                    home = away()
                    return JSONResponse({"detail": f"{home.line() if home else 'the board is away'}; {sub} writes a "
                                                   "file on the computer that holds the board, so it is not sent "
                                                   "there. Run it on that computer."}, status_code=409)
                if any(sub == p or sub.startswith(p + "/") for p in this_computer):
                    return await local(request)
                if not rel:
                    return JSONResponse({"detail": f"the board is away and {file} is not below the bundled plugins "
                                                   f"directory {plugins}, so its home cannot be asked"}, status_code=503)
                session = getattr(request.state, "session", None)
                who = {a: str(getattr(session, a, "") or "") for a in ("provider", "display_name", "user_id")} if session else None
                ask = {"rel": rel, "mount": mount, "method": request.method, "path": path, "query": request.url.query,
                       "content_type": request.headers.get("content-type", ""), "session": who,
                       "body": base64.b64encode(await request.body()).decode()}
                try:
                    got = await asyncio.to_thread(lambda: at_home("plugin-request", **ask))
                except KanbanBoardAway as exc:
                    return JSONResponse({"detail": str(exc)}, status_code=503)
                return Response(base64.b64decode(got["body"]), status_code=got["status"], headers=got["headers"])
            return handler
    return BoardRoute


def _plugin_request(rel: str, mount: str, method: str, path: str, query: str, content_type: str, session: Optional[dict],
                    body: str) -> dict:
    """On the board's home: one HTTP request through the ``router`` of the plugin file ``rel`` (under plugins/),
    mounted at ``mount``. ``session`` is the login the asking dashboard verified."""
    import importlib.util
    from types import SimpleNamespace
    from fastapi import FastAPI
    plugins = _plugins_dir()
    file = (plugins / rel).resolve()
    if plugins not in file.parents or file.name != "plugin_api.py":
        raise ValueError(f"{rel} is not a dashboard plugin's plugin_api.py")
    spec = importlib.util.spec_from_file_location("board_home_" + re.sub(r"\W", "_", rel), file)
    if spec is None or spec.loader is None:
        raise ValueError(f"{rel} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module         # pydantic resolves the body models' annotations through it
    spec.loader.exec_module(module)
    app = FastAPI()
    app.include_router(module.router, prefix=mount)
    raw = base64.b64decode(body)
    headers = [(b"content-length", str(len(raw)).encode()), *([(b"content-type", content_type.encode())] if content_type else [])]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": query.encode(), "root_path": "", "headers": headers,
             "client": ("127.0.0.1", 0), "server": ("board-home", 80),
             "state": {"session": SimpleNamespace(**session)} if session else {}}
    got: dict = {"status": 500, "headers": {}, "body": b""}
    inbox = [{"type": "http.request", "body": raw, "more_body": False}]

    async def receive() -> dict:
        if not inbox:       # the caller is still there: a disconnect would cancel a file or stream being sent
            await asyncio.Event().wait()
        return inbox.pop()

    async def send(message: dict) -> None:
        if message["type"] == "http.response.start":
            got["status"] = message["status"]
            got["headers"] = {k.decode("latin-1"): v.decode("latin-1") for k, v in message.get("headers", ())
                              if k.lower() != b"content-length"}
        elif message["type"] == "http.response.body":
            got["body"] += message.get("body", b"")
    asyncio.run(app(scope, receive, send))
    return {**got, "body": base64.b64encode(got["body"]).decode()}


def board_events(board: Optional[str], cursor: Optional[int], conn: Optional[sqlite3.Connection] = None) -> list:
    """``[new cursor, events]`` of a board's ``task_events`` after ``cursor`` (None: the current tail, no events), for
    the dashboard's event stream. Read on the board's home when the board is away, else on ``conn``."""
    if conn is None and not _served and away() is not None:
        return at_home("events", board=board, cursor=cursor)
    from hermes_cli import kanban_db_notify as kbn
    return kbn.board_events_after(cursor, board=board, conn=conn)


def board_live(board: str) -> bool:
    """Whether the named board exists and is not archived, for the dashboard's event stream. Asked of the board's
    home when the board is away: the copy here does not know a board made, archived or removed since the move.
    Raises :class:`KanbanBoardAway` when the home cannot be asked."""
    if not _served and away() is not None:
        return bool(at_home("board-live", board=board))
    from hermes_cli import kanban_db as kb
    # The archive tombstone is a board.json too, so existence alone is not liveness.
    return kb.board_exists(board) and not kb.board_archived(board, kb.read_board_metadata(board))


def _serve_reader(payload: dict) -> int:
    """On the board's home: run one reader's question and print its answer as the last line."""
    import importlib
    pointer = away()
    if pointer is not None:     # the board moved on from here: what this computer holds is an old copy
        print(f"kanban: {pointer.line()}; a forwarded call is not forwarded again", file=sys.stderr)
        return 1
    _as_caller({k: payload.get(k) for k in ("env", "typed", "chats")})
    module, _, name = READERS[str(payload["reader"])].partition(":")
    route = contextlib.nullcontext()
    if payload["reader"] in ("slash", "slash-created"):
        from gateway.session_context import scoped_session_key

        # _forwarded_env already carries the invoking route, not the remote process's turn.
        route = scoped_session_key(os.environ.get("HERMES_SESSION_KEY", ""))
    with route, contextlib.redirect_stdout(sys.stderr):
        answer = getattr(importlib.import_module(module), name)(**payload["kwargs"])
    print(json.dumps(answer))
    return 0


# -- the verbs ----------------------------------------------------------------------------------------------------

def _answer(args: argparse.Namespace) -> dict:
    root, action, token = _home(), args.coordinator_action, getattr(args, "token", "") or ""
    if action == "status":
        return status(root)
    if action == "fit":
        return fit(root, token)
    if action == "recover":
        with steps.within(steps.ASK_S):
            return recover(root, ssh=getattr(args, "ssh", "") or "", remote_cmd=getattr(args, "remote_cmd", "") or "")
    if action == "consent" and getattr(args, "giver", ""):
        why = guard.stranger(root, _pointer_file(root), args.giver, getattr(args, "origin", "") or "")
        if why:
            raise MoveRefused(why)
        return {"agreed": True}
    if action in ("consent", "files-out", "pack"):
        if action == "consent" or getattr(args, "over_ssh", False):
            agreed = guard.consent(root, to=getattr(args, "to_home", "") or "")
        if action == "consent":
            return agreed
    if action == "files-out":
        from hermes_cli import kanban_home_files
        return kanban_home_files.bundle(root)
    if action == "files-in":
        from hermes_cli import kanban_home_files
        sent = getattr(args, "sent", None)
        return kanban_home_files.stage(root, token, sent if sent is not None else json.loads(sys.stdin.readline()))
    if action == "reaches":
        return reaches(args.ssh, args.remote_cmd, args.home)
    if action == "pack":
        route = {"ssh": getattr(args, "reach", "") or "", "remote_cmd": getattr(args, "remote_cmd", "") or "",
                 "to_root": getattr(args, "to_root", "") or "", "mover": json.loads(getattr(args, "mover", "") or "{}")}
        return pack(root, final=bool(getattr(args, "final", False)), token=token, route=route,
                    release_running=bool(getattr(args, "release_running", False)), to_home=getattr(args, "to_home", "") or "")
    if action == "unpack":
        return unpack(root, token)
    if action == "settle":
        return settle(root, token)
    if action == "asking":
        return asking(root, token)
    if action == "point":
        return point(root, state=args.state, home=getattr(args, "home", "") or "", ssh=getattr(args, "ssh", "") or "",
                     remote_cmd=getattr(args, "remote_cmd", "") or "", epoch=int(getattr(args, "epoch", 0) or 0), token=token,
                     origin=getattr(args, "origin", "") or "", not_moved=bool(getattr(args, "not_moved", False)),
                     giver=getattr(args, "giver", "") or "")
    return move(MovePlan(to=args.to, remote_cmd=args.remote_cmd, reach=args.reach or "", no_route=args.no_route,
                         release_running=args.release_running, stop_cmd=args.stop_cmd or "",
                         start_cmd=args.start_cmd or "", start_first=bool(getattr(args, "start_first", False)),
                         also=tuple(args.also or ())))


_SERVES = {"serve": _serve, "serve-tool": _serve_tool, "serve-reader": _serve_reader}


def run(args: argparse.Namespace) -> int:
    global _served
    action = getattr(args, "coordinator_action", None) or "status"
    args.coordinator_action = action
    if action == "serve-piped":
        _served = True
        return _serve_piped()
    if action in _SERVES:
        _served = True
        return _SERVES[action](json.loads(sys.stdin.readline()))
    args.over_ssh = True            # a step sent as a command: a move typed on this computer calls `_answer` itself
    from hermes_cli.env_loader import launch_environ
    # the token of the caller, never the one this computer's own .env put here
    guard.take_token_from({"operator_token": launch_environ().get(steps.OPERATOR_TOKEN)} if action == "move" else
                          json.loads(sys.stdin.readline()) if getattr(args, "operator_token_on_stdin", False) else {})
    try:
        print(json.dumps(_answer(args), indent=2 if action == "move" else None))
    except (MoveRefused, KanbanBoardAway, OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as exc:
        print(f"kanban coordinator {action}: {exc}", file=sys.stderr)
        return 1
    return 0
