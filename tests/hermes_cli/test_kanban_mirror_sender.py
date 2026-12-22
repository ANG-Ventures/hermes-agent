"""Reconcile mirror sender (kanban store slice 2, second design) against the loopback Linear fake.

``test_reconcile_sender_converges_under_faults`` is the card's proving test: a scripted lifecycle
(create, comment, every status, edit, link add and remove, archive) runs while the provider hangs,
drops replies after applying, answers 5xx and 429, reorders, applies an OLD update after a newer
one and serves stale reads; the sender is killed mid-pass and restarted; the board is paused,
resumed, un-enrolled and re-enrolled mid-pass. Once the faults stop, within two passes the
destination equals the projection exactly, with no duplicate record and none outside the team.

Each consequence of "remember nothing" has its own named case, written to fail when the code that
gives it is removed: lost reply / timeout / 5xx (the unclean pass re-reads the dirty hint), 429
(pacing continues the pass), late old write (issue fields compared every pass), stale read (a
duplicate-id answer is resolved by a direct read of that id in the same pass), kill (deterministic ids),
pause (the gate reads the flag). Relations and comments are never deleted: what the projection no
longer has stays and is counted ``held`` / ``held_comments``. The round-4 cases (``test_1_`` ..
``test_8_``) each fail with their rule removed.
"""
from __future__ import annotations

import copy
import json
import os
import socket
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.live.fake_linear import FakeLinear

BOARD = "mirror-board"
NAMESPACE = "sandbox-mirror-e2e"
TEAM, OTHER_TEAM = "fixture-team", "other-team"
STATUSES = ("triage", "todo", "scheduled", "ready", "running", "blocked", "review", "done", "archived")


class Killed(BaseException):
    """Stands in for SIGKILL: nothing in the sender catches it."""


class FaultyLinear(FakeLinear):
    """The fake plus two provider faults: stale reads of issues, comments and relations (served
    from an older snapshot) and a hung request (applied only after the client gave up waiting)."""

    def __init__(self) -> None:
        super().__init__(team_id=TEAM, client_id="cid", client_secret="csec")
        import threading

        self._lock = threading.RLock()
        self.snap = None
        self.stale = 0
        self.hang_s = 0.0

    def snapshot(self) -> None:
        with self._lock:
            self.snap = copy.deepcopy((self.issues, self.comments, self.relations))

    def _handle(self, path, headers, raw):
        if path == "/oauth/token":
            return super()._handle(path, headers, raw)
        req = json.loads(raw)
        mutation = req["query"].lstrip().startswith("mutation")
        if mutation and self.hang_s:
            hang, self.hang_s = self.hang_s, 0.0
            time.sleep(hang)  # the client times out first; the write still lands, late
        with self._lock:
            if mutation or req["operationName"] == "Team" or not self.stale or self.snap is None:
                return super()._handle(path, headers, raw)
            self.stale -= 1
            live = (self.issues, self.comments, self.relations)
            self.issues, self.comments, self.relations = copy.deepcopy(self.snap)
            try:
                return super()._handle(path, headers, raw)
            finally:
                self.issues, self.comments, self.relations = live


class VClock:
    def __init__(self) -> None:
        self.t = 1_900_000_000.0

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += max(0.0, s)


class Wire:
    """The sender's ``post``: logs every request (virtual time, op, variables, bytes), runs the
    ``on_send`` hook, then applies the first matching scripted fault or forwards to the fake."""

    def __init__(self, clock: VClock, fake: FaultyLinear) -> None:
        self.clock, self.fake = clock, fake
        self.log: list = []
        self.faults: list = []
        self.held: list = []
        self.on_send = None

    def __call__(self, url, body, headers, timeout):
        from hermes_cli import linear_client as lc

        req = json.loads(body)
        self.log.append((self.clock.now(), req["operationName"], req["variables"], body))
        if self.on_send:
            self.on_send(req["operationName"], req["variables"])
        for i, (pred, action) in enumerate(self.faults):
            if pred(req["operationName"], req["variables"]):
                del self.faults[i]
                return action(url, body, headers, timeout)
        return lc.http_post(url, body, headers, timeout)

    def fault(self, op, action, when=lambda v: True):
        self.faults.append((lambda o, v: o == op and when(v), action))

    def ops(self, since=0):
        return [op for _, op, _, _ in self.log[since:]]

    # actions
    def drop(self, *a):
        from hermes_cli import linear_client as lc

        lc.http_post(*a)
        raise TimeoutError("reply lost after the provider applied it")

    def lost(self, *a):
        raise TimeoutError("request lost before the provider saw it")

    def hold(self, *a):
        self.held.append(a)
        raise TimeoutError("reply lost; the request is still in flight")

    def release(self):
        from hermes_cli import linear_client as lc

        for a in self.held:
            lc.http_post(*a)
        self.held.clear()

    def hang(self, *a):
        from hermes_cli import linear_client as lc

        self.fake.hang_s = 0.8
        return lc.http_post(*a)

    @staticmethod
    def err5xx(*a):
        return 503, {}, b"upstream unavailable"

    @staticmethod
    def limited(retry_after: int):
        return lambda *a: (429, {"retry-after": str(retry_after)},
                           b'{"errors":[{"message":"rate limited","extensions":{"code":"RATELIMITED"}}]}')

    @staticmethod
    def kill(*a):
        raise Killed()


