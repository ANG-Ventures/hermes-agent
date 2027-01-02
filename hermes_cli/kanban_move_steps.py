"""One step of a board move on one of its two ends, and how long the move waits for it (t_305dfc48).

The board is closed to writes for part of a move (``kanban_coordinator.move``), and a connection that hangs must not
keep it closed. Three things bound that:

- a dead link ends by itself: every ssh of a move carries a connect limit and keepalives (:data:`LINK`), about 60 s;
- everything between the old home's close and the question to the new one shares :data:`CLOSED_S`. At its end the move
  gives up and the old home writes again. An old home that cannot be told so opens itself at that time
  (``kanban_move_guard.reopen``): until it was told :func:`kanban_coordinator.asking`, no other home can have the board;
- the new home has :data:`TAKE_S` to answer that it took the board, and is then asked for :data:`ASK_S` over fresh
  connections whether it did. Its yes leaves it the home, its no opens the old one. When the new home is this computer
  there is no connection and a disk may stall instead: the same limits hold (:func:`_waited`), and it is asked once;
- an old home that was told :func:`kanban_coordinator.asking` does not open itself any more, so it is told that the move
  is over for :data:`ASK_S` too, over fresh connections (:func:`_reopen`).

What no limit can end: the link stays dead until :data:`ASK_S` is over, from the moment the old home was told that the new
one is about to be asked. If the new home took the board it is the home and writes; otherwise neither writes until both
can be reached (``coordinator recover``). Opening the old one on a guess would make two homes of the first case.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import os
import shlex
import shutil
import sqlite3
import subprocess
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, Sequence

LINK = ("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
        "-o", "ControlMaster=no", "-o", "ControlPath=none")       # a shared connection that hung would serve every later step
STEP_S = 3600              # one step on one end while the board is open: a backup of every database, the checks
COPY_S = 6 * 3600          # one rsync pass while the board is open; the first one carries every attachment
CLOSED_S = 600             # the old home closed and the new one not asked yet: final copies, their transfer
TAKE_S = 300               # the new home's answer to "take the board": it checks every copy and puts them in place
ASK_S = 300                # asking one end again over fresh connections: did it take the board, is it told
ASK_ONCE_S = 60            # one of those questions
ASK_PAUSE_S = 5            # between two of them
TELL_S = 120               # telling one computer where the board is now
TICK_S = 240               # the last pack waits so long, board still open, for a dispatcher tick to hand the board back
STUCK_S = TAKE_S + 2 * ASK_S      # no move is still at work so long after the old home was told that the new one is asked
OPERATOR_TOKEN = "KANBAN_OPERATOR_TOKEN"
WAITED = frozenset({"unpack", "settle"})      # steps of the new home that are waited for so long and no longer, also on this computer
GATED = frozenset({"consent", "files-out", "pack"})      # asked of the home that gives the board: sent with the operator's token

_until: ContextVar[float] = ContextVar("kanban_move_until", default=math.inf)


class MoveRefused(RuntimeError):
    """The move stopped before the new home took the board."""


class NoAnswer(MoveRefused):
    """A step whose answer did not come back: it may have run."""


class MoveUnsettled(MoveRefused):
    """The move stopped and one end was not told how it ended: ``coordinator recover`` concludes it."""


LOST = (MoveRefused, OSError, ValueError, subprocess.SubprocessError)      # what a step that did not work raises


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
        raise NoAnswer(f"{what} gave no answer within {wait:.0f} s") from None


def _waited(run: Callable[[], dict], what: str, limit: float) -> dict:
    """``run()`` on this computer, waited for like a step on another one: a thread stuck in a disk call cannot be ended,
    so past the limit it is left behind and its answer is unknown. Only for steps that hold the new home's lock
    (``kanban_coordinator._taking``): the question that follows waits for the one left behind, and a process that ends
    under it is the kill they are made for."""
    from agent.memory_provider import spawn_context_thread
    wait, answer, failed = left(limit), [], []
    if not wait:
        raise MoveRefused(f"{what} was not started: the steps before it used up the time")

    def work() -> None:
        try:
            answer.append(run())
        except BaseException as exc:        # health: allow BLE001 -- raised again below, in the thread that waits
            failed.append(exc)
    worker = spawn_context_thread(work, name=f"kanban-move {what}")
    worker.start()
    worker.join(wait)
    if failed:
        raise failed[0]
    if not answer:
        raise NoAnswer(f"{what} gave no answer within {wait:.0f} s")
    return answer[0]


# What a home must still know after a power cut: where the board is, and what it told or answered the other home.

def _to_disk(path: Path) -> None:
    """``path``, a file or a directory, out of every cache. An error is raised: what is not on disk is not said."""
    import fcntl
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
        if hasattr(fcntl, "F_FULLFSYNC"):       # macOS: fsync alone leaves it in the drive's own cache
            with contextlib.suppress(OSError):      # a network drive has no such call
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    finally:
        os.close(fd)


def write_on_disk(path: Path, text: str) -> None:
    """``path`` replaced whole by ``text``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    _to_disk(tmp)
    os.replace(tmp, path)
    _to_disk(path.parent)


