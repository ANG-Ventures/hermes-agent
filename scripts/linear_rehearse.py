#!/usr/bin/env python3
# SCHEDULE: manual (the operator runs it on copied boards before a real Linear enrolment)
"""Rehearse a whole Linear enrolment of COPIED boards against an in-process fake provider: nothing leaves the machine.

HOME is a throwaway ``HERMES_HOME``: copied board files that are not enrolled now, a ``config.yaml`` that routes them to
``linear`` (each with ``recovery_checkpoint: true``, and ``withheld_texts: true`` where the real board will have it: without
it one refused text fails the rehearsal), and the host's secret stores (``secrets/op-cache``,
``state/secret-served``, ``config/secret-classes.json``; links are fine, they are only read). The copies are enrolled
and written to. Refused: a home that is live or that the shell itself uses (``HERMES_HOME``, ``HERMES_KANBAN_HOME``, the
directory of ``HERMES_KANBAN_DB``), a board file that lies outside HOME, a linked ``kanban.db*`` file, and a report path
that exists.

Per board, through the real CLI parser and the registered tool: ``linear-sync`` until nothing more is sent, a cold
``linear-sync --rebuild`` in a blank home that holds only the config and the checkpoint, then ``show`` of every included
card by CLI and by ``kanban_show``. A text the send filter refuses must be named by the checkpoint, the rebuild and
``show``, and everything else must come back exactly. When the checkpoint cannot be used, the rebuild runs again without
it, so the output also says what a host with no checkpoint would get back.

Output: counts, seconds, card ids, field names and refusal codes. Never a card's text. The transport's HTTP layer is
the fake, and an audit hook refuses (and counts) every socket connect, lookup or datagram and every child process
(plugin loading asks git for a version: refused too, and no failure).
The fake answers at once, so the seconds are this machine's own work; a real run adds the provider's reply time. It
refuses the 2,001st comment on an issue and the 201st new one in a minute, as Linear does; the syncs are a minute apart on
its clock, not on yours. The product's quota pacer reads that clock too, and its login has a key, so every sync and claim
shares one quota record, as the real ones do: a request over the quota fails the rehearsal. A sync that pauses for the
hourly request quota is no end: the syncs go on until none pauses, and the report says how many that took. When the 40th
still pauses, the board is NOT FINISHED (exit 3): what is not sent yet is no fault, so nothing compares its records, and
only what was measured on the way can still fail it. It does not go on past 40: a board that is not in Linear 40 minutes
after its first sync is a result to know, and with claims faster than the refill there is no end to wait for. Each board
starts with a full quota.

``--write-every S`` changes the board while it syncs, one write every S seconds (comments, titles, statuses, assignees,
new cards and links), until every card has the comments it will get. One more comment is written in each sync between its
last send and its checkpoint, however fast the sync is. The checkpoint has to confirm all the same
(``checkpoint_as_of: true``; a sync that paused for the quota may write none, nor one that a claim sent beside), and the
rebuild from it has to name each card that had a change Linear did not have yet.
A last sync with no writes has to send everything but the refused texts and what waits behind a refused card.

``--claims-per-hour N`` (with ``--write-every``) is the gateway beside those syncs: N claims an hour on the fake's clock,
from 4 threads in turn, through the claim door the dispatcher uses; those of the minute between two syncs come at the start
of the next one. The live default board had 96 an hour on average and 254 at its peak (7 days, 2026-12). Each claim takes
the next ready card, comments on it so that the claim has something to send, and gives the card back. The first sync
enrols the board and runs without claims; the syncs after it run with them until there were 40 claims of cards an earlier
sync had sent, and one more sync or more follows the last claim. The report then has the claims asked for and made an hour, tried, claimed and refused by code and how long they took,
the wait of each one refused ``linear_pending`` before and after a sync first left its card with nothing to send, and the
seconds of the syncs they ran beside; the requests and the fake's seconds of such a sync include theirs. The rehearsal fails on a claim over 10 s, on such a sync over 60 s, on a ``linear_pending``
refusal of a card that an earlier sync had left with nothing to send (unless the writers changed the card again during
its claim; the report counts those), and on a claim that writes the checkpoint, however fast: that reads the whole board
under its lock, and in a busy gateway it took minutes (2026-12-28). It also fails when the syncs run out before 40 claims
of cards an earlier sync had left with nothing to send (unless they ran out in a quota pause): raise N then.

A copy that was enrolled before and rolled back is enrolled again: the fake first gets what the earlier enrolment left in
Linear, made from the copy's id map (``linear_rehearse_earlier.py`` says what is made up). With ``reenrol_continues: true``
every one of those issues has to follow its card; without it a card closed since fails the rehearsal, and is named.
A copy that lacks something Linear holds (``could not be made``) fails at once: the fake would hold less than Linear does.
``--synthetic N`` needs no copy: it makes HOME, with 120 made-up active cards (``--cards M``: M of them), N comments on the first, a refused title
on the second, a refused comment on the fourth, and 2,000 closed cards. Its board has ``comment_parts: true``, so the
comments past the cap of an issue must be in Linear too, in further parts. ``--enrolled-before`` gives that board an
earlier enrolment, rolled back, and changes it since.

    <venv>/bin/python scripts/linear_rehearse.py HOME [--board SLUG ...] [--json REPORT.json]
    <venv>/bin/python scripts/linear_rehearse.py HOME --synthetic 2500 [--cards 3000] [--enrolled-before] --write-every 0.2
    <venv>/bin/python scripts/linear_rehearse.py HOME --write-every 4.3 --claims-per-hour 254

Exit 0: every check passed (refused texts are listed, and are no failure when every reader names them); 1: a check
failed; 2: refused to run; 3: NOT FINISHED, no check failed and at least one board was still waiting for the quota.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DENIED = frozenset({
    "socket.connect", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyaddr", "socket.getnameinfo", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
    "os.fork", "os.forkpty"})
MAX_SYNCS = 40   # per board; the loop ends earlier when nothing is pending or a run moved nothing more
NOT_FINISHED = 3   # the exit code
CLAIM_THREADS, CLAIMS_AFTER_SYNC = 4, 40   # 40: about the ready cards of the board that failed live on 2026-12-28
CLAIM_SECONDS, SYNC_SECONDS = 10.0, 60.0   # the most one claim, and one sync beside the claims, may take
AFTER_SYNC = f"{CLAIMS_AFTER_SYNC} claims or more came after their card's sync"
CONFIRMED_ALL = "every sync confirmed the checkpoint while the board was written"
KNOWN_OUTCOME, NO_CHECKPOINT = "no send of unknown outcome", "no claim wrote the checkpoint"
WAITED = f"no claim waited over {CLAIM_SECONDS:.0f} s"
NOT_PENDING = "no ready card refused linear_pending after its sync"
SYNTHETIC = """kanban:
  backend: {boards: {default: linear}}
  linear:
    boards:
      default:
        namespace: rehearsal-synthetic
        team_id: team-synthetic
        workspace_id: space-synthetic
        enrollment_profile: split
        send: deferred
        recovery_checkpoint: true
        checkpoint_as_of: true
        withheld_texts: true
        comment_parts: true
        reenrol_continues: true
        real_text: {approved_ref: "12345678901234567"}
        comment_attribution: {approved_ref: "12345678901234567", team_id: team-synthetic, namespace: rehearsal-synthetic}
"""
_CODE = re.compile(r"egress:[a-z_]+(?::[a-z_]+)?|[a-z]+(?:_[a-z]+)+|[A-Z][A-Za-z]*(?:Error|Refused)")
# A sync that stopped for Linear's request quota, or left cards for it: exit 0, and a later sync goes on.
_QUOTA = re.compile(r"^(?:poll: failed: )?quota paused |^quota: \d+ card\(s\) wait for a later run$", re.MULTILINE)


class Refused(Exception):
    """The rehearsal does not start."""


def deny_network() -> Counter:
    """Refuse every connection, lookup and child process of this interpreter from now on; the attempts by event."""
    tried: Counter = Counter()

    def hook(event: str, _args) -> None:
        if event in DENIED:
            tried[event] += 1
            raise PermissionError(f"linear_rehearse: {event} refused")

    sys.addaudithook(hook)
    return tried


class Login:
    """The made-up credentials. ``key`` names the product's quota record on disk, which every sync and claim then shares;
    without one each of them starts with an unknown quota and sends one request blind."""

    key = "rehearsal"

    def __call__(self) -> str:
        return "rehearsal"


class LogCount(logging.Handler):
    """Log lines are counted by logger, never printed: this process handles card text."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.seen: Counter = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        self.seen[f"{record.name}:{record.levelname}"] += 1