class Ctx:
    def __init__(self, tmp_path: Path, monkeypatch, **config) -> None:
        from hermes_cli import kanban_db as kb
        from hermes_cli import kanban_db_capture as cap
        from hermes_cli import kanban_db_connect as kbc

        self.root = tmp_path / ".hermes"
        profile = self.root / "profiles" / "worker"
        profile.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(profile))
        for var in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
            monkeypatch.delenv(var, raising=False)
        assert kb.kanban_home().resolve() == self.root.resolve()
        self.kb, self.cap = kb, cap
        kb.create_board(BOARD)  # connect() no longer creates a named board (v0.21.6)
        self.conn = kbc.connect(board=BOARD)
        cap.enroll(self.conn, NAMESPACE)
        self._mtime = 1_700_000_000_000_000_000
        self.enroll()
        self.fake = FaultyLinear().__enter__()
        self.clock = VClock()
        self.wire = Wire(self.clock, self.fake)
        self.alarms: list[str] = []
        self.home = self.root / "kanban-mirror"
        self.config = dict(timeout_s=0.3, **config)
        self.sender = self.new_sender()
        self.cards: list[str] = []
        self.deleted: list[str] = []
        self.held: list[tuple] = []  # (parent, kind, child) links removed locally: the mirror keeps them

    def close(self) -> None:
        self.fake.__exit__(None, None, None)

    def new_sender(self):
        from hermes_cli import kanban_mirror_sender as ms
        from hermes_cli import linear_client as lc

        return ms.Sender(TEAM, lambda: lc.mint_token(self.fake.token_url, "cid", "csec"),
                         api_url=self.fake.api_url, config=ms.Config(**self.config), clock=self.clock,
                         post=self.wire, home=self.home, alarm=self.alarms.append)

    def enroll(self, on: bool = True, namespace: str = NAMESPACE, extra: dict = {}) -> None:  # noqa: B006
        path = self.root / "config.yaml"
        section = {"backend": {"boards": {BOARD: "linear-mirror"}},
                   "mirror": {"boards": {BOARD: {"namespace": namespace, "destination": TEAM}, **extra}}}
        path.write_text(yaml.safe_dump({"kanban": section if on else {}}), encoding="utf-8")
        self._mtime += 1_000_000_000
        os.utime(path, ns=(self._mtime, self._mtime))  # the loader memoizes on the file signature

    def passes(self, n: int = 1) -> None:
        for _ in range(n):
            self.sender.run_pass()
            self.clock.sleep(60)

    def card(self, seed: int, words: int = 4) -> str:
        from hermes_cli.kanban_mirror_egress import synthetic_text as T

        cid = self.kb.create_task(self.conn, title=T(seed, words), body=T(seed + 1, 3 * words))
        self.cards.append(cid)
        return cid

    def status(self, cid: str, status: str) -> None:
        self.sql("UPDATE tasks SET status = ?, next_eligible_at = COALESCE(next_eligible_at, ?) WHERE id = ?",
                 status, 4_000_000_000, cid)

    def sql(self, statement: str, *args) -> None:
        with self.conn:
            self.conn.execute(statement, args)

    # --- the destination the projection asks for, built from SQLite through the verbs -----------
    def expected(self):
        from hermes_cli import kanban_mirror_egress as eg
        from hermes_cli import kanban_mirror_sender as ms

        fp = eg.enrollment_gate(BOARD, designated_destination=TEAM)[0].fingerprint
        board = SimpleNamespace(namespace=NAMESPACE, fingerprint=fp)
        rid = lambda kind, key: ms.Sender.rid(None, board, kind, key)  # noqa: E731 - the sender's own ids
        marker = f"kanban-mirror:{fp[:32]}"
        issues, comments, relations = {}, {}, []
        for t in self.kb.list_tasks(self.conn, include_archived=True):
            body = eg.strip_origin_stamp(t.body) or ""
            if not eg.is_synthetic_text(t.title, max_len=200):
                continue
            desc = body + ("\n\n" if body else "") + f"{marker} card={t.id}"
            issues[rid("card", t.id)] = (t.title, desc, t.status.capitalize())
            for c in self.kb.list_comments(self.conn, t.id):
                comments[rid("comment", str(c.id))] = (rid("card", t.id), c.body)
            for p, k in self.kb.parent_links(self.conn, t.id):
                relations.append((rid("card", p), "blocks" if k == "blocks" else "related", rid("card", t.id)))
        relations += [(rid("card", p), "blocks" if k == "blocks" else "related", rid("card", c))
                      for p, k, c in self.held if rid("card", p) in issues]
        return issues, comments, sorted(relations), rid

    def diffs(self) -> list[str]:
        """Every difference between the fake and the projection (empty = converged exactly)."""
        issues, comments, relations, rid = self.expected()
        f, diffs = self.fake, []
        states = {v: k for k, v in f.states.items()}
        live = {i: r for i, r in f.issues.items() if r["archivedAt"] is None}
        got = {i: (r["title"], r["description"], states[r["stateId"]]) for i, r in live.items()}
        if got != issues:
            diffs.append(f"issues: {len(set(got.items()) ^ set(issues.items()))} differ")
        gone = {i for i, r in f.issues.items() if r["archivedAt"]}
        if gone != {rid("card", c) for c in self.deleted}:
            diffs.append(f"archived: {sorted(gone)} != deleted {self.deleted}")
        if any(r["teamId"] != TEAM for r in f.issues.values()):
            diffs.append("a record outside the team")
        if len(f.issues) != len(issues) + len(self.deleted):
            diffs.append(f"duplicate issues: {len(f.issues)} records")
        got_c = {c["id"]: (c["issueId"], c["body"]) for c in f.comments.values() if c["issueId"] in live}
        if got_c != comments:
            diffs.append(f"comments: {len(set(got_c.items()) ^ set(comments.items()))} differ")
        got_r = sorted((r["issueId"], r["type"], r["relatedIssueId"]) for r in f.relations.values()
                       if r["issueId"] in live)
        if got_r != relations:
            diffs.append(f"relations: {got_r} != {relations}")
        return diffs

    def converge(self, within: int = 2) -> int:
        for n in range(1, within + 1):
            self.passes()
            if not self.diffs():
                return n
        raise AssertionError(f"not converged after {within} passes: {self.diffs()}")


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    c = Ctx(tmp_path, monkeypatch)
    yield c
    c.close()


def _ctx(tmp_path, monkeypatch, request, **config) -> Ctx:
    c = Ctx(tmp_path, monkeypatch, **config)
    request.addfinalizer(c.close)
    return c


def lifecycle(ctx: Ctx):
    """Create, comment, every status, edit, link add and remove, archive. Yields after each step."""
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, b, c = ctx.card(1), ctx.card(10), ctx.card(20)
    ctx.kb.link_tasks(ctx.conn, a, b)
    ctx.kb.link_tasks(ctx.conn, a, c, kind="derived-from")
    yield "create"
    ctx.kb.add_comment(ctx.conn, b, "fixture", T(30, 6))
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(31, 4))
    yield "comment"
    for status in STATUSES:
        ctx.status(b, status)
        yield f"status {status}"
    ctx.sql("UPDATE tasks SET title = ?, body = ? WHERE id = ?", T(40, 5), T(41, 9), c)
    ctx.sql("UPDATE task_comments SET body = ? WHERE task_id = ?", T(42, 7), b)
    yield "edit"
    ctx.kb.link_tasks(ctx.conn, c, b, kind="derived-from")
    yield "link add"
    ctx.kb.unlink_tasks(ctx.conn, a, c)
    ctx.held.append((a, "derived-from", c))
    yield "link remove"
    ctx.status(c, "archived")
    ctx.kb.delete_task(ctx.conn, a, force=True)
    ctx.deleted.append(a)
    yield "archive"


def test_lifecycle_converges_after_each_step(ctx):
    for step in lifecycle(ctx):
        n = ctx.converge()
        assert n == 1, (step, n)
        if step == "link remove":  # counted on the pass that compared the card
            assert json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]["held"] == 1
        before = len(ctx.wire.log)
        ctx.passes()
        assert not [op for op in ctx.wire.ops(before) if op not in ("MirrorIssues", "MirrorDetail")], step
    ops = set(ctx.wire.ops())
    # item 8: a comment edit is an update in place; a link removal is held (never deleted)
    assert {"CommentUpdate", "IssueArchive", "RelationCreate", "CommentCreate"} <= ops
    assert "RelationDelete" not in ops
    assert not ctx.alarms


