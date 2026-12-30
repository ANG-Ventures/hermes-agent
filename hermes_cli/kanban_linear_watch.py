"""``hermes kanban linear-watch``: start a Linear board's ordinary sync seconds after something changed (t_adeb35a1).

One owner-side process for every board the board owner's config writes ``linear``. It decides only WHEN a sync runs:
every send and every import is ``hermes kanban linear-sync --board <slug>`` in a child process, under that board's own
sync lock. It sends one read to Linear itself (:data:`CHANGED`) and writes to no board.

* **Out.** Each :data:`TICK_S` it reads every board's capture revision. When that moved, it lets :data:`SETTLE_S` pass for
  more writes and starts a sync if a card can be sent.
* **In.** Each :data:`ASK_S` one request asks which issues of all those teams changed since the newest change seen. A
  changed issue starts the board whose id map holds it; an unknown one starts every board of its team.
* **Spacing.** Starts on one board are at least :data:`SPACING_S` or :data:`SPACING_RUNS` run lengths apart, whichever is
  longer. What changes during a run, our own sends included, gets one more run after it: that run also reads a person's
  edit made between the first run's poll and its sends.
* **Left over.** ``linear-sync`` also exits 0 when the quota or a comment limit held a card back. :data:`LEFT_S` after a
  good run the board is looked at once more, without a request, and synced again while a card can still be sent.
* **Outage.** After a failed or refused question no sync starts until one is answered; then every board with something
  to send runs. The question keeps the quota reserve ``linear-sync`` keeps, so what pauses its sends pauses this too.
  ``kanban-linear-sync-tick.py`` (hermes-home) stays the safety net: it syncs any board whose last sync was not good,
  retries, does the periodic full check and owns every page. This process never pages.
* **Files**, in ``kanban_home()/state``: ``kanban-linear-watch.lock`` (one instance), ``kanban-linear-watch.json`` (what
  the tick reads; ids, times and exit codes only) and two off switches, either one present: exit 0.
  ``kanban-linear-watch.off`` stops this process alone, ``kanban-linear-sync.off`` the tick's syncs too. So does the
  kill file of the whole backend (:mod:`hermes_cli.kanban_linear_switch`); a board switched off alone is let go of.
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from hermes_cli import kanban_backend_setting as kbs
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_linear_out as lo
from hermes_cli import kanban_linear_quota as lq
from hermes_cli import kanban_linear_rebuild as klr
from hermes_cli import kanban_linear_switch as lsw
from hermes_cli import kanban_linear_transport as lt
from hermes_cli import linear_client as lc
from hermes_cli import process_identity as pi
from hermes_cli.config_backend import config_cache_version_or_none

NAME = "kanban-linear-watch"
TICK_S = 0.5
SETTLE_S = 1.0
ASK_S, ASK_MAX_S = 10.0, 60.0
ASK_TIMEOUT_S = 10.0
SPACING_S, SPACING_RUNS = 15.0, 3
LEFT_S = 60.0   # as often as the tick syncs a board on its own
SYNC_TIMEOUT_S = 240.0   # the tick's own limit for one board
MAX_RUNS = 4
FIRST = 50
FIRST_LOOK = "-PT2M"   # a duration counts back from Linear's clock, so a wrong local clock hides nothing
TIMED_OUT = "timeout"
# orderBy updatedAt lists the newest first (https://linear.app/developers/pagination).
CHANGED = ("query IssuesChanged($teams: [ID!], $since: DateTimeOrDuration!, $first: Int!) { issues(first: $first,"
           " orderBy: updatedAt, filter: { team: { id: { in: $teams } }, updatedAt: { gte: $since } }) {"
           " nodes { id updatedAt team { id } } pageInfo { hasNextPage } } }")


class NotAnswered(Exception):
    """The question got no answer; ``wait``: the seconds Linear asked for, else 0."""

    def __init__(self, why: str, wait: float = 0.0) -> None:
        super().__init__(why)
        self.wait = wait


@dataclass
class Board:
    slug: str
    team: Optional[str]                    # None: no longer a Linear board; dropped once its sync ended
    path: Optional[Path] = None            # its board file; resolving it costs more than reading it, so once per open
    conn: Optional[sqlite3.Connection] = None
    file: Optional[tuple] = None           # (device, inode) of the open file: a restored board is opened again
    revision: Optional[int] = None         # now; None: no readable enrolled board file, so never started here
    handled: Optional[int] = None          # the revision taken before the last sync, or before nothing was to send
    moved_at: Optional[float] = None       # when ``revision`` was first seen past ``handled``
    rung: bool = False                     # Linear changed, or an outage ended: start without a local change
    look_at: Optional[float] = None        # when to look for cards the last good sync left unsent
    sync: Any = None                       # the :class:`Sync` under way
    started: float = 0.0
    killed: bool = False
    not_before: float = float("-inf")
    report: dict = field(default_factory=lambda: {"last_start_at": None, "last_length_s": None, "last_exit": None,
                                                  "last_good_at": None})
    started_at: float = 0.0                # wall time, for the report

    def close(self) -> None:
        if self.conn is not None:
            self.conn.close()
        self.path = self.conn = self.file = self.revision = None


def state_path(suffix: str) -> Path:
    return kb.kanban_home() / "state" / f"{NAME}.{suffix}"


def switched_off() -> bool:
    off = state_path("off")
    return off.exists() or off.with_name("kanban-linear-sync.off").exists() or lsw.killed()


class Sync:
    """One board's ``linear-sync`` in a process group of its own, which dies with this process however that ends."""

    def __init__(self, slug: str) -> None:
        argv, env = kbd._module_hermes_argv(), dict(os.environ)
        kbd._propagate_module_import_root(argv, env)
        # Its output is not kept: a failed board is synced again by the tick, which reports it.
        self.proc = pi.spawn_owned([*argv, "kanban", "linear-sync", "--board", slug], purpose="linear-sync", env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def poll(self) -> Optional[int]:
        code = self.proc.poll()
        if code is not None:
            pi.release_process_group_once_empty(self.proc.pid, proc=self.proc, timeout=0)
        return code

    def kill(self) -> None:
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)  # windows-footgun: ok -- POSIX only: main() needs fcntl
        except (ProcessLookupError, PermissionError):
            pass   # it ended by itself (macOS answers EPERM for a group of zombies)