def add_on_disk(path: Path, line: str) -> None:
    with open(path, "a", encoding="utf-8") as fh:  # windows-footgun: ok (appends)
        fh.write(line + "\n")
    _to_disk(path)
    _to_disk(path.parent)


def drop_on_disk(path: Path) -> None:
    if path.exists():
        path.unlink()
        _to_disk(path.parent)


def keep_whole(files: dict, kept: Path) -> None:
    """``{file: its place below kept}`` into the directory ``kept``, which is there with all of them or not at all. One
    that is there already is left alone. The files stay where they are too (a hard link, or a copy from another disk)."""
    if kept.is_dir():
        return
    part = kept.with_name(f"{kept.name}.part")
    for source, place in files.items():
        (part / place).parent.mkdir(parents=True, exist_ok=True)
        (part / place).unlink(missing_ok=True)      # of a try that died here: nothing had left its place yet
        try:
            os.link(source, part / place)
        except OSError:
            shutil.copy2(source, part / place)
            _to_disk(part / place)
    part.mkdir(parents=True, exist_ok=True)
    os.rename(part, kept)
    _to_disk(kept.parent)


# What a board's rows say about the computer they were written on, and whether the board changed after its last copy.

CARRIED = ("kanban/attachments/", "kanban/boards/")      # below a home: the attachment files a move copies
HASHED_ROWS = 50_000       # a table with more rows is told apart by its count and newest row: 12 s for a whole board, 5 s so


def below(path: str, known: Sequence) -> Optional[str]:
    """The place below the kanban home that ``path`` names, by the first of ``known`` (:func:`spellings`) it lies in."""
    for there, rel in known:
        if path.startswith(there.rstrip("/") + "/"):
            return f"{rel}/{path[len(there.rstrip('/')) + 1:]}".lstrip("/")
    return None


def spellings(root: Path) -> list:
    """``[directory, its place below the home]``, the deepest first: the home as it is named, and every directory of
    the board's files by the path it resolves to. A row holds the resolved one, so a home or a board directory that is a
    link (a big disk) is found in its rows only by this."""
    known = [[str(root), ""]]
    boards = root / "kanban" / "boards"
    homes = [*sorted(boards.glob("*")), *sorted(boards.glob("_archived/*"))]
    for place in (root, root / "kanban", root / "kanban" / "attachments", boards, *homes, *(b / "attachments" for b in homes)):
        rel, real = str(place.relative_to(root)).removeprefix("."), str(place.resolve())
        if place.is_dir() and below(real + "/", known) != rel + "/" * bool(rel):
            known = sorted([*known, [real, rel]], key=lambda k: -len(k[0]))
    return known


def not_carried(root: Path, dbs: Sequence[Path], known: Sequence = ()) -> dict:
    """``{"rows", "such_as"}`` of the attachment rows whose file a move does not copy: outside this home, or below it
    where no board keeps files. On the new home they would open nothing. ``known``: the home's :func:`spellings`, when
    ``root`` holds copies of its databases. Each row is named with its board: the numbers of two boards are alike."""
    from hermes_cli.sqlite_safe_read import connect_tracked
    known, found = known or spellings(root), []
    for db in dbs:
        with contextlib.closing(connect_tracked(db)) as conn:
            conn.execute("PRAGMA query_only = ON")
            found += [f"{db.relative_to(root)}: {task} attachment {row}: {path}"
                      for row, task, path in conn.execute("SELECT id, task_id, stored_path FROM task_attachments")
                      if not (below(path or "", known) or "").startswith(CARRIED)]
    return {"rows": len(found), "such_as": found[:3]}