class Probe:
    """What the real run decides as it goes: the refusal of each key, and the seconds inside two of its steps. The
    ``writers`` get their turn before each checkpoint."""

    def __init__(self) -> None:
        self.refused: dict = {}
        self.unknown: set = set()   # (kind, key) sent with no reply, until Linear shows it
        self.seconds: dict = {}
        self.aside = 0   # checkpoints written on another thread than the syncs': by a claim
        self.writers: Writers | None = None

    def reset(self) -> None:
        self.refused, self.unknown, self.seconds, self.aside = {}, set(), {"enrol": [], "publish": []}, 0

    def install(self) -> None:
        from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo, kanban_linear_transport as lt
        judge, send, confirm = lo._refusal, lt.LinearTransport.send_batch, lo._confirm

        def refusal(conn, transport, rev):
            reason = judge(conn, transport, rev)
            if reason:
                self.refused[(rev.kind, rev.key)] = reason
            return reason

        def send_batch(transport, revs):
            with self._replies(transport, {(rev.kind, rev.key) for rev in revs}):
                failed, alias_error = send(transport, revs)
            self.refused.update({(revs[i].kind, revs[i].key): reason for i, reason in failed.items()})
            return failed, alias_error

        def confirmed(conn, rev, remote=None):
            confirm(conn, rev, remote)
            self.unknown.discard((rev.kind, rev.key))

        lo._refusal, lt.LinearTransport.send_batch = refusal, send_batch
        lo._confirm = confirmed   # ty: ignore[invalid-assignment]
        lo.enroll = self._timed("enrol", lo.enroll)
        cp.publish = self._after_a_write(self._timed("publish", cp.publish))

    @contextlib.contextmanager
    def _replies(self, transport, refs: set):
        """One send of ``refs``: are they ``unknown`` after it? Asked at the request, because ``linear-sync`` names no such
        send when the quota stops the read-back: it only counts the card as waiting."""
        from hermes_cli.kanban_linear_request import LinearError, QuotaPaced
        from hermes_cli.kanban_linear_transport import is_mutation
        request, lost = transport._request, []

        def asked(op, doc, variables):
            try:
                return request(op, doc, variables)
            except QuotaPaced:   # not sent, or refused as a whole: known
                raise
            except LinearError:
                lost.extend([op] * is_mutation(doc))
                raise

        transport._request = asked
        try:
            yield
        finally:
            del transport._request
            if lost:
                self.unknown |= refs

    def _timed(self, step: str, real):
        def call(*args, **kwargs):
            start = time.perf_counter()
            try:
                return real(*args, **kwargs)
            finally:
                self.seconds[step].append(time.perf_counter() - start)
        return call

    def _after_a_write(self, real):
        def call(*args, **kwargs):
            self.aside += threading.current_thread() is not threading.main_thread()
            if self.writers:
                self.writers.write_before_checkpoint()
            return real(*args, **kwargs)
        return call


class Writers(threading.Thread):
    """The board's own agents until :meth:`stop`: one write every ``every`` seconds, and one before each checkpoint. They
    retitle no card that a sync refused (``refused``, of :class:`Probe`): what is refused then holds for the whole run."""

    def __init__(self, board: str, every: float, refused: dict) -> None:
        super().__init__(daemon=True)
        from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_linear_out as lo
        self.every, self.halt, self.writes, self.failed = every, threading.Event(), 0, ""
        self.before_checkpoint, self.refused = 0, refused
        self.db = kb.kanban_db_path(board)
        with contextlib.closing(kbc.connect(self.db)) as conn:
            out = lo.excluded_cards(conn)
            cards = {tid: 0 for tid, in conn.execute("SELECT id FROM tasks WHERE status NOT IN ('done', 'archived', "
                                                     "'cancelled') ORDER BY id") if tid not in out}
            cards |= {tid: n for tid, n in conn.execute("SELECT task_id, COUNT(*) FROM task_comments GROUP BY task_id")
                      if tid in cards}
        self.cards = sorted(cards, key=lambda tid: -cards[tid])[:50]   # the busiest cards too

    def run(self) -> None:
        from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
        try:
            with contextlib.closing(kbc.connect(self.db)) as conn:
                while not self.halt.wait(self.every):
                    n, card = self.writes, self.cards[self.writes * 7 % len(self.cards)]
                    if n % 10 < 6:
                        kb.add_comment(conn, card, "rehearsal-writer", f"written during a sync, number {n}")
                    elif n % 10 == 6 and ("card", card) not in self.refused:
                        kb.edit_task(conn, card, title=f"retitled during a sync, number {n}")
                    elif n % 10 == 7:
                        new = kb.create_task(conn, title=f"made during a sync, number {n}")
                        with contextlib.suppress(ValueError):   # refused while a claim holds the card, as an agent's is
                            kb.link_tasks(conn, new, card, kind="derived-from")
                    else:
                        with kb.write_txn(conn):
                            conn.execute("UPDATE tasks SET status = CASE status WHEN 'ready' THEN 'todo' ELSE 'ready' END "
                                         "WHERE id = ? AND status != 'running'" if n % 10 == 8 else
                                         "UPDATE tasks SET assignee = 'lane-' || abs(random() % 9) WHERE id = ?", (card,))
                    self.writes += 1
        # health: allow BLE001 -- the report names its type and fails; its message could quote a card
        except Exception as exc:
            self.failed = type(exc).__name__

    def write_before_checkpoint(self) -> None:
        """In the sync's own thread, after its last send: the timed writes may all miss a fast sync."""
        from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
        if self.halt.is_set():
            return
        n = self.before_checkpoint
        try:
            with contextlib.closing(kbc.connect(self.db)) as conn:
                card = self.cards[n % len(self.cards)]
                kb.add_comment(conn, card, "rehearsal-writer", f"written before checkpoint {n}")
                with kb.write_txn(conn):   # the card's own change is then newer than its comments: those go first
                    conn.execute("UPDATE tasks SET assignee = 'lane-' || ? WHERE id = ?", (n, card))
            self.before_checkpoint += 1
        # health: allow BLE001 -- the report names its type and fails; its message could quote a card
        except Exception as exc:
            self.failed = type(exc).__name__

    def stop(self) -> None:
        self.halt.set()
        self.join()

    def report(self, syncs: list) -> dict:
        return {"writes": self.writes + self.before_checkpoint, "before_checkpoint": self.before_checkpoint,
                "failed": self.failed, "confirmed_syncs": sum(s["confirmed"] for s in syncs)}