def test_reconcile_sender_converges_under_faults(ctx):
    w, f = ctx.wire, ctx.fake
    f.snapshot()  # the stale reads below are served from before anything existed
    sent_while_stopped: list = []

    def stop_at(n, action, undo):
        """Run ``action`` once the n-th request of the pass is on the wire; nothing may follow it."""
        state = {"n": 0}

        def hook(op, v):
            state["n"] += 1
            if state["n"] == n:
                action()
            elif state["n"] > n:
                sent_while_stopped.append(op)
        w.on_send = hook
        ctx.passes()
        w.on_send = None
        undo()

    for step in lifecycle(ctx):
        if step == "create":
            w.fault("IssueCreate", w.drop)
            w.fault("RelationCreate", w.err5xx)
            ctx.passes()
        elif step == "comment":
            w.fault("CommentCreate", Wire.limited(30))
            w.fault("CommentCreate", w.drop)
            ctx.passes()
        elif step == "status todo":
            w.fault("IssueUpdate", w.hang)
            ctx.passes()
            time.sleep(1.0)  # the hung write lands now, after the client gave up on it
        elif step == "status scheduled":
            w.fault("IssueUpdate", w.hold)  # the OLD update: lands after the newer one below
            ctx.passes()
        elif step == "status ready":
            ctx.passes()
            w.release()
            assert ctx.diffs(), "the late old write did not land"
        elif step == "edit":
            f.stale = 1
            ctx.passes()
        elif step == "link add":
            w.fault("MirrorDetail", Wire.kill)
            with pytest.raises(Killed):
                ctx.passes()
            ctx.sender = ctx.new_sender()  # restart: nothing carried over
            w.fault("RelationCreate", w.lost)
            ctx.passes()
        elif step == "link remove":
            stop_at(2, lambda: (ctx.home / "paused").mkdir(parents=True, exist_ok=True) or (ctx.home / "paused" / BOARD).touch(),
                    lambda: (ctx.home / "paused" / BOARD).unlink())
            stop_at(2, lambda: ctx.enroll(False), ctx.enroll)
        elif step == "archive":
            w.fault("IssueArchive", w.err5xx)
            w.fault("IssueUpdate", Wire.limited(5))
            ctx.passes()
        else:
            w.fault("IssueUpdate", w.drop)
            ctx.passes()
    assert sent_while_stopped == [], sent_while_stopped
    assert w.faults == [] and f.stale == 0  # every scripted fault fired
    w.release()
    f.stale = 0
    n = ctx.converge(within=2)
    assert not ctx.diffs() and n <= 2
    assert {op for op in ctx.wire.ops()} >= {"IssueCreate", "IssueUpdate", "IssueArchive", "CommentCreate",
                                              "CommentUpdate", "RelationCreate"}
    assert not ctx.alarms


def test_created_ids_are_version_4_so_the_provider_accepts_the_creates(ctx):
    """Linear refuses a caller id that is not version-4 shaped; the fake refuses it the same way."""
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, b = _mirrored(ctx)
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(60, 5))
    ctx.converge()
    _, comments, _, rid = ctx.expected()
    assert rid("card", a) in ctx.fake.issues and rid("card", b) in ctx.fake.issues
    assert set(comments) <= set(ctx.fake.comments) and comments
    for i in [*ctx.fake.issues, *ctx.fake.comments]:
        assert uuid.UUID(i).version == 4, i
    assert not ctx.alarms


# --- item 4: each consequence of remembering nothing ----------------------------------------------

def _mirrored(ctx: Ctx) -> tuple[str, str]:
    a, b = ctx.card(1), ctx.card(10)
    ctx.kb.link_tasks(ctx.conn, a, b)
    ctx.converge()
    return a, b


@pytest.mark.parametrize("fault", ["lost", "err5xx", "hang"])
def test_lost_reply_timeout_or_5xx_needs_no_state(tmp_path, monkeypatch, request, fault):
    """The write that may not have landed is compared again next pass: the unclean pass does not
    advance the dirty-hint baseline. The sweep is set so long it cannot be what repairs it."""
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx = _ctx(tmp_path, monkeypatch, request, sweep_share=0)
    a, _ = _mirrored(ctx)
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(50, 5))
    ctx.wire.fault("CommentCreate", getattr(ctx.wire, fault))
    ctx.passes()
    time.sleep(1.0)  # let a hung write land
    if fault != "hang":
        assert ctx.diffs(), "the fault did not lose the comment"
    ctx.passes()
    assert not ctx.diffs()
    status = json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]
    assert status["clean"] is True


def test_429_is_pacing_and_the_pass_continues(ctx):
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, b = _mirrored(ctx)
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(50, 5))
    ctx.kb.add_comment(ctx.conn, b, "fixture", T(51, 5))
    ctx.wire.fault("CommentCreate", Wire.limited(120))
    t0, before = ctx.clock.now(), len(ctx.wire.log)
    ctx.sender.run_pass()
    assert ctx.clock.now() - t0 >= 120
    assert not ctx.diffs()  # the same pass finished the work after waiting
    assert ctx.wire.ops(before).count("CommentCreate") == 3 and not ctx.alarms


def test_late_old_write_is_repaired_by_the_next_pass(ctx):
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, _ = _mirrored(ctx)
    ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", T(60, 3), a)
    ctx.wire.fault("IssueUpdate", ctx.wire.hold)
    ctx.passes()
    ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", T(61, 3), a)
    ctx.passes()
    assert not ctx.diffs()
    ctx.wire.release()  # the old update lands after the newer one: last writer wins
    assert ctx.diffs()
    ctx.passes()
    assert not ctx.diffs()


def test_stale_read_costs_at_most_one_redundant_write(ctx):
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx.fake.snapshot()  # before any issue exists
    a, b = _mirrored(ctx)
    ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", T(70, 3), a)
    ctx.fake.stale = 1  # the list misses every issue
    before = len(ctx.wire.log)
    ctx.passes()
    writes = [op for op in ctx.wire.ops(before) if op.startswith("Issue")]
    # one redundant create each, answered duplicate-id: each id is read directly, the changed one updated
    assert writes == ["IssueCreate", "Issue", "IssueUpdate", "IssueCreate", "Issue"], writes
    assert not ctx.diffs()
    before = len(ctx.wire.log)
    ctx.passes()
    assert not [op for op in ctx.wire.ops(before) if op not in ("MirrorIssues", "MirrorDetail")]


@pytest.mark.parametrize("at", range(1, 10))  # every request of the first pass
def test_kill_mid_pass_loses_nothing_and_duplicates_nothing(tmp_path, monkeypatch, request, at):
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx = _ctx(tmp_path, monkeypatch, request)
    a, b, c = ctx.card(1), ctx.card(10), ctx.card(20)
    ctx.kb.link_tasks(ctx.conn, a, b)
    ctx.kb.add_comment(ctx.conn, b, "fixture", T(30, 6))
    count = {"n": 0}

    def hook(op, v):
        count["n"] += 1
        if count["n"] == at:
            raise Killed()
    ctx.wire.on_send = hook
    with pytest.raises(Killed):
        ctx.passes()
    ctx.wire.on_send = None
    ctx.sender = ctx.new_sender()
    ctx.converge()
    assert len(ctx.fake.issues) == 3 and len(ctx.fake.comments) == 1 and len(ctx.fake.relations) == 1