def linear_boards() -> dict[str, dict]:
    """slug -> settings of every board written ``linear`` with a complete ``kanban.linear`` entry. Raises when the
    config cannot be read: an unreadable file must not look like "no Linear board"."""
    section = kbs._board_owner_kanban_section()
    boards = (section.get("backend") or {}).get("boards") if isinstance(section.get("backend"), dict) else None
    found = {slug: kbs._linear_entry(section, slug) for slug in (boards if isinstance(boards, dict) else ())
             if isinstance(slug, str) and kbs._entry(section, slug) == (kbs.SET, kbs.LINEAR)}
    return {slug: entry for slug, entry in found.items() if entry is not None}


def something_to_send(conn: sqlite3.Connection) -> bool:
    """``linear-sync``'s own local filter: some card has an unconfirmed revision and no conflict holds it."""
    cards = {card for touched in klr.unconfirmed(conn).values() for card in touched}
    return any(lo.sendable(conn, card) for card in sorted(cards))


class Watch:
    def __init__(self, *, spawn: Callable = Sync, clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time) -> None:
        self.spawn, self.clock, self.wall = spawn, clock, wall
        self.home, self.state = kb.kanban_home(), state_path("json")
        self.boards: dict[str, Board] = {}
        self.config: Any = ""                 # the version of the config file and of the switch at the last read
        self.post: Callable = lc.http_post
        self.token_source: Any = None
        self.ask_at = float("-inf")
        self.failures = 0                     # questions in a row without an answer; > 0: no sync is started
        self.error = ""
        self.since: Optional[str] = None      # the newest updatedAt seen
        self.seen: dict[str, str] = {}        # issue id -> the updatedAt that already rang

    # --- config -----------------------------------------------------------------------------------------------
    def load(self) -> None:
        """The boards of the config file that are on, read again when that changed. Raises when it cannot be read."""
        version = config_cache_version_or_none(self.home / "config.yaml"), lsw.version()
        if version == self.config:
            return
        self.config = version
        found = linear_boards()
        for slug, entry in found.items():
            self.boards.setdefault(slug, Board(slug, None)).team = entry["team_id"]
        for slug, board in self.boards.items():
            if slug not in found:
                board.team = None
        if found and self.token_source is None:
            unbound = lt.build(next(iter(found.values())))   # the credentials, read the way linear-sync reads them
            self.post, self.token_source = unbound.post, unbound.token_source

    # --- one round --------------------------------------------------------------------------------------------
    def step(self) -> bool:
        """One round; False when no Linear board is left to watch."""
        try:
            self.load()
        except lt.TransportRefused:
            raise
        except Exception as exc:   # health: allow BLE001 -- a half-written file; the boards stay until it changes again
            print(f"{NAME}: config not read, boards unchanged: {type(exc).__name__}", file=sys.stderr, flush=True)
        now = self.clock()
        for board in list(self.boards.values()):
            self.reap(board, now)
            if board.team is None and board.sync is None:
                board.close()
                del self.boards[board.slug]
                continue
            self.read_revision(board, now)
        if not self.boards:
            return False
        if now >= self.ask_at:
            self.ask()
        if not self.failures:
            self.start_due()
        self.write_state()
        return True

    def reap(self, board: Board, now: float) -> None:
        if board.sync is None:
            return
        rc = board.sync.poll()
        if rc is None:
            if not board.killed and now - board.started >= SYNC_TIMEOUT_S:
                board.killed = True
                board.sync.kill()
            return
        self.ended(board, TIMED_OUT if board.killed else rc, now - board.started)

    def ended(self, board: Board, code: Any, length: float) -> None:
        board.sync = None
        board.not_before = board.started + max(SPACING_S, SPACING_RUNS * length)
        board.report.update(last_start_at=board.started_at, last_length_s=round(length, 1), last_exit=code)
        if code == 0:   # after any other code the tick syncs the board
            board.report["last_good_at"] = board.started_at
            board.look_at = self.clock() + LEFT_S

    def read_revision(self, board: Board, now: float) -> None:
        try:
            path = board.path or kb.kanban_db_path(board.slug)
            st = path.stat()
            if board.file != (st.st_dev, st.st_ino):
                board.close()
                board.path, board.conn = path, kbc.connect(path, readonly=True)
                board.conn.execute("PRAGMA busy_timeout=200")   # one busy board must not hold up the others
                board.file = (st.st_dev, st.st_ino)
            enrolled = cap.enrollment(board.conn) if board.conn else None
            board.revision = enrolled.revision if enrolled else None
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            board.close()   # no board file, or not readable now: tried again next round
        if board.revision is None or board.revision == board.handled:
            board.moved_at = None
        elif board.moved_at is None:
            board.moved_at = now

    # --- Linear changed? --------------------------------------------------------------------------------------
    def ask(self) -> None:
        teams = sorted({b.team for b in self.boards.values() if b.team and not lsw.off(b.slug)})
        if not teams:
            return
        try:
            nodes, more = self.changed(teams)
        except NotAnswered as exc:
            self.failures += 1
            self.error = str(exc)
            self.ask_at = self.clock() + max(min(ASK_MAX_S, ASK_S * 2 ** min(self.failures - 1, 10)), exc.wait)
            return
        self.ask_at = self.clock() + ASK_S
        if self.failures:
            self.failures, self.error = 0, ""
            for board in self.boards.values():   # the outage is over: whatever waited goes out now
                board.rung = board.rung or self.to_send(board)
        new = [n for n in nodes if self.seen.get(n["id"]) != n["updatedAt"]]
        for node in new:
            self.ring(node["id"], node["team"]["id"])
        if more and new and nodes[-1] is new[-1]:   # changes past this page: which boards they touch is unknown
            for board in self.boards.values():
                board.rung = True
        self.seen.update((n["id"], n["updatedAt"]) for n in new)
        self.since = max([self.since or "", *(n["updatedAt"] for n in new)]) or None
        self.seen = {iid: at for iid, at in self.seen.items() if at >= (self.since or "")}

    def changed(self, teams: list[str]) -> tuple[list[dict], bool]:
        """The one request; every failure is :class:`NotAnswered`, whose text names no token and no card."""
        quota = lq.Quota(self.token_source)   # shared by every process with these credentials
        until = quota.wait_until(lq.SYNC_RESERVE)
        if until:
            raise NotAnswered("quota: Linear takes no request now", until - lq.now())
        try:
            token = self.token_source()
            reply = lc.graphql(self.post, lt.LINEAR_API_URL, token, "IssuesChanged", CHANGED,
                               {"teams": teams, "since": self.since or FIRST_LOOK, "first": FIRST}, ASK_TIMEOUT_S)
        except lc.TokenPaced as exc:
            raise NotAnswered("token paced", exc.wait) from None
        except Exception as exc:   # health: allow BLE001 -- whatever the network raised, there is no reply
            raise NotAnswered(f"no reply ({type(exc).__name__})") from None
        quota.note(reply.headers)
        if reply.auth_failed:
            drop = getattr(self.token_source, "invalidate", None)
            if drop is not None:
                drop(token)
            raise NotAnswered("auth failed")
        if reply.limited:
            whole = "x-ratelimit-endpoint-name" not in reply.headers and not reply.paths   # else this query's own limit
            raise NotAnswered("rate limited", quota.refused(reply.headers) - lq.now() if whole
                              else lc.retry_after(reply.headers, 0.0))
        issues = (reply.data or {}).get("issues")
        if reply.error or not isinstance(issues, dict) or not isinstance(issues.get("nodes"), list):
            raise NotAnswered(f"no answer (HTTP {reply.status})")
        nodes = [n for n in issues["nodes"] if isinstance(n, dict) and isinstance(n.get("id"), str)
                 and isinstance(n.get("updatedAt"), str) and isinstance(n.get("team"), dict)]
        return nodes, bool((issues.get("pageInfo") or {}).get("hasNextPage"))

    def ring(self, issue: str, team: str) -> None:
        mates = [b for b in self.boards.values() if b.team == team]
        for board in [b for b in mates if self.holds(b, issue)] or mates:
            board.rung = True

    def holds(self, board: Board, issue: str) -> bool:
        """The board's id map names ``issue``, as itself (a native issue) or as the id it was derived from."""
        if board.conn is None:
            return False
        try:
            ids = (issue, str(uuid.UUID(issue, version=5)))
            return board.conn.execute("SELECT 1 FROM kanban_linear_out_sent WHERE kind = 'card' AND remote_id IN (?, ?)",
                                      ids).fetchone() is not None
        except (sqlite3.Error, ValueError):
            return False

    # --- start ------------------------------------------------------------------------------------------------
    def to_send(self, board: Board) -> bool:
        """True also when the board cannot be read now ("database is locked"): its sync finds out."""
        try:
            return board.conn is None or something_to_send(board.conn)
        except (sqlite3.Error, RuntimeError):
            return True

    def start_due(self) -> None:
        now = self.clock()
        due = [b for b in self.boards.values() if b.sync is None and b.team and b.revision is not None
               and now >= b.not_before and (b.rung or (b.moved_at is not None and now - b.moved_at >= SETTLE_S)
                                            or (b.look_at is not None and now >= b.look_at))]
        free = MAX_RUNS - sum(b.sync is not None for b in self.boards.values())
        for board in sorted(due, key=lambda b: b.not_before):   # the one that waited longest since its last run
            if free <= 0:
                return
            # The revision read this round is older than the check and the run: a write from here on is seen again.
            board.handled, board.moved_at, board.look_at = board.revision, None, None
            if not board.rung and not self.to_send(board):
                continue
            board.rung = False
            board.started, board.started_at, board.killed = now, self.wall(), False
            try:
                board.sync = self.spawn(board.slug)
            except OSError:
                self.ended(board, 127, 0.0)
                continue
            free -= 1

    def write_state(self) -> None:
        tmp = self.state.with_name(f".{self.state.name}.tmp")   # one writer: the instance lock is held
        tmp.unlink(missing_ok=True)   # left by a killed run; "x" then follows no symlink put there
        with open(tmp, "x", encoding="utf-8") as fh:
            json.dump({
                "heartbeat_at": self.wall(), "pid": os.getpid(), "paused": bool(self.failures), "error": self.error,
                "boards": {b.slug: {**b.report, "running": b.sync is not None} for b in self.boards.values()
                           if b.revision is not None},   # no row for a board not readable now: the tick syncs it
            }, fh, sort_keys=True)
        os.replace(tmp, self.state)

    def close(self) -> None:
        """A sync cut off here is like any other killed one: what it did not confirm stays pending."""
        for board in self.boards.values():
            if board.sync is not None:
                board.sync.kill()
            board.close()


