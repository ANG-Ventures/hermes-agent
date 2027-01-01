"""One step of a board move on one of its two ends, and how long the move waits for it (t_305dfc48).

The board is closed to writes for part of a move (``kanban_coordinator.move``), and a connection that hangs must not
keep it closed. Three things bound that:

- a dead link ends by itself: every ssh of a move carries a connect limit and keepalives (:data:`LINK`), about 60 s;
- everything between the old home's close and the question to the new one shares :data:`CLOSED_S`. At its end the move
  gives up and the old home writes again. An old home that cannot be told so opens itself at that time
  (``kanban_move_guard.reopen``): until it was told :func:`kanban_coordinator.asking`, no other home can have the board;
- the new home has :data:`TAKE_S` to answer that it took the board, and is then asked for :data:`ASK_S` over fresh
  connections whether it did. Its yes leaves it the home, its no opens the old one.

What no limit can end: the link stays dead from the moment the new home was asked until :data:`ASK_S` is over. If the new
home took the board it is the home and writes; if the question never reached it, neither writes until it can be asked
(``coordinator recover``). Opening the old one on a guess would make two homes of the first case.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import shlex
import subprocess
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator, Optional

LINK = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3")
STEP_S = 3600              # one step on one end while the board is open: a backup of every database, the checks
COPY_S = 6 * 3600          # one rsync pass while the board is open; the first one carries every attachment
CLOSED_S = 600             # the old home closed and the new one not asked yet: final copies, their transfer
TAKE_S = 300               # the new home's answer to "take the board": it checks every copy and puts them in place
ASK_S = 300                # asking it again whether it did, over fresh connections
ASK_ONCE_S = 60            # one of those questions
ASK_PAUSE_S = 5            # between two of them
TELL_S = 120               # telling one computer where the board is now
OPERATOR_TOKEN = "KANBAN_OPERATOR_TOKEN"
GATED = frozenset({"consent", "files-out", "pack", "unpack", "point"})      # sent with the operator's token, when there is one

_until: ContextVar[float] = ContextVar("kanban_move_until", default=math.inf)


class MoveRefused(RuntimeError):
    """The move stopped before the new home took the board."""


class MoveUnsettled(MoveRefused):
    """The move stopped and one end was not told how it ended: ``coordinator recover`` concludes it."""


@contextlib.contextmanager
def within(seconds: float) -> Iterator[None]:
    """Inside, no step is waited for past ``seconds`` from now, and none starts after that."""
    token = _until.set(min(_until.get(), time.monotonic() + seconds))
    try:
        yield
    finally:
        _until.reset(token)


def left(limit: float) -> float:
    """``limit``, or what :func:`within` still allows when that is less; never below 0."""
    return max(0.0, min(limit, _until.get() - time.monotonic()))


def _step(argv: list, what: str, limit: float, stdin: Optional[str] = None) -> subprocess.CompletedProcess:
    wait = left(limit)
    if not wait:
        raise MoveRefused(f"{what} was not started: the steps before it used up the time")
    try:
        return subprocess.run(argv, input=stdin, capture_output=True, timeout=wait, text=True, encoding="utf-8",
                              errors="replace", check=False)
    except subprocess.TimeoutExpired:
        raise MoveRefused(f"{what} gave no answer within {wait:.0f} s") from None


class End:
    """One end of a move: this computer (``ssh`` empty) or one reached by ssh."""

    def __init__(self, ssh: str = "", remote_cmd: str = "hermes"):
        self.ssh, self.remote_cmd = ssh, remote_cmd

    def call(self, *argv: str, sent: Optional[dict] = None) -> dict:
        """``sent``: what the verb reads from its stdin (``files-in``)."""
        if not self.ssh:
            from hermes_cli.kanban_coordinator import _answer
            return _answer(argparse.Namespace(coordinator_action=argv[0], sent=sent, **_flags(argv[1:])))
        if argv[0] in GATED and os.environ.get(OPERATOR_TOKEN):       # on stdin: an argument is read by every user there
            argv, sent = (*argv, "--operator-token-on-stdin"), {"operator_token": os.environ[OPERATOR_TOKEN]}
        cmd = f"{self.remote_cmd} kanban coordinator {shlex.join(argv)}"
        done = _step([*LINK, self.ssh, cmd], f"{self.ssh}: {argv[0]}", STEP_S,
                     stdin="" if sent is None else json.dumps(sent) + "\n")
        if done.returncode:
            raise MoveRefused(f"{self.ssh}: {argv[0]} failed (rc {done.returncode}): {done.stderr.strip()[-600:]}")
        return json.loads(done.stdout.strip().splitlines()[-1])

    def shell(self, command: str) -> None:
        argv = [*LINK, self.ssh, command] if self.ssh else ["/bin/sh", "-c", command]
        done = _step(argv, f"{self.ssh or 'here'}: `{command}`", STEP_S)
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


def _rsync(src: End, dst: End, src_dir: str, dst_dir: str, *, rules: tuple = (), staged: bool = False) -> None:
    """``src_dir``'s content into ``dst_dir``. Attachments are never deleted on the far side: a file is written once,
    and a home that had the board before may hold files the other never saw. A staging directory becomes the same as
    the source, compared by content: two snapshots a second apart can have one size and one mtime."""
    src.shell(f"mkdir -p {shlex.quote(src_dir)}")
    dst.shell(f"mkdir -p {shlex.quote(dst_dir)}")
    argv = ["rsync", "-a", "--copy-dirlinks", "-e", " ".join(LINK), *rules, *(["--delete", "--ignore-times"] if staged else []),
            src.at(src_dir + "/"), dst.at(dst_dir + "/")]
    done = _step(argv, f"rsync of {src_dir}", COPY_S)
    if done.returncode not in (0, 24):      # 24: a file vanished while it was read; the final pass runs with no writer
        raise MoveRefused(f"rsync of {src_dir} failed (rc {done.returncode}): {done.stderr.strip()[-600:]}")


def _copy(src: End, dst: End, src_root: str, dst_root: str, token: str) -> None:
    """Everything waits in the move's staging directory for :func:`unpack`, so a move that is refused leaves nothing
    on the new home and writes over nothing there. An attachment the new home already has (it had the board before)
    is not sent again."""
    from hermes_cli.kanban_coordinator import BOARD_ATTACHMENTS, BOARD_FILES, STAGING, _inbox
    inbox = str(_inbox(Path(dst_root), token))
    _rsync(src, dst, f"{src_root}/kanban/attachments", f"{inbox}/attachments",
           rules=(f"--compare-dest={dst_root}/kanban/attachments",))
    _rsync(src, dst, f"{src_root}/kanban/boards", f"{inbox}/boards",
           rules=(f"--compare-dest={dst_root}/kanban/boards", *BOARD_ATTACHMENTS))
    _rsync(src, dst, f"{src_root}/kanban/boards", f"{inbox}/boards", rules=BOARD_FILES, staged=True)
    _rsync(src, dst, f"{src_root}/kanban/{STAGING}/out", f"{inbox}/db", staged=True)


def _tell(end: End, *pointer: str) -> dict:
    """Tell one computer where the board is (``kanban_coordinator.point``)."""
    with within(TELL_S):
        return end.call("point", *pointer)


def _ask(dst: End, token: str) -> dict:
    """Whether the new home took the board of move ``token``, asked over a fresh connection until ``ASK_S`` is over:
    the one that hung or broke says nothing about the next."""
    until = time.monotonic() + (ASK_S if dst.ssh else 0)
    while True:
        try:
            with within(ASK_ONCE_S):
                return dst.call("settle", "--token", token)
        except (MoveRefused, OSError, ValueError, subprocess.SubprocessError):
            if time.monotonic() + ASK_PAUSE_S >= until:
                raise
            time.sleep(ASK_PAUSE_S)   # health: allow HX002 -- a wait for a link to come back, bounded by ASK_S