def test_pause_is_quiescent_once_the_request_in_flight_returned(ctx, capsys):
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    for n in range(4):
        ctx.card(n * 10)
    seen = []

    def hook(op, v):
        seen.append(op)
        if len(seen) == 3:
            assert ms.main(["pause"]) == 0  # the operator's verb, mid-pass
    ctx.wire.on_send = hook
    ctx.passes()
    assert len(seen) == 3, seen  # the in-flight request returned; nothing followed it
    ctx.wire.on_send = None
    ctx.kb.add_comment(ctx.conn, ctx.cards[0], "fixture", T(5, 4))
    before = len(ctx.wire.log)
    ctx.passes(3)
    assert len(ctx.wire.log) == before
    assert "paused: " + BOARD in capsys.readouterr().out
    assert ms.main(["pause", "--resume"]) == 0
    ctx.converge()


@pytest.mark.parametrize("trip", ["kill_switch", "unenrolled", "approval_changed", "paused"])
def test_gate_is_checked_before_every_request(ctx, trip):
    for n in range(4):
        ctx.card(n * 10)
    after: list = []

    def flip():
        if trip == "kill_switch":
            ctx.home.mkdir(exist_ok=True)
            (ctx.home / "KILL").touch()
        elif trip == "unenrolled":
            ctx.enroll(False)
        elif trip == "approval_changed":
            ctx.enroll(namespace="sandbox-other")
        else:
            (ctx.home / "paused").mkdir(parents=True, exist_ok=True)
            (ctx.home / "paused" / BOARD).touch()

    for at in (1, 2, 4):  # a read, the first write, a later write
        seen = []

        def hook(op, v):
            seen.append(op)
            if len(seen) == at:
                flip()
        ctx.wire.on_send = hook
        ctx.passes()
        assert len(seen) == at, (trip, at, seen)
        (ctx.home / "KILL").unlink(missing_ok=True)
        (ctx.home / "paused" / BOARD).unlink(missing_ok=True)
        ctx.enroll()
    ctx.wire.on_send = None
    ctx.converge()


def test_planted_non_synthetic_card_never_appears_in_any_request(ctx):
    canaries = ["nas-07.internal", "gh" + "p_" + "Q7x" * 12, "4" + "1" * 17 + "9"]
    planted = ctx.kb.create_task(ctx.conn, title="alpha " + canaries[0], body=" ".join(canaries))
    child = ctx.card(5)
    ctx.kb.add_comment(ctx.conn, child, "fixture", "alpha " + canaries[1])
    ctx.kb.add_comment(ctx.conn, ctx.card(9), "fixture", "alpha bravo")
    ctx.passes(3)
    blob = b"".join(body for *_, body in ctx.wire.log)
    assert not [c for c in canaries if c.encode() in blob]
    assert planted not in blob.decode() and child not in blob.decode()
    status = json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]
    assert status["refused"] >= 2  # the planted card and the card whose comment is not synthetic
    assert len(ctx.fake.issues) == 1  # only the clean card left


@pytest.mark.parametrize("condition", ["auth", "redirect"])
def test_halt_prints_one_alarm_line_until_it_clears(ctx, condition):
    _mirrored(ctx)
    reply = (401, {}, b'{"errors":[{"message":"auth"}]}') if condition == "auth" else (302, {"location": "x"}, b"")
    for _ in range(3):
        ctx.wire.fault("MirrorIssues", lambda *a: reply)
    ctx.passes(3)
    assert len(ctx.alarms) == 1 and ("auth_failed" if condition == "auth" else "redirect") in ctx.alarms[0]
    ctx.passes()  # clears
    ctx.wire.fault("MirrorIssues", lambda *a: reply)
    ctx.passes()
    assert len(ctx.alarms) == 2


def test_record_moved_out_of_the_team_stops_that_card_only(ctx):
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, b = _mirrored(ctx)
    _, _, _, rid = ctx.expected()
    ctx.fake.issues[rid("card", a)]["teamId"] = OTHER_TEAM
    start = len(ctx.wire.log)
    for seed in (80, 81, 82):
        ctx.sql("UPDATE tasks SET title = ? WHERE id IN (?, ?)", T(seed, 3), a, b)
        ctx.passes()
    touched = [v for _, op, v, _ in ctx.wire.log[start:] if op in ("IssueUpdate", "IssueArchive", "IssueCreate")
               and (v.get("id") or v["input"].get("id")) == rid("card", a)]
    assert touched == [] and len(ctx.alarms) == 1 and "foreign_record" in ctx.alarms[0]
    assert ctx.fake.issues[rid("card", b)]["title"] == T(82, 3)


@pytest.mark.slow_test(150, reason="60 full passes over a 140-card board on loopback; 60 s+ on a loaded "
                                   "host at the previous head too")