class Claims:
    """The gateway's dispatcher from :meth:`start` to :meth:`stop`: ``per_hour`` claims an hour of ``clock``, the fake's,
    :data:`CLAIM_THREADS` threads in turn, through ``kanban_db.gated_claim``. A claimed card is released the way the
    dispatcher undoes a claim."""

    def __init__(self, board: str, per_hour: float, clock) -> None:
        from hermes_cli import kanban_db as kb
        self.db, self.halt, self.failed = kb.kanban_db_path(board), threading.Event(), ""
        self.per_hour, self.clock, self.began, self.hours = per_hour, clock, 0.0, 0.0
        # (card, whether an earlier sync had left it with nothing to send, seconds, refusal code, whether all it is
        # refused for was written during the claim)
        self.took: list = []
        self.synced: set = set()   # those cards; replaced whole, after a sync
        self.beside: list = []     # the seconds of each sync they ran beside
        self.lanes = [threading.Thread(target=self._lane, args=(n,), daemon=True) for n in range(CLAIM_THREADS)]

    def start(self) -> None:
        self.began = self.clock()
        for lane in self.lanes:
            lane.start()

    def stop(self) -> None:
        if self.lanes[0].ident and not self.halt.is_set():
            self.hours = (self.clock() - self.began) / 3600
        self.halt.set()
        for lane in self.lanes:
            if lane.ident:
                lane.join()

    def after_sync(self, conn, seconds: float) -> None:
        """A sync ended; the claims start after the first one, which enrols the board."""
        from hermes_cli import kanban_linear_rebuild as klr
        unsent_of = set().union(*klr.unconfirmed(conn).values())
        self.synced = self.synced | {tid for tid, in conn.execute("SELECT id FROM tasks WHERE status = 'ready'")} - unsent_of
        if self.lanes[0].ident:
            self.beside.append(seconds)
        else:
            self.start()

    def enough(self) -> bool:
        return bool(self.failed) or sum(took[1] for took in self.took) >= CLAIMS_AFTER_SYNC

    def _lane(self, n: int) -> None:
        from hermes_cli import kanban_db_connect as kbc
        try:
            with contextlib.closing(kbc.connect(self.db)) as conn:
                turn, due, lap = 0, self.began + n * 3600 / self.per_hour, CLAIM_THREADS * 3600 / self.per_hour
                while not self.halt.wait(min(0.05, max(0.0, due - self.clock()))):   # that clock jumps between two syncs
                    if self.clock() < due:
                        continue
                    due += lap
                    # the lane's own cards: no two claims of one card at a time, as in the dispatcher
                    ready = [tid for tid, in conn.execute(
                        "SELECT id FROM tasks WHERE status = 'ready' AND rowid % ? = ? ORDER BY id", (CLAIM_THREADS, n))]
                    if ready:
                        self.took.append(self._claim(conn, ready[turn % len(ready)]))
                        turn += 1
        # health: allow BLE001 -- the report names its type and fails; its message could quote a card
        except Exception as exc:
            self.failed = type(exc).__name__

    def _claim(self, conn, card: str) -> tuple:
        """One claim of ``card`` and its release: an entry of ``took``."""
        from hermes_cli import kanban_db as kb, kanban_db_dispatch as kd, kanban_linear_out as lo
        kb.add_comment(conn, card, "rehearsal-claimer", "written before a claim")
        written = conn.execute("SELECT revision FROM kanban_capture_meta").fetchone()[0]
        task, code, synced = None, "not_claimable", card in self.synced   # that code: not ready any more, or an undone parent
        start = time.perf_counter()
        try:
            task = kb.gated_claim(conn, card, kb.claim_task)
        except lo.LinearOutRefused as exc:
            code = exc.code
        seconds = time.perf_counter() - start
        if task:
            kb._release_claim_for_workspace_refusal(conn, card, kd.DispatchResult(), "released by the rehearsal",
                                                    expected_run_id=task.current_run_id)
        left = [generation for _, _, generation in lo.unconfirmed(conn, card)] if code == lo.REFUSE_PENDING else []
        return card, synced, seconds, "" if task else code, bool(left) and min(left) > written

    def report(self, checkpoints: int) -> dict:
        """``checkpoints``: how many the claims wrote, ``aside`` of :class:`Probe`."""
        from hermes_cli.kanban_linear_out import FLUSH_BUDGET_SECONDS, REFUSE_PENDING
        waits = sorted(took[2] for took in self.took) or [0.0]
        codes = Counter(took[3] for took in self.took if took[3])
        pending = {when: sorted(([took[0], took[2]] for took in self.took if took[1] == synced and took[3] == REFUSE_PENDING),
                                key=lambda refused: -refused[1]) for when, synced in (("before", False), ("after", True))}
        return {"asked_per_hour": self.per_hour, "hours": self.hours, "pending": pending, "flush_limit": FLUSH_BUDGET_SECONDS,
                "tried": len(self.took), "claimed": len(self.took) - sum(codes.values()), "refused": dict(sorted(codes.items())),
                "wait_p50": waits[len(waits) // 2], "wait_p95": waits[int(len(waits) * 0.95)], "wait_max": waits[-1],
                "after_its_sync": sum(took[1] for took in self.took), "changed_during": sum(took[4] for took in self.took),
                "pending_after_its_sync": sorted({card for card, synced, _, code, changed in self.took
                                                  if synced and code == REFUSE_PENDING and not changed}),
                "sync_seconds": self.beside, "checkpoints": checkpoints, "failed": self.failed}


def claim_checks(claims: dict, finished: bool = True) -> dict:
    """The verdicts on :meth:`Claims.report`. Nothing measured is no pass. A board that is not ``finished`` may have left
    too few cards with nothing to send, or none ready: that alone is no fault, and what was not measured has no verdict."""
    checks = {
        WAITED: (
            claims["tried"] > 0 and not claims["failed"] and claims["wait_max"] <= CLAIM_SECONDS),
        f"no sync ran over {SYNC_SECONDS:.0f} s while claims ran": (
            bool(claims["sync_seconds"]) and max(claims["sync_seconds"]) <= SYNC_SECONDS),
        NOT_PENDING: claims["after_its_sync"] > 0 and not claims["pending_after_its_sync"],
        NO_CHECKPOINT: claims["tried"] > 0 and not claims["checkpoints"],
        # the syncs may run out first: a small board syncs fast
        AFTER_SYNC: claims["after_its_sync"] >= CLAIMS_AFTER_SYNC}
    if finished:
        return checks
    idle = not (claims["tried"] or claims["failed"] or claims["checkpoints"])   # no card was ready
    unmeasured = {AFTER_SYNC} | ({NOT_PENDING} if not claims["after_its_sync"] else set()) | (
        {WAITED, NO_CHECKPOINT} if idle else set())
    return {name: ok for name, ok in checks.items() if name not in unmeasured}


def make_synthetic(home: Path, comments: int, launched: list, cards: int = 120) -> None:
    """A made-up home: one routed board, :data:`SYNTHETIC`. The second card's title is over the cap, so its comments wait
    behind it, and one comment of the fourth looks like a token: the send filter refuses both."""
    if home.exists() or any(root == home or root in home.parents for root in launched):
        raise Refused(f"{home} exists or is in a home this shell uses; --synthetic makes a new one")
    (home / "secrets" / "op-cache").mkdir(parents=True)
    (home / "config").mkdir()
    (home / "config" / "secret-classes.json").write_text("{}", encoding="utf-8")
    (home / "config.yaml").write_text(SYNTHETIC, encoding="utf-8")
    from hermes_cli import kanban_db as kb
    kb.init_db()
    active, closed = [f"t_{i:08x}" for i in range(cards)], [f"t_c{i:07x}" for i in range(2_000)]
    done = set(closed)
    counts = {card: 0 if n % 3 else n % 40 for n, card in enumerate(active)} | dict.fromkeys(closed, 3) | {active[0]: comments}
    counts[active[1]], over = 126, "a title over the cap " + "x" * 512
    with contextlib.closing(kb.connect()) as conn, kb.write_txn(conn):
        for card in counts:
            kb._insert_task_row(conn, {
                "id": card, "title": over if card == active[1] else f"synthetic card {card}",
                "status": "done" if card in done else "ready", "created_at": 0,
                "body": "## Made up\nsee https://example.com/a_b [draft]\n- one\n- two"})
        conn.executemany("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'lane-a', ?, ?)",
                         ((card, f"synthetic note {n} " + "x" * 300, 1_790_000_000 + n) for card, most in counts.items()
                          for n in range(most)))
        conn.execute("INSERT INTO task_comments (task_id, author, body, created_at) VALUES (?, 'lane-a', ?, 1790000000)",
                     (active[3], "synthetic token " + "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"))   # made up
        conn.executemany("INSERT INTO task_links (parent_id, child_id, kind) VALUES (?, ?, 'derived-from')",
                         [*zip(active[::5], active[1::5]), *zip(closed[:60], active[60:]), *zip(closed[100::2], closed[101::2])])


def launch_roots() -> list:
    """The board roots this shell itself uses, read before :func:`isolate`: no list of live roots has a custom home."""
    from hermes_constants import get_default_hermes_root
    roots = [get_default_hermes_root().expanduser().resolve()]
    if pinned := os.environ.get("HERMES_KANBAN_HOME", "").strip():
        roots.append(Path(pinned).expanduser().resolve())
    if pinned := os.environ.get("HERMES_KANBAN_DB", "").strip():
        roots.append(Path(pinned).expanduser().resolve().parent)
    return roots


def isolate(home: Path) -> None:
    """Point this process at ``home`` only, with no board pin, worker identity or Linear credential."""
    for name in list(os.environ):
        if name.startswith(("HERMES_KANBAN_", "HERMES_SESSION_", "KANBAN_MIRROR_")) or name == "OP_CACHE_DIR":
            del os.environ[name]
    os.environ.update(HERMES_HOME=str(home), HERMES_KANBAN_SANDBOX="1")


@contextlib.contextmanager
def at_home(home: Path):
    before = os.environ["HERMES_HOME"]
    os.environ["HERMES_HOME"] = str(home)
    try:
        yield
    finally:
        os.environ["HERMES_HOME"] = before


def verb(*argv: str) -> tuple[int, str, str]:
    """One ``hermes kanban`` command through the real parser: ``(exit code, stdout, stderr)``."""
    from hermes_cli import kanban as kc
    parser = kc.build_parser(argparse.ArgumentParser(prog="hermes", add_help=False).add_subparsers(dest="_top"))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = kc.kanban_command(parser.parse_args(argv))
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, out.getvalue(), err.getvalue()


def step(board: str, what: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {board}: {what}", file=sys.stderr, flush=True)


def not_confirmed(out: str) -> str:
    """Why a sync has no confirmed checkpoint, in its own words (ids and codes, no card text); '' when it has one."""
    if "checkpoint: confirmed" in out:
        return ""
    return next((line[12:312] for line in out.splitlines() if line.startswith("checkpoint: ")), "no checkpoint line")


def said(text: str) -> str:
    """The verb's own refusal line (``kanban: ...``): ids, counts and codes, no card text."""
    return next((line[:300] for line in text.splitlines() if line.startswith("kanban: ")), "")


def boards_of(home: Path, wanted: list, launched: list) -> dict:
    """``{board: settings}`` of the copies to rehearse; :class:`Refused` for anything live, enrolled or unrouted."""
    from hermes_cli import kanban_backend_setting as kbs, kanban_db as kb, kanban_db_connect as kbc
    from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo
    live = [*launched, *(root.resolve() for root in kb._production_kanban_roots())]

    def is_live(path: Path) -> bool:   # by file identity too: a case-insensitive volume has many spellings of one home
        return any(kb._rel_to_dir(path, root) is not None for root in live)

    if is_live(home):
        raise Refused(f"{home} is, or is inside, a live Hermes home (or one this shell uses); rehearse on copies")
    found = {}
    for board in wanted or sorted(kb.linear_backend_boards()):
        try:
            cfg = kbs.linear_enrollment(board, strict=True)
        except ValueError as exc:
            raise Refused(f"{board}: kanban.linear.boards.{board}.{exc}") from exc
        if cfg is None or not cfg.get("recovery_checkpoint"):
            raise Refused(f"{board}: needs kanban.backend.boards.{board}: linear and a complete "
                          f"kanban.linear.boards.{board} with recovery_checkpoint: true")
        db = kb.kanban_db_path(board)
        if not db.is_file():
            raise Refused(f"{board}: no copied board file at {db}")
        real = db.resolve()
        if is_live(real):
            raise Refused(f"{board}: {db} is in a live Hermes home (or one this shell uses); rehearse on a copy")
        if home not in real.parents:
            raise Refused(f"{board}: {db} is linked to another file; rehearse on a copy")
        # Opening a board writes the files beside it (init lock, journal), and every verb opens the default board too.
        for file in (*home.glob("kanban.db*"), *db.parent.glob("kanban.db*")):
            if file.is_symlink() or (file.is_file() and file.stat().st_nlink != 1):
                raise Refused(f"{board}: {file} is linked to another file; rehearse on a copy")
        with kbc.connect_closing(board=board, readonly=True) as conn:
            if lo._owner_row(conn) is not None:
                raise Refused(f"{board}: this copy is enrolled; the fake provider holds none of its records. Rehearse a "
                              "copy from before the enrolment, or from after its linear-unenrol")
            witness = cp._path(real)
            if not witness.is_file() and conn.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'kanban_linear_checkpoint_proof_%'"
                                                      ).fetchone():
                raise Refused(f"{board}: this copy was enrolled before with a checkpoint; copy {witness.name} too")
        found[board] = cfg
    if not found:
        raise Refused("no board in config.yaml is routed to linear")
    if len({cfg["workspace_id"] for cfg in found.values()}) != 1:
        raise Refused("the boards name different workspaces; rehearse one workspace at a time")
    return found


def local_records(conn) -> dict:
    """What Linear must end up holding, read from the board's own rows: ``{(kind, key): value}``, included cards only,
    without the comments past the cap of their card."""
    from hermes_cli import kanban_linear_out as lo, kanban_mirror_egress as eg
    out = lo.excluded_cards(conn)
    records = {("card", tid): (title, eg.strip_origin_stamp(body or ""), status, priority) for tid, title, body, status,
               priority in conn.execute("SELECT id, title, body, status, priority FROM tasks") if tid not in out}
    past = lo.comments_past_cap(conn)
    for cid, tid, body in conn.execute("SELECT id, task_id, body FROM task_comments UNION ALL SELECT comment_id, task_id, "
                                       "body FROM kanban_capture_retained WHERE comment_id NOT IN (SELECT id FROM task_comments)"):
        if ("card", tid) in records and str(cid) not in past.get(tid, ()):
            records[("comment", str(cid))] = (tid, body)
    for parent, child, kind in conn.execute("SELECT parent_id, child_id, COALESCE(kind, 'blocks') FROM task_links"):
        if ("card", parent) in records and ("card", child) in records:
            records[("link", f"{parent}>{child}")] = kind
    return records


def unsent_comments(conn, pending: dict) -> set:
    """The Linear ids of the comments among ``pending``, of :func:`unsent`. A comment goes out before the index that names
    it: when the quota ends between the two, Linear has it unnamed, and the next sync sends it again under the same id."""
    from hermes_cli import kanban_linear_transport as lt
    return {lt.linear_id(rid) for key, rid in conn.execute(
        "SELECT key, remote_id FROM kanban_linear_out_sent WHERE kind = 'comment'") if ("comment", key) in pending}


def provider_records(fake, settings: dict, waiting: set) -> dict:
    """The same shape, read from the fake's store and not through the transport. The boards share one fake: a board's
    records are those of its team and namespace. A stored text that is not what Linear makes of the source text is no
    match, and neither is a card with two issues or a comment that no index names, unless the board lists it as unsent
    (``waiting``, of :func:`unsent_comments`)."""
    from hermes_cli import kanban_linear_comment_index as ci, kanban_linear_out as lo, kanban_linear_transport as lt
    from hermes_cli import kanban_linear_part_wire as pw, kanban_linear_split_index as si
    from tests.hermes_cli.linear_fake import linear_markdown
    records, named = {}, set()
    unnamed = waiting | {   # and the pointers between parts, no kanban comments
        lt.linear_id(str(uuid.uuid5(lo._ID_NS, f"{iid}:pointer"))) for iid in fake.issues}

    def add_comments(issue, tid, index):
        for key, entry in (ci.decode(index, max_labels=ci.MAX_ENTRIES) if ci.is_encoded(index) else index).items():
            named.add(entry["id"])
            comment = fake.comments.get(entry["id"])
            records[("comment", key)] = (tid, comment["body"]) if comment and comment["issue"] == issue["id"] else None
        if any(c["id"] not in named and c["id"] not in unnamed for c in fake._comments_of(issue["id"])):
            records[("unnamed comment on", tid)] = ""

    for issue in fake.issues.values():
        if issue["team"] != settings["team_id"]:
            continue
        for url, attachment in issue["attachments"].items():
            meta = attachment["metadata"]
            if not url.startswith(f"{lt.URL_ROOT}{settings['namespace']}/") or meta["schema"] == si.PART_SCHEMA:
                continue
            if pw.is_record(meta):   # a further part of a card's comments: no card, no links
                add_comments(issue, meta["task_id"], meta["comments"])
                continue
            card, tid, index = meta.get("card") or {}, meta["task_id"], meta["comments"]
            if si.is_split(index):
                got = si.read(index, lambda n: issue["attachments"].get(si.part_url(url, n), {}).get(
                    "metadata", {}).get("part"), {})
                index = got[0] if got else {}   # a missing part: every comment of the card reads as absent
            shown = (issue["title"], issue["description"], issue["state"], issue["priority"])
            stored = (card.get("title"), linear_markdown(card.get("src")), f"state-{card.get('status')}",
                      lo.priority_bucket(card.get("priority")))
            records[("card", tid)] = ((card.get("title"), card.get("src"), card.get("status"), card.get("priority"))
                                      if shown == stored and ("card", tid) not in records else "issue and record differ")
            add_comments(issue, tid, index)
            for key, link in meta["links"].items():
                if not link.get("deleted"):
                    records[("link", key)] = (link.get("state") or {}).get("kind")
    return records


def differing(local: dict, remote: dict, pending: dict) -> list:
    """The records that are not ``pending`` and not the same on the board and in the fake."""
    return sorted(f"{kind} {key}" for kind, key in local.keys() | remote.keys()
                  if (kind, key) not in pending and local.get((kind, key)) != remote.get((kind, key)))


def not_rebuilt(pending: dict, remote: dict, witness: dict | None) -> set:
    """The cards a rebuild leaves out by design: changed and not in Linear at all, or sent with no read-back yet, which the
    checkpoint lists as unread."""
    from hermes_cli import kanban_linear_checkpoint as cp
    absent = {key for (kind, key), (_, codes) in pending.items() if kind == "card" and not codes and (kind, key) not in remote}
    return absent | set((witness or {}).get(cp.AS_OF, {"unread": {"cards": []}})["unread"]["cards"])


def code_of(reason: str) -> str:
    """The fixed code in a pending reason, without the id before it."""
    match = _CODE.search(reason.partition(": ")[2] or reason)
    return match.group(0) if match else "other"


def refusal_of(reason: str) -> tuple:
    """``(field, code)`` of a pending reason; the field is '' when it names none."""
    code, _, field = code_of(reason).rpartition(":")
    return (field, code) if ":" in code else ("", code_of(reason))


def unsent(conn, settings: dict, probe: Probe) -> dict:
    """``{(kind, key): (card, [(field, code), ...])}`` of what is still pending, the refused texts as the checkpoint reads
    them (remembered refusals too). No code: nothing in that record is refused, it waits for its card or a later sync."""
    from hermes_cli import kanban_db_capture as cap, kanban_linear_out as lo, kanban_linear_rebuild as klr
    from hermes_cli import kanban_linear_transport as lt
    pending = klr.unconfirmed(conn)
    if not pending:
        return {}
    transport, found = lt.build(settings).bind(conn), {}
    with lo.sr.one_store_reading():
        for ref in pending:
            kind, _, key = ref.partition(":")
            state = cap._state(conn, kind, key)
            card = key if kind == "card" else key.partition(">")[2] if kind == "link" else (state or {}).get("task_id")
            try:
                codes = [(field.partition(":")[0], code) for field, code, _ in (
                    transport.refused_texts(kind, key, state, True) if state and kind != "link" else [])]
            except lt.TransportRefused as exc:   # the secret stores cannot be read
                codes = [refusal_of(exc.code)]
            if not codes and (kind, key) in probe.refused:   # refused by size or by the provider, or no text
                field, code = refusal_of(probe.refused[(kind, key)])
                if kind == "card" or field not in lo.TEXT_FIELDS:   # else it is a text of its card, listed there
                    codes = [(field, code)]
            found[(kind, key)] = (card, codes)
    return found


def refused_cards(pending: dict) -> set:
    """The cards whose own title or body is refused: nothing of them is in Linear, a rebuild has a stub."""
    from hermes_cli import kanban_linear_out as lo
    return {key for (kind, key), (_, codes) in pending.items()
            if kind == "card" and any(field in lo.TEXT_FIELDS for field, _ in codes)}


def missing(conn, pending: dict, until: int) -> tuple[dict, set, set]:
    """What a rebuild from a checkpoint of board revision ``until`` has to name besides the refused texts, of
    :func:`unsent`'s ``pending``: ``{card with a refused title or body: {"comment": [ids], "link": [parents]}}`` of what
    waited behind it by then; the cards with any other change by then; and those with one at any time."""
    at = {(kind, key): rev for kind, key, rev in conn.execute("SELECT kind, key, generation FROM kanban_capture_dirty")}
    stubs, behind = refused_cards(pending), {}
    by_then, ever = set(), set()
    for (kind, key), (card, codes) in pending.items():
        then = at[(kind, key)] <= until
        if card in stubs and kind != "card" and not codes and then:
            behind.setdefault(card, {"comment": [], "link": []})[kind].append(
                int(key) if kind == "comment" else key.partition(">")[0])
        elif card not in stubs and not codes:
            ever.add(card)
            by_then |= {card} if then else set()
    return {card: {kind: sorted(ids) for kind, ids in waits.items()} for card, waits in behind.items()}, by_then, ever


def field_name(kind: str, key: str, field: str) -> str:
    """The field as ``linear-release-secret --field`` names it."""
    return f"{field or 'comment'}:{key}" if kind == "comment" else f"link {key}" if kind == "link" else field or "record"


def cold_rebuild(board: str, home: Path, blank: Path, fake, *, checkpoint: bool) -> dict:
    """``linear-sync --rebuild`` in ``blank``, which holds the config and (``checkpoint``) the witness, nothing else."""
    from hermes_cli import kanban_db as kb, kanban_linear_checkpoint as cp
    step(board, "cold rebuild" + ("" if checkpoint else " with no checkpoint"))
    witness = cp._path(cp.operational_path(kb.kanban_db_path(board)))
    blank.mkdir()
    shutil.copyfile(home / "config.yaml", blank / "config.yaml")
    with at_home(blank):
        dest = cp._path(kb.kanban_db_path(board))
        dest.parent.mkdir(parents=True, exist_ok=True)
        if checkpoint:
            shutil.copyfile(witness, dest)
        start, requests = time.perf_counter(), len(fake.http)
        rc, out, err = verb("--board", board, "linear-sync", "--rebuild")
    got = re.search(r"staged=(\d+) .*completeness=([a-z-]+);", out)
    return {"exit": rc, "seconds": time.perf_counter() - start, "requests": len(fake.http) - requests,
            "staged": int(got[1]) if got else 0, "completeness": got[2] if got else "unknown", "refusal": said(err),
            "named": sorted(list(m) for m in re.findall(r"^withheld text: (\S+) (\S+) ([a-z_:]+)", out, re.M)),
            "behind": {card: [int(comments), int(links)] for card, comments, links in re.findall(
                r"^withheld behind (\S+): comments=(\d+) links=(\d+)$", out, re.MULTILINE)},
            "unsent": sorted(re.findall(r"^  (t_[0-9a-f]+): ", out, re.M))}


def check_shows(board: str, blank: Path, local: dict, pending: dict, refused: list, behind: dict) -> dict:
    """``show`` of every included card in the rebuilt home, by CLI and by the worker tool; ids of the ones that are
    absent, differ between the two, or differ from the source board. ``pending`` is what Linear was never sent and
    ``refused`` the texts among it: such a comment must be absent, such a card a stub, and the card must name both, a
    stub also what waits ``behind`` it by id. A card that is pending with no refusal was written after its last send: it
    may be older there, or not there yet."""
    from tools import kanban_tools  # noqa: F401  (registers kanban_show)
    from tools.registry import registry
    comments: dict = {}
    for (kind, key), value in local.items():
        if kind == "comment" and (kind, key) not in pending:
            comments.setdefault(value[0], {})[int(key)] = value[1]
    names: dict = {}
    for tid, field, code in refused:
        names.setdefault(tid, []).append({"field": field, "code": code})
    step(board, "show of every included card")
    result: dict = {"cards": 0, "absent": [], "cli_worker_differ": [], "source_differ": []}
    start = time.perf_counter()
    with at_home(blank):
        for tid in sorted(key for kind, key in local if kind == "card"):
            result["cards"] += 1
            rc, out, _ = verb("--board", board, "show", tid, "--json")
            worker = json.loads(registry.dispatch("kanban_show", {"board": board, "task_id": tid}))
            newer = ("card", tid) in pending and not pending[("card", tid)][1]
            if rc or "task" not in worker:
                if not newer:
                    result["absent"].append(tid)
                if not rc or "task" in worker:
                    result["cli_worker_differ"].append(tid)
                continue
            view = json.loads(out)
            if view != worker:
                result["cli_worker_differ"].append(tid)
            stub = ("card", tid) in pending and not newer
            shown, waits = (view["task"]["title"], view["task"]["body"] or ""), behind.get(tid, {"comment": [], "link": []})
            if stub:
                shown = [view["recovery"].get(k) for k in ("stub", "waiting_comments", "waiting_parents")]
            if (view["task"]["id"] != tid or (not newer and shown != (
                        [True, waits["comment"], waits["link"]] if stub else local[("card", tid)][:2]))
                    or view["recovery"].get("withheld_texts", []) != names.get(tid, [])
                    or {c["id"]: c["body"] for c in view["comments"]} != comments.get(tid, {})):
                result["source_differ"].append(tid)
    return {**result, "seconds": time.perf_counter() - start}


def quiet_sync_faults(rc: int, out: str, before: dict, after: dict) -> list:
    """What is wrong with a sync nobody wrote during: it leaves (``after``) exactly the refused texts of ``before``, and
    what waits behind the refused cards; each line it prints names one of those, by record, card and code (a card prints
    its first one only), and its checkpoint confirms."""
    refused = {ref: found for ref, found in before.items() if found[1]}
    stubs, allowed = refused_cards(refused), set()
    faults = [f"{kind} {key}: not sent" for (kind, key), (card, found) in after.items() if not found and card not in stubs]
    if {ref: found for ref, found in after.items() if found[1]} != refused:
        faults.append("the refused texts are not the ones from before")
    for (kind, key), (card, found) in after.items():
        if kind == "card" and ("body", "egress:field_unapproved") in found:
            allowed.add((card, "", ("", "linear_body_over_cap")))   # the line that names what holds its claim
        for code in found or after.get(("card", card), (card, []))[1]:   # what waits is refused with its card's code
            allowed |= {(on, f"{kind} {key}: ", code) for on in (key.split(">") if kind == "link" else [card])}
    said_of = re.findall(r"^(pending|conflict) (\S+): ((?:(?:card|comment|link) \S+: )?)(.*)$", out, re.MULTILINE)
    faults += [f"{status} {card}: {record}{code_of(record + reason)}" for status, card, record, reason in said_of
               if status != "pending" or (card, record, refusal_of(record + reason)) not in allowed]
    faults += [f"{card}: its refused text is not printed" for card in
               sorted({card for card, _ in refused.values()} - {card for _, card, _, _ in said_of})]
    if rc != (3 if refused else 0):
        faults.append(f"exit {rc}")
    if why := not_confirmed(out):
        faults.append("no confirmed checkpoint" + f": {why}" * ("checkpoint: " in out))
    return faults


def rehearse(board: str, settings: dict, fake, probe: Probe, home: Path, work: Path, every: float = 0,
             claims_per_hour: float = 0) -> dict:
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_linear_checkpoint as cp
    from hermes_cli import kanban_linear_out as lo
    probe.reset()
    writers = probe.writers = Writers(board, every, probe.refused) if every else None
    claims = Claims(board, claims_per_hour, fake.clock) if claims_per_hour else None
    if writers:
        writers.start()
    try:
        return _rehearse(board, settings, fake, probe, home, work, writers, claims)
    finally:
        if claims:
            claims.stop()
        if writers:
            writers.stop()


def confirmed_all(syncs: list, writers, finished: bool = True) -> bool:
    """Did every sync confirm its checkpoint that had to? A poll that the quota cut short certifies nothing, and a claim that
    sends while the board is read ends that checkpoint. The last sync of a ``finished`` board is neither."""
    return not writers.failed and (syncs[-1]["confirmed"] or not finished) and all(
        s["confirmed"] or s["quota_paused"] or s["ended_by_claim"] for s in syncs)


def not_finished(board: str, settings: dict, report: dict, probe: Probe, writers, claims) -> dict:
    """The report of a board whose last sync still paused for the quota: what waits to be sent, and the verdicts on what was
    measured on the way. Its records are not compared: they differ because they were not sent."""
    from hermes_cli import kanban_db_connect as kbc
    report["checks"] = {KNOWN_OUTCOME: not report["syncs"][-1]["uncertain"]}
    if writers:
        writers.stop()
        report["writers"] = writers.report(report["syncs"])
        report["checks"][CONFIRMED_ALL] = confirmed_all(report["syncs"], writers, finished=False)
    if claims:
        report["claims"] = claims.report(probe.aside)
        report["checks"] |= claim_checks(report["claims"], finished=False)
    with kbc.connect_closing(board=board) as conn:
        report["not_finished"] = dict(Counter("refused" if codes else kind for (kind, _), (_, codes) in unsent(
            conn, settings, probe).items()))
    return report


def _rehearse(board: str, settings: dict, fake, probe: Probe, home: Path, work: Path, writers, claims) -> dict:
    from hermes_cli import kanban_db as kb, kanban_db_capture as cap, kanban_db_connect as kbc
    from hermes_cli import kanban_linear_checkpoint as cp, kanban_linear_out as lo
    first, began = len(fake.http), fake.clock()
    report: dict = {"board": board, "syncs": [], "error": ""}
    pending: dict = {}
    held = Counter(c["issue"] for c in list(fake.comments.values()))
    for n in range(1, MAX_SYNCS + 1):
        fake.skipped += 60 if n > 1 else 0
        step(board, f"sync {n}")
        start, requests, busy, before = time.perf_counter(), len(fake.http), fake.seconds, set(pending)
        rc, out, err = verb("--board", board, "linear-sync")
        had, held = held, Counter(c["issue"] for c in list(fake.comments.values()))
        # by what was created: a card's line names a refused link of it before its comments that wait for a later run
        paced = max((held - had).values(), default=0) >= lo.NEW_COMMENTS_PER_RUN
        quota = _QUOTA.search(out) is not None
        report["syncs"].append({
            "exit": rc, "seconds": time.perf_counter() - start, "fake_seconds": fake.seconds - busy,
            "requests": len(fake.http) - requests, "confirmed": "checkpoint: confirmed" in out, "paced": paced,
            "not_confirmed": not_confirmed(out),
            "ended_by_claim": claims is not None and "checkpoint: pending: a send " in out,
            "quota_paused": quota,
            # a request the pacer held back was not sent: that outcome is known
            "uncertain": re.findall(r"^pending (\S+): send_uncertain(?!: QuotaPaced)", out, re.M)})
        with kbc.connect_closing(board=board) as conn:
            enrolled = lo._owner_row(conn) is not None
            pending = unsent(conn, settings, probe) if enrolled else {}
        # and what this sync does not name, or an earlier one sent
        report["syncs"][-1]["uncertain"] = sorted({*report["syncs"][-1]["uncertain"],
                                                   *(pending[ref][0] for ref in pending.keys() & probe.unknown.copy())})
        if rc in (1, 2) or not enrolled or said(err).startswith("kanban: checkpoint refused"):
            report["error"] = said(err) or f"linear-sync exit {rc}"
            return report
        if claims and not claims.halt.is_set():
            with kbc.connect_closing(board=board) as conn:
                claims.after_sync(conn, report["syncs"][-1]["seconds"])
            if n < MAX_SYNCS - 1 and not claims.enough():
                continue
            claims.stop()   # a claim's flush ends the checkpoint: one more sync writes it again
            continue
        if not quota and (not pending or set(pending) == before or (writers and n > 1 and not paced)):
            break   # done, or a whole run moved nothing more, or only what the writers do is left
    report["hours"] = (fake.clock() - began) / 3600
    if quota:   # not even the last sync could send
        return not_finished(board, settings, report, probe, writers, claims)
    report["still_moving"] = bool(pending) and set(pending) != before and (writers is None or paced)
    fake.skipped += 3600   # the quota is full again: what the syncs left of it does not fail the rebuild or the quiet sync
    if writers:
        writers.stop()
        with kbc.connect_closing(board=board) as conn:   # with what was written after the last sync
            pending = unsent(conn, settings, probe)
    with kbc.connect_closing(board=board) as conn:
        local = local_records(conn)
        report["past_cap"] = {tid: len(keys) for tid, keys in sorted(lo.comments_past_cap(conn).items())}
        included, excluded, withheld, _ = lo.disposition(conn)
        conflicts = conn.execute("SELECT count(*) FROM kanban_linear_out_conflict").fetchone()[0]
        report["left_behind"] = sorted(cap.linear_left_behind(conn))
        gate = lo.linear_gate(conn)
        refusals = Counter(gate.claim_refusal(conn, key) or "" for (kind, key), value in local.items()
                           if kind == "card" and value[2] not in ("done", "archived", "cancelled"))
    report["claims_refused"] = {code: n for code, n in sorted(refusals.items()) if code}
    witness = cp.read(cp._path(cp.operational_path(kb.kanban_db_path(board))))
    with kbc.connect_closing(board=board) as conn:
        remote = provider_records(fake, settings, unsent_comments(conn, pending))
    differ = differing(local, remote, pending)
    codes = Counter(code for _, found in pending.values() for _, code in found)
    stubs = refused_cards(pending)
    with kbc.connect_closing(board=board) as conn:
        behind, by_then, ever = missing(conn, pending, witness["generation"] if witness else 0)
    report.update(
        included=included, excluded=sum(excluded.values()), withheld=withheld, conflicts=conflicts,
        local=dict(Counter(kind for kind, _ in local)), sent=dict(Counter(kind for kind, _ in remote)),
        refusal_codes=dict(sorted(codes.items())),
        refused=sorted([card, field_name(kind, key, field), code] for (kind, key), (card, found) in pending.items()
                       for field, code in found),
        waiting=dict(Counter(kind for (kind, _), (card, found) in pending.items() if not found and card in stubs)),
        readback_differ=differ, checkpoint=witness["state"] if witness else "missing",
        most_comments=max((len(fake._comments_of(iid)) for iid in fake.issues), default=0),
        parts=sum("parent" in issue for issue in fake.issues.values()),
        enrol_seconds=probe.seconds["enrol"][0], publish_seconds=sum(probe.seconds["publish"]))
    blank = work / f"cold-{board}"
    report["cold"] = cold_rebuild(board, home, blank, fake, checkpoint=True)
    if report["cold"]["exit"]:
        blank = work / f"cold-{board}-no-checkpoint"
        report["cold_no_checkpoint"] = cold_rebuild(board, home, blank, fake, checkpoint=False)
    report["shows"] = check_shows(board, blank, local, pending, report["refused"], behind)
    sizes = range(first, len(fake.http))
    biggest = max(sizes, key=lambda i: fake.sizes[i])
    report["requests"] = {"total": len(sizes), "largest_bytes": fake.sizes[biggest], "largest_op": fake.http[biggest]}
    shows, whole = report["shows"], "partial-as-of-checkpoint" if settings.get(cp.AS_OF) else "matched-to-checkpoint"
    report["checks"] = {
        "readback exact": not differ and not conflicts and not report["still_moving"],
        f"cold rebuild {whole}": (report["cold"]["completeness"] == whole and report["cold"]["staged"]
                                       == included - len(not_rebuilt(pending, remote, witness))),
        KNOWN_OUTCOME: not report["syncs"][-1]["uncertain"],
        "every refused text named by the rebuild": (
            report["cold"]["named"] == report["refused"] and report["cold"]["behind"]
            == {card: [len(waits["comment"]), len(waits["link"])] for card, waits in behind.items()}),
        "CLI show == worker show, every card": not (shows["absent"] or shows["cli_worker_differ"]
                                                     or shows["source_differ"])}
    if writers:
        named = set(report["cold"]["unsent"])
        ever |= {key.partition(">")[2] for key in witness.get(cp.AS_OF, {"unread": {"links": []}})["unread"]["links"]}
        rc, out, _ = verb("--board", board, "linear-sync")
        with kbc.connect_closing(board=board) as conn:
            left = unsent(conn, settings, probe)
            quiet = quiet_sync_faults(rc, out, pending, left) + [
                f"{ref}: Linear differs" for ref in differing(
                    local_records(conn), provider_records(fake, settings, unsent_comments(conn, left)), left)]
        report["writers"] = {**writers.report(report["syncs"]), "named": sorted(named), "not_named": sorted(by_then - named),
                             "named_wrongly": sorted(named - ever), "quiet_sync": quiet}
        report["checks"] |= {
            CONFIRMED_ALL: confirmed_all(report["syncs"], writers),
            "the rebuild names each card with a change not in Linear": by_then <= named <= ever,
            "one quiet sync sends the rest": not quiet}
    if claims:
        report["claims"] = claims.report(probe.aside)
        report["checks"] |= claim_checks(report["claims"])
    return report


def _ids(ids: list) -> str:
    return ", ".join(ids[:20]) + (f" and {len(ids) - 20} more" if len(ids) > 20 else "")


def pending_line(c: dict) -> str:
    """The claims refused ``linear_pending``: a claim sends its card first, and gives up at the flush limit."""
    tried = {"before": c["tried"] - c["after_its_sync"], "after": c["after_its_sync"]}
    parts = []
    for when, of in tried.items():
        waits = [seconds for _, seconds in c["pending"][when]]
        part = f"{when} the card's first sync {len(waits)} of {of}"
        if waits:
            part += (f" (waited {' '.join(f'{s:.1f}' for s in waits[:20])}{' ...' if len(waits) > 20 else ''} s; "
                     f"{sum(s >= c['flush_limit'] for s in waits)} reached the {c['flush_limit']:.0f} s flush limit)")
        parts.append(part)
    return f"claims refused linear_pending: {', '.join(parts)}"


def claim_lines(c: dict, count) -> list:
    """What ``--claims-per-hour`` measured, as text."""
    lines = [
        f"claim rate: {c['asked_per_hour']:g} an hour asked for, {c['tried'] / c['hours'] if c['hours'] else 0:.0f} made, over "
        f"{c['hours']:.2f} h of the fake's clock",
        f"claims: tried={c['tried']} claimed={c['claimed']} refused: {count(c['refused'])} "
        f"({c['changed_during']} changed again during the claim){'; STOPPED: ' + c['failed'] if c['failed'] else ''}",
        f"claim wait: seconds p50={c['wait_p50']:.2f} p95={c['wait_p95']:.2f} max={c['wait_max']:.2f}; "
        f"{c['after_its_sync']} claims came after the card's sync; checkpoints written by claims: {c['checkpoints']}",
        pending_line(c),
        f"syncs while claims ran: {len(c['sync_seconds'])}, seconds {' '.join(f'{s:.1f}' for s in c['sync_seconds']) or 'none'}"]
    if c["pending_after_its_sync"]:
        lines.append(f"refused linear_pending after its sync: {_ids(c['pending_after_its_sync'])}")
    return lines


def writer_line(w: dict, r: dict) -> str:
    """What ``--write-every`` did, as text."""
    line = (f"writers: writes={w['writes']} ({w['before_checkpoint']} between a last send and its checkpoint; "
            f"{w['writes'] / r['hours']:.0f} an hour of the fake's clock)"
            f"{' STOPPED: ' + w['failed'] if w['failed'] else ''}; checkpoint confirmed in "
            f"{w['confirmed_syncs']} of {len(r['syncs'])} syncs")
    if "named" in w:
        line += f"; the rebuild names {len(w['named'])} card(s) with changes not in Linear: {_ids(w['named'])}"
    return line


def verdict_lines(r: dict) -> list:
    return [f"{'PASS' if ok else 'FAIL'}  {name}" for name, ok in r["checks"].items()]


def lines_of(r: dict) -> list:
    """The board's report as text."""
    lines = [f"== {r['board']}"]
    for n, s in enumerate(r["syncs"], 1):
        checkpoint = "confirmed" if s["confirmed"] else "ended by a claim" if s["ended_by_claim"] else "not confirmed"
        lines.append(f"sync {n}: exit={s['exit']} seconds={s['seconds']:.1f} (fake provider {s['fake_seconds']:.1f}) "
                     f"requests={s['requests']} checkpoint={checkpoint}"
                     + (" comments paced" if s["paced"] else "") + (" quota paused" if s["quota_paused"] else "")
                     + (f" send_uncertain: {_ids(s['uncertain'])}" if s["uncertain"] else "")
                     + (f" ({s['not_confirmed']})" if s.get("not_confirmed") and not s["ended_by_claim"] else ""))
    if paused := [n for n, s in enumerate(r["syncs"], 1) if s["quota_paused"]]:
        lines.append(f"request quota: {len(paused)} sync(s) paused for it; "
                     + (f"drained in {paused[-1] + 1} syncs" if paused[-1] < len(r["syncs"]) else
                        f"NOT drained in {len(r['syncs'])} syncs"))
    if "earlier" in r:
        e = r["earlier"]
        lines.insert(1, f"enrolled before: cards={e['cards']} comments={e['comments']} links={e['links']} are in Linear, "
                        f"{e['most_comments']} comments on one issue; {e['made_up_texts']} card(s) with a made-up earlier text; "
                        f"{e['unconfirmed']} id(s) never confirmed, taken as not there, uncertain (a send was begun, no reply kept): "
                        f"{_ids(e['uncertain']) or 'none'}; could not be made: {_ids(e['not_made']) or 'none'}")
    if r["error"]:
        return [*lines, f"STOPPED: {r['error']}", "FAIL  the board did not enrol"]
    count = lambda d: ", ".join(f"{k}={n}" for k, n in sorted(d.items())) or "none"  # noqa: E731
    beside = [writer_line(r["writers"], r)] if "writers" in r else []
    beside += claim_lines(r["claims"], count) if "claims" in r else []
    if "not_finished" in r:
        return [*lines, *beside, *verdict_lines(r),
                f"NOT FINISHED  the {len(r['syncs'])} syncs ran out in a pause for the request quota; still to send: "
                f"{count(r['not_finished'])}. Not checked: readback, rebuild, show"]
    lines += [
        f"enrol: seconds={r['enrol_seconds']:.1f} (inside sync 1); checkpoint publish: seconds={r['publish_seconds']:.1f}",
        f"cards: included={r['included']} excluded={r['excluded']}; withheld links: {count(r['withheld'])}",
        "sent: " + " ".join(f"{k}s={r['sent'].get(k, 0)}/{r['local'].get(k, 0)}" for k in ("card", "comment", "link")),
        f"requests: total={r['requests']['total']} largest={r['requests']['largest_bytes']} bytes "
        f"({r['requests']['largest_op']})",
        f"refused: {count(r['refusal_codes'])}"]
    lines += [f"  {card} {field}: {code}" for card, field, code in r["refused"]]
    lines.append(f"most comments on one issue: {r['most_comments']}; further parts for comments: {r['parts']}")
    lines += [f"  {tid}: {n} more comment(s) past the cap, kept on the board only" for tid, n in r["past_cap"].items()]
    lines += beside
    if r["left_behind"]:
        lines.append(f"issues that no longer follow their card: {len(r['left_behind'])}: {_ids(r['left_behind'])}")
    lines.append(f"checkpoint: {r['checkpoint']}")
    for name, label in (("cold", "cold rebuild"), ("cold_no_checkpoint", "cold rebuild with no checkpoint")):
        if name in r:
            c = r[name]
            lines.append(f"{label}: exit={c['exit']} seconds={c['seconds']:.1f} requests={c['requests']} "
                         f"staged={c['staged']}/{r['included']} completeness={c['completeness']}"
                         + (f" ({c['refusal']})" if c["refusal"] else ""))
    s = r["shows"]
    lines.append(f"show: cards={s['cards']} absent={len(s['absent'])} cli/worker differ={len(s['cli_worker_differ'])} "
                 f"source differ={len(s['source_differ'])} seconds={s['seconds']:.1f}")
    if r["refused"]:
        behind = f"; waiting behind a refused card: {count(r['waiting'])}" if r["waiting"] else ""
        cold, stubs = r.get("cold_no_checkpoint"), len({c for c, field, _ in r["refused"] if ":" not in field})
        lines.append(
            f"EFFECT of {len(r['refused'])} refused text(s): the rest of the board "
            f"{'did not all sync' if r['readback_differ'] or r['still_moving'] else 'synced'}{behind}. The checkpoint "
            f"is {r['checkpoint']}; a cold rebuild from it "
            + (f"is refused, and without it gets back {cold['staged']} of {r['included']} cards. " if cold else
               f"gets back {r['cold']['staged']} of {r['included']} cards, {stubs} of them as a stub without its text, "
               f"and names {len(r['cold']['named'])} text(s). ")
            + f"Active cards that cannot be claimed: {count(r['claims_refused'])}.")
    w = r.get("writers", {"not_named": [], "named_wrongly": [], "quiet_sync": []})
    for what, ids in (("readback differs", r["readback_differ"]), ("show absent", s["absent"]),
                      ("changes not in Linear that the rebuild does not name", w["not_named"]),
                      ("named by the rebuild with no such change", w["named_wrongly"]), ("the quiet sync", w["quiet_sync"]),
                      ("CLI and worker show differ", s["cli_worker_differ"]), ("show differs from source", s["source_differ"])):
        if ids:
            lines.append(f"{what}: {_ids(ids)}")
    return lines + verdict_lines(r)


def stopped(board: str, exc: Exception) -> dict:
    """The report of a board whose rehearsal raised: the type and the place only, the message could quote a card."""
    frame = exc.__traceback__
    while frame.tb_next:
        frame = frame.tb_next
    where = f"{Path(frame.tb_frame.f_code.co_filename).name}:{frame.tb_lineno}"
    return {"board": board, "syncs": [], "error": f"{type(exc).__name__} at {where}"}


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="Rehearse a Linear enrolment of copied boards, offline.")
    ap.add_argument("home", type=Path, help="throwaway HERMES_HOME with the copied boards; it is written to")
    ap.add_argument("--board", action="append", default=[], help="only this board (repeatable; default: every linear one)")
    ap.add_argument("--write-every", type=float, default=0, metavar="S", help="change the board while it syncs, every S seconds")
    ap.add_argument("--claims-per-hour", type=float, default=0, metavar="N", help="with --write-every: claim N ready cards an "
                    "hour of the fake's clock (the live default board: 96 on average, 254 at its peak)")
    ap.add_argument("--synthetic", type=int, metavar="N", help="make HOME: a made-up board with N comments on one card")
    ap.add_argument("--cards", type=int, default=120, metavar="M", help="with --synthetic: M active cards, 120 or more")
    ap.add_argument("--enrolled-before", action="store_true", help="with --synthetic: the board was enrolled and rolled back")
    ap.add_argument("--json", type=Path, help="also write the report here; the file must not exist")
    args = ap.parse_args(argv)
    if args.enrolled_before and args.synthetic is None:
        ap.error("--enrolled-before needs --synthetic; a copy says itself whether it was enrolled")
    if args.cards < 120 or (args.cards != 120 and args.synthetic is None):
        ap.error("--cards needs --synthetic, and at least 120")
    if args.claims_per_hour and not args.write_every:
        ap.error("--claims-per-hour needs --write-every")
    home = args.home.resolve()
    sys.path.insert(0, str(REPO))
    launched = launch_roots()
    isolate(home)
    logs = LogCount()
    logging.getLogger().addHandler(logs)
    from hermes_cli import kanban_db_connect as kbc, kanban_linear_out as lo, kanban_linear_quota as lq
    from hermes_cli import kanban_linear_transport as lt, linear_client as lc
    from scripts import linear_rehearse_earlier as earlier
    from tests.hermes_cli.linear_fake import MeteredLinear
    tried = deny_network()
    try:
        if args.synthetic is not None:
            make_synthetic(home, args.synthetic, launched, args.cards)
        boards = boards_of(home, args.board, launched)
        # A new file, made before the run: an existing path may be, or link to, a live board.
        report_file = args.json.open("x", encoding="utf-8") if args.json else None
    except (Refused, OSError) as exc:
        print(f"linear_rehearse: refused: {exc}", file=sys.stderr)
        return 2
    probe, build, login = Probe(), lt.build, Login()

    def new_fake() -> MeteredLinear:
        fake = MeteredLinear()
        fake.org = next(iter(boards.values()))["workspace_id"]
        lc.http_post, lc._OPENER = fake.post, None
        lq.now = lambda: time.time() + fake.skipped   # ty: ignore[invalid-assignment]  # the pacer waits on it
        lt.build = lambda e, **_kw: build(e, post=fake.post, token_source=login)
        return fake

    fake = new_fake()
    probe.install()
    probe.reset()
    reports, left, failed = [], {}, {}
    with tempfile.TemporaryDirectory(prefix="linear-rehearse-", dir=home.parent) as tmp:
        if args.enrolled_before:
            step("default", "an earlier enrolment, rolled back")
            earlier.enrol_and_roll_back("default", fake, verb)
            fake = new_fake()   # and forgotten: what follows has only the copy to go by
        for board in boards:   # all of them first: these requests are not counted
            with kbc.connect_closing(board=board, readonly=True) as conn:
                before = lo._unenrolled_boards(conn)
            if before:
                step(board, "what the earlier enrolment left in Linear")
                try:
                    left[board] = earlier.seed(board, fake, home, Path(tmp).resolve(), verb, at_home)
                    if gone := left[board]["not_made"]:   # what follows would rehearse against less than Linear holds
                        failed[board] = {"board": board, "syncs": [], "not_made": gone, "error":
                                         f"{len(gone)} record(s) of the earlier enrolment could not be made: {_ids(gone)}"}
                except earlier.NotRepeated as exc:
                    failed[board] = {"board": board, "syncs": [], "error": str(exc)}
                # health: allow BLE001 -- the report names its type and place and fails; its message could quote a card
                except Exception as exc:
                    failed[board] = stopped(board, exc)
        for board, settings in boards.items():
            try:
                reports.append(failed[board] if board in failed else rehearse(board, settings, fake, probe, home, Path(tmp).resolve(), args.write_every, args.claims_per_hour)
                               | ({"earlier": left[board]} if board in left else {}))
            except Exception as exc:
                reports.append(stopped(board, exc))
            fake.skipped += 3600   # the quota is full again: the next board does not pay for this one's checks
            print("\n".join(lines_of(reports[-1])), flush=True)
    network = {event: n for event, n in tried.items() if event.startswith("socket.")}
    children = sum(tried.values()) - sum(network.values())
    summary = {"boards": reports, "network_attempts": network, "child_processes_refused": children, "log_lines": dict(logs.seen),
               "provider": {"requests": len(fake.http), "hourly_quota": fake.hourly, "over_quota": fake.limited,
                            "request_cap_bytes": fake.request_cap, "over_cap": fake.over_cap}}
    failed = network or fake.limited or fake.over_cap or any(r["error"] or not all(r["checks"].values()) for r in reports)
    code = 1 if failed else NOT_FINISHED if any("not_finished" in r for r in reports) else 0
    print(f"== all boards\nprovider: requests={len(fake.http)} of {fake.hourly} an hour, over quota={fake.limited}, "
          f"over the {fake.request_cap}-byte cap={fake.over_cap}\n"
          f"network attempts refused: {sum(network.values())}; child processes refused: {children}\n"
          f"log lines (warning or worse): {dict(logs.seen) or 'none'}\n"
          f"{ {0: 'PASS', 1: 'FAIL', NOT_FINISHED: 'NOT FINISHED'}[code]}  rehearsal")
    if report_file:
        with report_file:
            report_file.write(json.dumps(summary, indent=2) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())