def prints(db: Path) -> dict:
    """``{table: text}`` that an edit in place changes too, for every table with rows but SQLite's and Litestream's own
    (its copy of this file writes there): the row count, the newest rowid and a hash of the content; of a table with more
    than :data:`HASHED_ROWS` rows that is not the cards', a hash of its newest row."""
    from hermes_cli.sqlite_safe_read import connect_tracked
    out = {}
    with contextlib.closing(connect_tracked(db)) as conn:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")           # one state of the database for all tables
        for name, sql in conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall():
            conn.text_factory = bytes       # text that is not UTF-8 is content like any other
            if name.startswith(("sqlite_", "_litestream_")) or str(sql).upper().startswith("CREATE VIRTUAL"):
                continue
            table = '"' + name.replace('"', '""') + '"'
            rows, newest = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], ""
            with contextlib.suppress(sqlite3.OperationalError):     # a table WITHOUT ROWID has none
                newest = conn.execute(f"SELECT MAX(rowid) FROM {table}").fetchone()[0]
            digest = hashlib.blake2b(digest_size=8)
            whole = name == "tasks" or rows <= HASHED_ROWS
            if whole or newest != "":
                for row in conn.execute(f"SELECT * FROM {table}" + ("" if whole else f" WHERE rowid = {newest}")):
                    digest.update(repr(row).encode("utf-8", "surrogatepass"))
            if rows:
                out[name] = f"{rows}/{newest}/{digest.hexdigest()}"
    return out


class End:
    """One end of a move: this computer (``ssh`` empty) or one reached by ssh."""

    def __init__(self, ssh: str = "", remote_cmd: str = "hermes"):
        self.ssh, self.remote_cmd = ssh, remote_cmd

    def call(self, *argv: str, sent: Optional[dict] = None) -> dict:
        """``sent``: what the verb reads from its stdin (``files-in``)."""
        if not self.ssh:
            from hermes_cli.kanban_coordinator import _answer
            here = argparse.Namespace(coordinator_action=argv[0], sent=sent, **_flags(argv[1:]))
            return _waited(lambda: _answer(here), f"here: {argv[0]}", STEP_S) if argv[0] in WAITED else _answer(here)
        # on stdin: an argument is read by every user there. Never to a computer that only follows or takes the board
        if argv[0] in GATED and "--giver" not in argv and os.environ.get(OPERATOR_TOKEN):
            argv, sent = (*argv, "--operator-token-on-stdin"), {"operator_token": os.environ[OPERATOR_TOKEN]}
        cmd = f"{self.remote_cmd} kanban coordinator {shlex.join(argv)}"
        done = _step([*LINK, self.ssh, cmd], f"{self.ssh}: {argv[0]}", STEP_S,
                     stdin="" if sent is None else json.dumps(sent) + "\n")
        if done.returncode:
            # 255 is ssh's own: no connection, or one that broke off
            raise (NoAnswer if done.returncode == 255 else MoveRefused)(f"{self.ssh}: {argv[0]} failed (rc {done.returncode}): {done.stderr.strip()[-600:]}")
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


def _openrsync(end: End) -> bool:
    """Whether ``rsync`` there is macOS's own."""
    with contextlib.suppress(*LOST):
        ask = [*LINK, end.ssh, "rsync --version"] if end.ssh else ["rsync", "--version"]
        return "openrsync" in _step(ask, f"{end.ssh or 'here'}: rsync --version", ASK_ONCE_S).stdout
    return False