def test_rate_budget_holds_over_a_replay_of_the_peak_hour(tmp_path, monkeypatch, request):
    """1,246 comments, 438 status changes and 40 creates in one hour on a 100-card board."""
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx = _ctx(tmp_path, monkeypatch, request)
    ctx.fake.meter_headers = False  # the budget is held on the sender's own estimates
    for n in range(100):
        ctx.card(n * 3, 3)
    ctx.converge()
    events = [("create", i) for i in range(40)] + [("status", i) for i in range(438)] + \
             [("comment", i) for i in range(1246)]
    events.sort(key=lambda e: (e[1] * 7919 + len(e[0])) % 1724)
    start = len(ctx.wire.log)
    for minute in range(60):
        for kind, i in events[minute * len(events) // 60:(minute + 1) * len(events) // 60]:
            if kind == "create":
                ctx.card(1000 + i, 3)
            elif kind == "status":
                ctx.status(ctx.cards[i % 100], STATUSES[i % 8])
            else:
                ctx.kb.add_comment(ctx.conn, ctx.cards[(i * 13) % len(ctx.cards)], "fixture", T(i, 4))
        t0 = ctx.clock.now()
        ctx.sender.run_pass()
        ctx.clock.sleep(60 - (ctx.clock.now() - t0))
    # dirty cards past a pass's child budget wait for the cursor: within one lap of the sweep slot
    lap = -(-len(ctx.cards) // max(1, int(ms.Sender._cap(1) * ms.Config().sweep_share)))
    settled = ctx.converge(within=lap)
    log = ctx.wire.log[start:]
    costs, worst_req, worst_cx, j, cx = [ms.cost_of(op, v) for _, op, v, _ in log], 0, 0, 0, 0
    for i in range(len(log)):  # every one-hour window starting at a request
        while j < len(log) and log[j][0] < log[i][0] + 3600:
            cx, j = cx + costs[j], j + 1
        worst_req, worst_cx, cx = max(worst_req, j - i), max(worst_cx, cx), cx - costs[i]
    assert worst_req <= ms.REQUESTS_PER_HOUR * ms.BUDGET_SHARE, worst_req
    assert worst_cx <= ms.COMPLEXITY_PER_HOUR * ms.BUDGET_SHARE, worst_cx
    print(f"peak hour: {len(log)} requests, worst hour {worst_req} requests, {worst_cx} complexity;"
          f" settled {settled} passes after (bound {lap})")


def test_cut_with_a_pointer_to_the_card(tmp_path, monkeypatch, request):
    from hermes_cli import kanban_mirror_sender as ms

    ctx = _ctx(tmp_path, monkeypatch, request)
    monkeypatch.setattr(ms, "MAX_TITLE", 40)
    cid = ctx.card(1, 20)
    ctx.passes()
    (issue,) = ctx.fake.issues.values()
    assert len(issue["title"]) == 40 and issue["title"].endswith(f"(cut, full text on {cid})")


def test_sender_opens_the_board_read_only_and_never_clears_capture(ctx, monkeypatch):
    from hermes_cli import kanban_db_connect as kbc

    opened = []
    real = kbc.connect
    monkeypatch.setattr(kbc, "connect", lambda *a, **k: opened.append(k) or real(*a, **k))
    _mirrored(ctx)
    rows = lambda: ctx.conn.execute("SELECT kind, key, generation FROM kanban_capture_dirty").fetchall()  # noqa: E731
    before = rows()
    ctx.passes(2)
    assert opened and all(k.get("readonly") for k in opened)
    assert rows() == before and before


def test_cli_start_refuses_without_environment_or_with_a_second_sender(ctx, monkeypatch, capsys):
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_mirror_sender as ms

    for var in (ms.ENV_CLIENT_ID, ms.ENV_CLIENT_SECRET, ms.ENV_TEAM_ID):
        monkeypatch.delenv(var, raising=False)
    assert ms.main(["start"]) == 2 and "missing environment" in capsys.readouterr().out
    for var in (ms.ENV_CLIENT_ID, ms.ENV_CLIENT_SECRET, ms.ENV_TEAM_ID):
        monkeypatch.setenv(var, "set")
    ctx.home.mkdir(parents=True, exist_ok=True)
    with open(ctx.home / "sender.lock", "a+", encoding="utf-8") as held:
        assert kbc._try_lock_nb(held)
        assert ms.main(["start"]) == 1 and "another sender" in capsys.readouterr().out
    _mirrored(ctx)
    assert ms.main(["status"]) == 0
    out = capsys.readouterr().out
    assert f"board {BOARD}: paused=False" in out and '"clean": true' in out and "set" not in out


# --- Prism round 0 rulings: one case per rule, each fails with its rule removed ---------------------

def _plant(store: dict, rec_id: str, **rec) -> None:
    store[rec_id] = {"id": rec_id, "_visible_at": 0.0, "_hide": 0, **rec}


def test_a_ownership_is_by_id_never_by_marker_text(tmp_path, monkeypatch, request):
    """Rule A: a copied description, a person's comment and a relation to someone else's issue are
    never touched; a relation a person adds between two mirrored issues is kept and counted held, the
    person's comment counted held_comments."""
    ctx = _ctx(tmp_path, monkeypatch, request)
    a, b = _mirrored(ctx)
    _, _, _, rid = ctx.expected()
    f = ctx.fake
    _plant(f.issues, "copied", **{k: v for k, v in f.issues[rid("card", a)].items() if k not in ("id", "_hide")})
    _plant(f.issues, "manual", **{**{k: v for k, v in f.issues[rid("card", a)].items() if k not in ("id", "_hide")},
                                  "description": "made by hand"})
    _plant(f.comments, "by-person", issueId=rid("card", a), body="from a person")
    _plant(f.relations, "to-manual", issueId=rid("card", a), relatedIssueId="manual", type="blocks")
    _plant(f.relations, "between", issueId=rid("card", b), relatedIssueId=rid("card", a), type="related")
    start = len(ctx.wire.log)
    ctx.passes(2)
    sent = b"".join(body for _, op, _, body in ctx.wire.log[start:] if op not in ("MirrorIssues", "MirrorDetail"))
    for foreign in (b"copied", b"manual", b"by-person", b"to-manual"):
        assert foreign not in sent, foreign
    assert f.issues["copied"]["archivedAt"] is None and "by-person" in f.comments and "to-manual" in f.relations
    assert "between" in f.relations and "RelationDelete" not in ctx.wire.ops()
    status = json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]
    assert status["held"] == 1 and status["held_comments"] == 1
    assert not ctx.alarms


def test_b_a_read_that_errors_concludes_nothing(tmp_path, monkeypatch, request):
    """Rule B: a detail read answered with an error leaves the card unknown and the pass unclean,
    so the dirty card is compared again (the sweep is too long to be what repairs it)."""
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx = _ctx(tmp_path, monkeypatch, request, sweep_share=0)
    a, _ = _mirrored(ctx)
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(50, 5))
    ctx.converge()
    ctx.passes()
    ctx.sql("UPDATE task_comments SET body = ? WHERE task_id = ?", T(51, 5), a)
    ctx.wire.fault("MirrorDetail", lambda *x: (200, {}, b'{"errors":[{"message":"detail unavailable"}]}'))
    ctx.passes()
    status = json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]
    assert status["clean"] is False and ctx.diffs()
    ctx.passes()
    assert not ctx.diffs()

    def partial(*args):  # data for the issue, its comment list null, and an error beside it
        from hermes_cli import linear_client as lc

        status, headers, raw = lc.http_post(*args)
        reply = json.loads(raw)
        for node in reply["data"]["issues"]["nodes"]:
            node["comments"] = None
        reply["errors"] = [{"message": "comments unavailable", "path": ["issues", "nodes", 0, "comments"]}]
        return status, headers, json.dumps(reply).encode()
    ctx.sql("UPDATE task_comments SET body = ? WHERE task_id = ?", T(52, 5), a)
    ctx.wire.fault("MirrorDetail", partial)
    before = len(ctx.wire.log)
    ctx.passes()
    assert not {"CommentCreate", "CommentUpdate"} & set(ctx.wire.ops(before))
    ctx.passes()
    assert not ctx.diffs()


def test_b_every_child_page_is_read_before_a_conclusion(ctx):
    """Rule B: comments past the first page are read; an unreadable page means no create and no
    delete from that card this pass."""
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx.fake.child_page["comments"] = 2
    a, b = _mirrored(ctx)
    ctx.kb.link_tasks(ctx.conn, a, ctx.card(20), kind="derived-from")
    for i in range(5):
        ctx.kb.add_comment(ctx.conn, a, "fixture", T(60 + i, 4))
    ctx.converge()
    last = ctx.kb.list_comments(ctx.conn, a)[-1].id
    ctx.sql("UPDATE task_comments SET body = ? WHERE id = ?", T(70, 4), last)
    before = len(ctx.wire.log)
    ctx.passes()
    ops = ctx.wire.ops(before)
    assert "CommentUpdate" in ops and "CommentCreate" not in ops and "MoreComments" in ops
    assert not ctx.diffs()
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(80, 4))
    ctx.wire.fault("MoreComments", lambda *x: (200, {}, b'{"errors":[{"message":"page unavailable"}]}'))
    before = len(ctx.wire.log)
    ctx.passes()
    assert "CommentCreate" not in ctx.wire.ops(before)
    assert json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]["clean"] is False
    ctx.passes()
    assert not ctx.diffs()