def _stop(_signum, _frame) -> None:
    raise SystemExit(0)


def verb(_args: Any) -> int:
    from hermes_cli import kanban as kc

    refusal = ("kanban: linear-watch never ends; it runs from a shell or a service, not from chat" if kc.kvi.IN_SLASH.get()
               else kc._web_chat_child_refusal("linear-watch"))
    return kc._err(refusal, 2) if refusal else main()


def main() -> int:
    """Exit 0: off, or no Linear board; 1: another instance runs; 2: no config, no Linear login, or a symlinked lock."""
    import fcntl
    from hermes_cli import kanban_mirror_sender as kms

    if switched_off():
        return 0
    try:
        if not linear_boards():
            print(f"{NAME}: no Linear board is configured; nothing to watch")
            return 0
    except Exception as exc:   # health: allow BLE001 -- whatever the parser raised; its text may quote the file
        print(f"kanban: {NAME}: config not readable: {type(exc).__name__}", file=sys.stderr)
        return 2
    state_path("lock").parent.mkdir(parents=True, exist_ok=True)
    try:   # like the board sync lock: never truncated, and a symlink is refused, not followed
        fd = os.open(state_path("lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        print(f"kanban: {NAME}: lock not usable: {exc.strerror}: {state_path('lock')}", file=sys.stderr)
        return 2
    with os.fdopen(fd, "rb+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"kanban: {NAME}: another instance is running", file=sys.stderr)
            return 1
        signal.signal(signal.SIGTERM, _stop)
        watch = Watch()
        try:
            while not switched_off() and watch.step():
                time.sleep(TICK_S)
        except lt.TransportRefused:
            print(f"kanban: refused: missing {kms.ENV_CLIENT_ID} / {kms.ENV_CLIENT_SECRET}", file=sys.stderr)
            return 2
        except KeyboardInterrupt:
            pass
        finally:
            watch.close()
    return 0