def _rsync(src: End, dst: End, src_dir: str, dst_dir: str, *, rules: tuple = (), staged: bool = False, first: bool = False) -> None:
    """``src_dir``'s content into ``dst_dir``. Attachments are never deleted on the far side: a file is written once,
    and a home that had the board before may hold files the other never saw. A staging directory becomes the same as
    the source, compared by content: two snapshots a second apart can have one size and one mtime. ``first``: the board
    is in use, and a file may vanish while it is read. GNU rsync answers 24 to that; macOS's own has no such answer and
    says 23, as for any file it could not send. The last pass sends such a file or fails."""
    src.shell(f"mkdir -p {shlex.quote(src_dir)}")
    dst.shell(f"mkdir -p {shlex.quote(dst_dir)}")
    argv = ["rsync", "-a", "--copy-dirlinks", "-e", " ".join(LINK), *rules, *(["--delete", "--ignore-times"] if staged else []),
            src.at(src_dir + "/"), dst.at(dst_dir + "/")]
    done = _step(argv, f"rsync of {src_dir}", COPY_S)
    vanished = done.returncode == 24 or done.returncode == 23 and first and (_openrsync(src) or _openrsync(End()))
    if done.returncode and not vanished:
        raise MoveRefused(f"rsync of {src_dir} failed (rc {done.returncode}): {done.stderr.strip()[-600:]}")


def _copy(src: End, dst: End, src_root: str, dst_root: str, token: str, kept: Sequence[str] = (), *,
          first: bool = False) -> None:
    """Everything waits in the move's staging directory for :func:`unpack`, so a move that is refused leaves nothing
    on the new home and writes over nothing there. An attachment the new home already has (it had the board before)
    is not sent again, nor are the archives the last pack ``kept`` from the first one."""
    from hermes_cli.kanban_coordinator import BOARD_ATTACHMENTS, BOARD_FILES, STAGING, _inbox
    inbox = str(_inbox(Path(dst_root), token))
    _rsync(src, dst, f"{src_root}/kanban/attachments", f"{inbox}/attachments", first=first,
           rules=(f"--compare-dest={dst_root}/kanban/attachments",))
    _rsync(src, dst, f"{src_root}/kanban/boards", f"{inbox}/boards", first=first,
           rules=(f"--compare-dest={dst_root}/kanban/boards", *BOARD_ATTACHMENTS))
    _rsync(src, dst, f"{src_root}/kanban/boards", f"{inbox}/boards", rules=BOARD_FILES, staged=True, first=first)
    _rsync(src, dst, f"{src_root}/kanban/{STAGING}/out", f"{inbox}/db", staged=True,
           rules=tuple(f"--exclude=/{name}" for name in kept))      # an excluded file is not deleted there either


def _tell(end: End, *pointer: str) -> dict:
    """Tell one computer where the board is (``kanban_coordinator.point``)."""
    with within(TELL_S):
        return end.call("point", *pointer)


def _again(ask: Callable[[], dict], lost: tuple, once: float = ASK_ONCE_S, *, far: bool = True) -> dict:
    """``ask()``, over a fresh connection until :data:`ASK_S` is over when it raises one of ``lost``: the connection that
    hung or broke says nothing about the next. Nothing waits past that, the last question included. Asked at least once,
    and only once when no connection is in it (not ``far``)."""
    until = time.monotonic() + (ASK_S if far else 0)
    with within(max(ASK_S, once)):
        while True:
            try:
                with within(once):
                    return ask()
            except lost:
                if time.monotonic() + ASK_PAUSE_S >= until:
                    raise
                time.sleep(ASK_PAUSE_S)   # health: allow HX002 -- a wait for a link to come back, bounded by ASK_S


def _ask(dst: End, token: str) -> dict:
    """Whether the new home took the board of move ``token``."""
    return _again(lambda: dst.call("settle", "--token", token), LOST, far=bool(dst.ssh))


def _asking(src: End, token: str) -> dict:
    """Tell the old home that the new one is about to be asked (``kanban_coordinator.asking``). Told twice is told once,
    so an answer that was lost is asked for again; a refusal is not."""
    return _again(lambda: src.call("asking", "--token", token), (NoAnswer,), far=bool(src.ssh))


def _reopen(src: End, *back: str) -> dict:
    """Tell the old home that the move is over and it has the board. Over connections also when it is this computer: it
    asks the new home itself before it opens (``kanban_coordinator.point``)."""
    return _again(lambda: src.call("point", *back), LOST, TELL_S)