def test_record_moved_after_the_listing_gets_at_most_one_write_then_none(ctx):
    """The named provider limit: a record moved to another team after this pass listed it can get
    the writes that pass still owes it (here one); the next pass lists it outside the team, writes
    nothing, alarms once."""
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, _ = _mirrored(ctx)
    _, _, _, rid = ctx.expected()

    def list_then_move(*args):
        from hermes_cli import linear_client as lc

        reply = lc.http_post(*args)
        ctx.fake.issues[rid("card", a)]["teamId"] = OTHER_TEAM
        return reply
    ctx.wire.fault("MirrorIssues", list_then_move)
    start = len(ctx.wire.log)
    for seed in (90, 91, 92):
        ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", T(seed, 3), a)
        ctx.passes()
    to_a = [op for _, op, v, _ in ctx.wire.log[start:] if op in ms._MUTATIONS
            and rid("card", a) in (v.get("id"), (v.get("input") or {}).get("issueId"))]
    assert to_a == ["IssueUpdate"], to_a
    assert len(ctx.alarms) == 1 and "foreign_record" in ctx.alarms[0]
    status = json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]
    assert status["pending"] == 1 and status["clean"] is False  # the moved card was not compared


def test_a_bad_board_key_is_skipped_never_joined_into_a_path(ctx, capsys):
    """A config key that is not a canonical slug is skipped with one line by every verb and by the
    loop: bulk resume leaves the kill switch alone, and the pass still runs for the real board."""
    from hermes_cli import kanban_mirror_sender as ms

    ctx.card(1)
    ctx.enroll(extra={"../KILL": {"namespace": NAMESPACE, "destination": TEAM}})
    ctx.home.mkdir(parents=True)
    (ctx.home / "KILL").touch()
    assert ms.main(["pause", "--resume"]) == 0 and (ctx.home / "KILL").exists()
    assert ms.main(["pause"]) == 0 and sorted(p.name for p in (ctx.home / "paused").iterdir()) == [BOARD]
    assert ms.main(["status"]) == 0
    out = capsys.readouterr().out
    assert out.count("skipped: board key '../KILL'") == 3 and "resumed: " + BOARD in out
    assert ms.pause_flag(ctx.home, "../KILL", ms.mirror_boards()) is None
    (ctx.home / "KILL").unlink()
    ms.main(["pause", "--resume"])
    ctx.passes(2)
    assert not ctx.diffs() and len(ctx.alarms) == 1 and "'../KILL'" in ctx.alarms[0]


def test_d_a_pass_longer_than_the_poll_interval_stretches_it(ctx, monkeypatch):
    """Rule D: time.sleep refuses a negative length; the wait after a long pass is clamped to 0."""
    clock, starts = ctx.clock, []

    def strict_sleep(s):
        if s < 0:
            raise ValueError("sleep length must be non-negative")
        clock.t += s

    def long_pass():
        starts.append(clock.now())
        clock.t += 61
        if len(starts) == 2:
            raise Killed()
    ctx.sender.sleep = strict_sleep
    monkeypatch.setattr(ctx.sender, "run_pass", long_pass)
    with pytest.raises(Killed):
        ctx.sender.run()
    assert starts[1] - starts[0] == 61


def test_d_board_arguments_must_be_enrolled_slugs(ctx, capsys):
    """Rule D: a board argument is checked before any flag file is touched."""
    from hermes_cli import kanban_mirror_sender as ms

    (ctx.home / "paused").mkdir(parents=True)
    (ctx.home / "KILL").touch()
    for bad in ("../KILL", "not-enrolled", f"{BOARD}/../../KILL"):
        assert ms.main(["pause", "--resume", "--board", bad]) == 2
        assert ms.main(["pause", "--board", BOARD, "--board", bad]) == 2
    assert (ctx.home / "KILL").exists() and list((ctx.home / "paused").iterdir()) == []
    assert "refused: not an enrolled board" in capsys.readouterr().out
    assert ms.main(["pause", "--board", BOARD]) == 0 and (ctx.home / "paused" / BOARD).exists()


# --- operator rulings at the Prism round cap ----------------------------------------------------

def test_a_child_shown_foreign_by_the_detail_read_gets_no_request_after_it(tmp_path, monkeypatch, request):
    """A detail read that shows one of our ids in another team removes it from the owned set before
    any write of the batch: no comment, no relation endpoint, nothing, for the rest of the pass."""
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx = _ctx(tmp_path, monkeypatch, request)
    a, _ = _mirrored(ctx)
    c = ctx.card(20)
    ctx.converge()
    _, _, _, rid = ctx.expected()
    ctx.kb.link_tasks(ctx.conn, a, c, kind="derived-from")  # a relation a -> c is now wanted
    ctx.kb.add_comment(ctx.conn, c, "fixture", T(50, 5))
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(51, 5))  # a write the pass still sends, after the read

    def move_then_read(*args):
        from hermes_cli import linear_client as lc

        ctx.fake.issues[rid("card", c)]["teamId"] = OTHER_TEAM
        return lc.http_post(*args)
    ctx.wire.fault("MirrorDetail", move_then_read)
    start = len(ctx.wire.log)
    ctx.passes()
    detail = next(i for i, (_, op, _, _) in enumerate(ctx.wire.log) if i >= start and op == "MirrorDetail")
    after = [(op, body) for _, op, _, body in ctx.wire.log[detail + 1:]]
    assert after and not [op for op, body in after if rid("card", c).encode() in body], after
    assert not ctx.fake.comments or all(x["issueId"] != rid("card", c) for x in ctx.fake.comments.values())
    assert not [r for r in ctx.fake.relations.values() if r["relatedIssueId"] == rid("card", c)
                and r["type"] == "related"]
    assert len(ctx.alarms) == 1 and "foreign_record" in ctx.alarms[0] and f"card={c}" in ctx.alarms[0]
    assert "RelationCreate" not in [op for op, _ in after] and ms.FOREIGN in ctx.alarms[0]


def test_a_pass_older_than_max_pass_s_ends_and_the_next_starts_with_a_fresh_listing(ctx):
    """The bound on the provider limit: no request leaves later than max_pass_s after the first
    listing reply, Retry-After included. The pass ends unclean; the next pass lists afresh first."""
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, b = _mirrored(ctx)
    for cid, seed in ((a, 60), (b, 61)):
        ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", T(seed, 3), cid)
    ctx.wire.fault("IssueUpdate", Wire.limited(int(ms.Config().max_pass_s) + 100))
    start = len(ctx.wire.log)
    ctx.sender.run_pass()
    first = ctx.wire.ops(start)
    assert first[-1] == "IssueUpdate" and first.count("IssueUpdate") == 1, first  # nothing after the wait
    status = json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]
    assert status["expired"] == 1 and status["clean"] is False and ctx.diffs()
    start = len(ctx.wire.log)
    ctx.sender.run_pass()
    ops = ctx.wire.ops(start)
    assert ops.index("MirrorIssues") < ops.index("IssueUpdate") and not ctx.diffs(), ops


# --- round 4 rulings (second-vendor read): one case per rule, each fails with its rule removed -----

def _status(ctx: Ctx) -> dict:
    return json.loads((ctx.home / "status.json").read_text(encoding="utf-8-sig"))[BOARD]


def test_1_a_lost_marker_is_found_by_reading_the_id_the_create_names(ctx):
    """Rule 1: the marker is gone from the remote description, so no listing shows the issue. The
    create is answered duplicate-id; the sender reads that id, finds it in the team and updates it,
    which restores the marker. The same case in another team gets no write and one alarm line."""
    a, b = _mirrored(ctx)
    _, _, _, rid = ctx.expected()
    ctx.fake.issues[rid("card", a)]["description"] = ""
    ctx.fake.issues[rid("card", b)].update(description="", teamId=OTHER_TEAM)
    start = len(ctx.wire.log)
    ctx.passes()
    log = ctx.wire.log[start:]
    assert [op for _, op, _, _ in log].count("IssueCreate") == 2
    assert ctx.fake.issues[rid("card", a)]["description"].endswith(f"card={a}")
    to_b = [op for _, op, v, _ in log if op in ("IssueUpdate", "IssueUnarchive", "IssueArchive")
            and v.get("id") == rid("card", b)]
    assert to_b == [] and len(ctx.alarms) == 1 and f"card={b}" in ctx.alarms[0]
    ctx.fake.issues[rid("card", b)]["teamId"] = TEAM  # moved back by hand
    ctx.passes()
    assert not ctx.diffs()


def test_2_a_card_the_projection_now_refuses_is_archived_an_error_is_not(ctx, monkeypatch):
    """Rule 2: a definite refusal (non-synthetic title) archives the card's issue; a projection
    error (the board unreadable for b) archives nothing and leaves the pass unclean."""
    from hermes_cli import kanban_mirror_egress as eg

    a, b = _mirrored(ctx)
    c = ctx.card(20)
    ctx.converge()
    _, _, _, rid = ctx.expected()
    ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", "alpha nas-07.internal", c)
    real = eg.prepare

    def unreadable_for_b(conn, board, ids, **kw):
        ids = list(ids)
        return (None, eg.Outcome(False, eg.SOURCE_UNREADABLE)) if b in ids else real(conn, board, ids, **kw)
    monkeypatch.setattr(eg, "prepare", unreadable_for_b)
    ctx.passes()
    assert ctx.fake.issues[rid("card", c)]["archivedAt"] is not None
    assert ctx.fake.issues[rid("card", a)]["archivedAt"] is None and ctx.fake.issues[rid("card", b)]["archivedAt"] is None
    assert _status(ctx)["refused"] == 1 and _status(ctx)["clean"] is False


def test_3_child_work_is_bounded_and_rotates_so_every_card_is_reached(ctx, monkeypatch):
    """Rule 3: a fully dirty board of 12 cards with child work for 4 cards a pass: no pass compares
    more than 4, the cursor reaches every card in 3 passes, the watermark does not move while dirty
    cards were left uncompared, and the first clean lap moves it. Then remote drift on any card is
    repaired by the sweep alone within ceil(12 / 4) passes."""
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    monkeypatch.setattr(ms.Sender, "_cap", lambda self, pages: 4)
    for n in range(12):
        ctx.kb.add_comment(ctx.conn, ctx.card(n * 10), "fixture", T(n, 4))

    def compared(n):
        out = []
        for _ in range(n):
            before = len(ctx.wire.log)
            ctx.passes()
            out.append({i for _, op, v, _ in ctx.wire.log[before:] if op == "MirrorDetail" for i in v["ids"]})
        return out
    first = compared(3)
    assert all(len(p) <= 4 for p in first) and len(set().union(*first)) == 12 and not ctx.diffs()
    assert _status(ctx)["revision"] == 0 and _status(ctx)["swept_at"] is None
    compared(3)  # the first clean lap ends: every card compared since it began
    assert _status(ctx)["revision"] > 0 and _status(ctx)["swept_at"] is not None
    for c in ctx.fake.comments.values():
        c["body"] = "drifted"
    later = compared(3)
    assert all(len(p) <= 4 for p in later) and not ctx.diffs()


def test_6_every_relation_page_is_read_and_a_short_read_concludes_nothing(ctx):
    """Rule 6: relations are read to their last page (one relation a page here): a wanted relation
    past page one is not sent again, a removed link past page one is counted held, and a page that
    errors means no child work for that card and an unclean pass. A listing answered 408 with an
    empty body concludes nothing either."""
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    ctx.fake.child_page["relations"] = 1
    a = ctx.card(1)
    kids = [ctx.card(10 * n) for n in (1, 2, 3)]
    for k in kids:
        ctx.kb.link_tasks(ctx.conn, a, k)
    ctx.converge()
    before = len(ctx.wire.log)
    ctx.passes()
    ops = ctx.wire.ops(before)
    assert "MoreRelations" in ops and "RelationCreate" not in ops
    ctx.kb.unlink_tasks(ctx.conn, a, kids[-1])
    ctx.held.append((a, "blocks", kids[-1]))
    ctx.passes()
    assert _status(ctx)["held"] == 1
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(5, 4))
    ctx.wire.fault("MoreRelations", lambda *x: (200, {}, b'{"errors":[{"message":"page unavailable"}]}'))
    before = len(ctx.wire.log)
    ctx.passes()
    assert "CommentCreate" not in ctx.wire.ops(before) and _status(ctx)["clean"] is False
    ctx.wire.fault("MirrorIssues", lambda *x: (408, {}, b"{}"))
    before = len(ctx.wire.log)
    ctx.passes()
    assert ctx.wire.ops(before) == ["MirrorIssues"] and _status(ctx)["clean"] is False
    ctx.passes()
    assert not ctx.diffs()


def test_7_an_id_seen_in_another_team_stays_denied_for_the_rest_of_the_pass(ctx):
    """Rule 7: the first listing shows c in another team; a create makes the pass list again and
    that reply shows c in the team (a stale team field). c stays denied: no write names it, not even
    as the endpoint of the relation a -> c the pass now wants."""
    from hermes_cli import kanban_mirror_sender as ms

    a, c = ctx.card(1), ctx.card(20)
    ctx.converge()
    _, _, _, rid = ctx.expected()
    ctx.kb.link_tasks(ctx.conn, a, c, kind="derived-from")
    ctx.card(30)  # a create: the pass lists a second time

    def foreign_then_back(*args):
        from hermes_cli import linear_client as lc

        ctx.fake.issues[rid("card", c)]["teamId"] = OTHER_TEAM
        try:
            return lc.http_post(*args)
        finally:
            ctx.fake.issues[rid("card", c)]["teamId"] = TEAM
    ctx.wire.fault("MirrorIssues", foreign_then_back)
    start = len(ctx.wire.log)
    ctx.passes()
    first = next(i for i in range(start, len(ctx.wire.log)) if ctx.wire.log[i][1] == "MirrorIssues")
    sent = [(op, v) for _, op, v, _ in ctx.wire.log[first + 1:] if op in ms._MUTATIONS]
    assert sent and not [op for op, v in sent if rid("card", c) in json.dumps(v)], sent
    assert ctx.wire.ops(start).count("MirrorIssues") == 2
    assert len(ctx.alarms) == 1 and f"card={c}" in ctx.alarms[0]
    ctx.passes()
    assert not ctx.diffs()


def test_8_a_token_mint_429_is_pacing_not_an_auth_failure(ctx, monkeypatch):
    """Rule 8: the token endpoint's 429 waits out its Retry-After and the pass goes on; no alarm."""
    ctx.card(1)
    real, mints = ctx.fake._handle, []

    def handle(path, headers, raw):
        if path == "/oauth/token":
            mints.append(ctx.clock.now())
            if len(mints) == 1:
                return 429, {"error": "slow down"}, {"Retry-After": "120"}
        return real(path, headers, raw)
    monkeypatch.setattr(ctx.fake, "_handle", handle)
    ctx.passes()
    assert len(mints) == 2 and mints[1] - mints[0] >= 120 and not ctx.alarms and not ctx.diffs()


# --- last push before the fresh outside read: the two rules no test needed ----------------------

def test_the_cursor_moves_only_over_contiguously_compared_cards(ctx, monkeypatch):
    """Cursor contiguity: the first detail chunk of a pass fails and the second succeeds. The cursor
    stays where it was, so the next pass compares the failed chunk first instead of skipping it."""
    from hermes_cli import kanban_mirror_sender as ms

    monkeypatch.setattr(ms.Sender, "_cap", lambda self, pages: 4)
    monkeypatch.setattr(ms, "DETAIL_BATCH", 2)
    monkeypatch.setattr(ms.Sender, "_dirty", lambda self, b, since: set())  # a quiet board: sweep only
    for n in range(8):
        ctx.card(n * 10)
    ctx.converge()
    ctx.passes(2)
    cursor = _status(ctx)["cursor"]
    ctx.wire.fault("MirrorDetail", lambda *x: (200, {}, b'{"errors":[{"message":"detail unavailable"}]}'))
    before = len(ctx.wire.log)
    ctx.passes()
    chunks = [v["ids"] for _, op, v, _ in ctx.wire.log[before:] if op == "MirrorDetail"]
    assert len(chunks) == 2 and _status(ctx)["cursor"] == cursor, (chunks, _status(ctx)["cursor"], cursor)
    before = len(ctx.wire.log)
    ctx.passes()
    nxt = [v["ids"] for _, op, v, _ in ctx.wire.log[before:] if op == "MirrorDetail"]
    assert nxt and nxt[0] == chunks[0], (nxt, chunks)


def test_the_team_pin_refuses_a_mutation_an_earlier_check_let_through(ctx, monkeypatch):
    """The team pin is the backstop under every mutation: with a planted bug that writes to an id
    this pass does not own, and one that creates in another team, neither request leaves; the board
    halts with one team_pin_refused line."""
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, _ = _mirrored(ctx)
    real = ms.Sender._sync

    def buggy_sync(self, b, rid, got, want):
        self._write(b, "IssueUpdate", {"id": "not-ours", "input": want})
        self._write(b, "IssueCreate", {"input": {"id": "elsewhere", "teamId": OTHER_TEAM, **want}})
        return real(self, b, rid, got, want)
    monkeypatch.setattr(ms.Sender, "_sync", buggy_sync)
    ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", T(95, 3), a)
    start = len(ctx.wire.log)
    ctx.passes(2)
    sent = b"".join(body for _, _, _, body in ctx.wire.log[start:])
    assert b"not-ours" not in sent and b"elsewhere" not in sent and OTHER_TEAM.encode() not in sent
    assert len(ctx.alarms) == 1 and ms.HALT_PIN in ctx.alarms[0], ctx.alarms


# --- last push on this card: three malformed-reply holes from the fifth outside read -------------

def test_a_foreign_node_then_an_in_team_copy_of_the_same_id_gets_no_mutation(ctx):
    """The team check runs over every node of a listing before it is keyed by id: a foreign node
    followed by an in-team copy of the same id leaves that id denied, and nothing is written to it."""
    from hermes_cli import kanban_mirror_sender as ms
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, _ = _mirrored(ctx)
    _, _, _, rid = ctx.expected()
    target = rid("card", a)

    def contradictory(*args):  # the actual foreign node first, then a stale in-team copy
        from hermes_cli import linear_client as lc

        status, headers, raw = lc.http_post(*args)
        reply = json.loads(raw)
        nodes = reply["data"]["issues"]["nodes"]
        mine = [n for n in nodes if n["id"] == target]
        foreign = copy.deepcopy(mine[0])
        foreign["team"] = {"id": OTHER_TEAM}
        reply["data"]["issues"]["nodes"] = [foreign] + nodes
        return status, headers, json.dumps(reply).encode()
    ctx.sql("UPDATE tasks SET title = ? WHERE id = ?", T(96, 3), a)
    ctx.wire.fault("MirrorIssues", contradictory, when=lambda v: v.get("after") is None)
    start = len(ctx.wire.log)
    ctx.passes()
    to_a = [op for _, op, v, _ in ctx.wire.log[start:] if op in ms._MUTATIONS
            and target in (v.get("id"), (v.get("input") or {}).get("issueId"),
                           (v.get("input") or {}).get("relatedIssueId"))]
    assert to_a == [], to_a
    assert any("foreign_record" in line for line in ctx.alarms), ctx.alarms
    assert _status(ctx)["clean"] is False


def test_a_page_without_a_boolean_has_next_page_is_incomplete(ctx):
    """``pageInfo: {}`` on a child list concludes nothing: no child write, and the pass is unclean."""
    from hermes_cli.kanban_mirror_egress import synthetic_text as T

    a, _ = _mirrored(ctx)
    ctx.converge()
    ctx.kb.add_comment(ctx.conn, a, "fixture", T(97, 4))

    def no_flag(*args):
        from hermes_cli import linear_client as lc

        status, headers, raw = lc.http_post(*args)
        reply = json.loads(raw)
        for node in reply["data"]["issues"]["nodes"]:
            for kind in ("comments", "relations"):
                node[kind]["pageInfo"] = {}
        return status, headers, json.dumps(reply).encode()
    ctx.wire.fault("MirrorDetail", no_flag)
    before = len(ctx.wire.log)
    ctx.passes()
    assert not {"CommentCreate", "CommentUpdate", "RelationCreate"} & set(ctx.wire.ops(before))
    assert _status(ctx)["clean"] is False
    ctx.passes()
    assert not ctx.diffs()


def test_a_locked_database_ends_that_boards_pass_unclean_and_the_loop_goes_on(ctx, monkeypatch):
    """Another connection holds a real exclusive lock on the board: the sender's open fails, that
    board's pass ends unclean with the status still written, ``run()`` keeps looping, and the next
    pass after the lock is released converges."""
    import sqlite3

    from hermes_cli import kanban_mirror_sender as ms

    monkeypatch.setenv("HERMES_KANBAN_BUSY_TIMEOUT_MS", "50")
    ctx.card(1)
    ctx.conn.execute("PRAGMA journal_mode=DELETE")  # under WAL a writer's lock does not shut out readers
    locker = sqlite3.connect(str(ctx.kb.kanban_db_path(BOARD)), isolation_level=None, timeout=0.05)
    locker.execute("BEGIN EXCLUSIVE")
    passes, before = [], len(ctx.wire.log)
    real_pass = ms.Sender.run_pass

    def counted(self):
        passes.append(1)
        if len(passes) == 2:
            assert _status(ctx)["clean"] is False and _status(ctx)["failed"] >= 1
            assert len(ctx.wire.log) == before  # nothing was sent while the board was locked
            locker.rollback()
        if len(passes) > 3:
            raise Killed()
        return real_pass(self)
    monkeypatch.setattr(ms.Sender, "run_pass", counted)
    try:
        with pytest.raises(Killed):
            ctx.sender.run()
    finally:
        locker.close()
    assert len(passes) == 4 and _status(ctx)["clean"] is True and not ctx.diffs()
