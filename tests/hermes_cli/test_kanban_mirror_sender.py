"""Standalone kanban mirror sender (store slice 2, S2-D), hermetic against the loopback Linear fake.

``test_isolated_sender_fault_and_toggle_matrix`` is the card's proving test. One isolated kanban home,
one synthetic board enrolled for capture and (by its owner's config) for the mirror, the fake from
``tests/live/fake_linear.py`` wrapped with fault injection, and a virtual clock. In order:

1. no bypass of the gate: a board the owner has not enrolled, a destination that is not the started
   team, and the kill switch each send nothing at all;
2. a reply dropped after apply, a rate limit with ``Retry-After`` and a create the provider already
   holds: every record lands exactly once under its caller id, nothing is sent inside the
   ``Retry-After`` window, and the destination equals the board;
3. a hung update applied late (replies reordered): the next revision of that issue is not sent until
   the earlier one is confirmed by read-back, the latest generation wins, and a kanban verb committed
   while the request hangs is not delayed (no transaction is held across the network);
4. the sender killed between apply and ack, at two cuts, then restarted: nothing lost, no create sent
   twice;
5. the board disabled, written to, and re-enabled: pending work plus the writes made while off are
   delivered with no duplicate identity;
6. pause: no new write, the uncertain write is shown and resolved, QUIESCENT only after it is known,
   nothing dropped; resume drains;
7. ambiguous auth and config errors and a write never confirmed by its deadline: sending halts for
   the board with exactly ONE alarm line, every capture row is kept, kanban verbs keep working, and
   the bounded back-off sends no retry storm; the next start recovers.

``test_fence_mutant_lets_a_late_old_write_win`` removes the fence and shows step 3 then fails.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

from tests.live.fake_linear import FakeLinear
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_capture as cap
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_mirror_sender as ms
from hermes_cli.kanban_mirror_egress import synthetic_text

BOARD = "mirror-synthetic"
NAMESPACE = "sandbox-mirror-e2e"
TEAM = str(uuid.UUID(int=0x5E17D))
OTHER_TEAM = str(uuid.UUID(int=0xBAD))


class FakeClock(ms.Clock):
    """Virtual time for deadlines, back-off and pacing, plus the real time that has passed (so a
    provider-side hang counts); a short real sleep lets late applies land."""

    def __init__(self) -> None:
        self.t, self.r0 = 1_800_000_000.0, time.monotonic()

    def now(self) -> float:
        return self.t + (time.monotonic() - self.r0)

    def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)
        time.sleep(min(max(0.0, seconds), 0.03))


class _Drop(Exception):
    """Raised in the fake's handler: the connection closes with no reply."""


class FaultyLinear(FakeLinear):
    """The S2-A fake plus scripted faults per operation and a request log on the virtual clock."""

    def __init__(self, clock: FakeClock, **kw) -> None:
        super().__init__(**kw)
        self.clock = clock
        self.faults: list[dict] = []
        self.log: list[tuple[float, str, dict]] = []  # (virtual time, op, variables) per request
        self.applied: list[tuple[float, str, dict]] = []  # (real time, op, variables) per applied mutation
        self._flock = threading.Lock()

    def __enter__(self):
        super().__enter__()
        self._server.handle_error = lambda *a: None  # dropped and late replies are expected
        return self

    def fault(self, op: str, kind: str, *, times=1, when=None, hang_s: float = 0.8, retry_after: str = "30"):
        self.faults.append({"op": op, "kind": kind, "times": times, "when": when,
                            "hang_s": hang_s, "retry_after": retry_after})

    def _take(self, op: str, variables: dict):
        for f in self.faults:
            if f["op"] == op and f["times"] != 0 and (f["when"] is None or f["when"](variables)):
                if f["times"] is not None:
                    f["times"] -= 1
                return f
        return None

    def _handle(self, path, headers, raw):
        if path == "/oauth/token":
            return super()._handle(path, headers, raw)
        req = json.loads(raw)
        op, var = req.get("operationName"), req.get("variables") or {}
        with self._flock:
            self.log.append((self.clock.now(), op, var))
            f = self._take(op, var)
        kind = f and f["kind"]
        if kind == "ratelimit":
            return 429, {"errors": [{"message": "Rate limit exceeded", "extensions": {"code": "RATELIMITED"}}]}, {
                "Retry-After": f["retry_after"]}
        if kind == "auth":
            return 401, {"errors": [{"message": "Authentication required",
                                     "extensions": {"code": "AUTHENTICATION_ERROR"}}]}, {}
        if kind == "config":
            return 200, {"data": None, "errors": [{"message": "Argument Validation Error",
                                                   "extensions": {"code": "INVALID_INPUT"}}]}, {}
        if kind == "blackhole":  # never applied, never answered
            time.sleep(f["hang_s"])
            raise _Drop()
        if kind == "hang":  # answered (and applied) after the client gave up: a reordered reply
            time.sleep(f["hang_s"])
        out = super()._handle(path, headers, raw)
        if req["query"].lstrip().startswith("mutation") and not out[1].get("errors"):
            self.applied.append((time.monotonic(), op, var))
        if kind == "drop":  # applied, reply lost
            raise _Drop()
        return out

    # --- what the destination holds
    def mutations_of(self, op: str) -> list[dict]:
        return [v for _, o, v in self.log if o == op]

    def sent_mutations(self) -> int:
        return sum(o in ms.MUTATIONS for _, o, _ in self.log)


class _Ctx:
    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.root = tmp_path / ".hermes"
        self.profile_home = self.root / "profiles" / "worker"
        self.profile_home.mkdir(parents=True)
        monkeypatch.setenv("HERMES_HOME", str(self.profile_home))
        for var in ("HERMES_KANBAN_HOME", "HERMES_KANBAN_DB", "HERMES_KANBAN_BOARD"):
            monkeypatch.delenv(var, raising=False)
        assert kb.kanban_home().resolve() == self.root.resolve()
        self._mtime = 1_700_000_000_000_000_000
        self.conn = kbc.connect(board=BOARD)
        self.enrollment = cap.enroll(self.conn, NAMESPACE)
        self.clock = FakeClock()
        self.alarms: list[str] = []
        self.config(enrolled=False)

    def config(self, *, enrolled: bool = True, destination: str = TEAM) -> None:
        section = {"backend": {"boards": {BOARD: "linear-mirror"}},
                   "mirror": {"boards": {BOARD: {"namespace": NAMESPACE, "destination": destination}}}}
        if not enrolled:
            section = {"backend": {"boards": {}}, "mirror": {"boards": {}}}
        path = self.root / "config.yaml"
        path.write_text(yaml.safe_dump({"kanban": section}), encoding="utf-8")
        self._mtime += 1_000_000_000
        os.utime(path, ns=(self._mtime, self._mtime))  # the loader memoizes on the file signature

    def sender(self, fake: FaultyLinear, **cfg) -> ms.Sender:
        token = ms.mint_token(fake.token_url, "cid", "csecret")
        config = ms.SenderConfig(**{"request_timeout_s": 0.3, "poll_s": 2.0, **cfg})
        s = ms.Sender(team_id=TEAM, token=token, api_url=fake.api_url, config=config, clock=self.clock,
                      alarm=self.alarms.append)
        s.clear_halts()
        s.resolve_states()
        return s

    def dirty(self) -> int:
        return self.conn.execute("SELECT count(*) FROM kanban_capture_dirty").fetchone()[0]

    def inflight(self) -> int:
        st = ms.open_state()
        try:
            return st.execute("SELECT count(*) FROM inflight").fetchone()[0]
        finally:
            st.close()

    def drain(self, sender: ms.Sender, rounds: int = 400) -> None:
        for _ in range(rounds):
            sender.run(rounds=1)
            if self.dirty() == 0 and self.inflight() == 0:
                return
            self.clock.sleep(sender.cfg.poll_s)
        raise AssertionError(f"not drained: dirty={self.dirty()} inflight={self.inflight()}")

    def rid(self, kind: str, key) -> str:
        return ms.remote_id(NAMESPACE, self.enrollment.enrollment_id, kind, str(key))

    def assert_mirrored(self, fake: FaultyLinear) -> None:
        """The destination holds exactly the board: one record per identity, latest content."""
        cards = {r[0]: r for r in self.conn.execute("SELECT id, title, status FROM tasks")}
        assert set(fake.issues) == {self.rid("card", c) for c in cards}, "issue identities"
        for cid, (_, title, status) in cards.items():
            rec = fake.issues[self.rid("card", cid)]
            assert rec["title"] == title, (cid, rec["title"], title)
            assert rec["stateId"] == fake.states[status.capitalize()], (cid, status)
            assert rec["teamId"] == TEAM
        comments = self.conn.execute("SELECT id, body FROM task_comments").fetchall()
        assert set(fake.comments) == {self.rid("comment", c) for c, _ in comments}, "comment identities"
        for cid, body in comments:
            assert fake.comments[self.rid("comment", cid)]["body"] == body
        links = self.conn.execute("SELECT parent_id, child_id FROM task_links").fetchall()
        assert set(fake.relations) == {self.rid("link", f"{p}>{c}") for p, c in links}, "relation identities"
        for kind in ("IssueCreate", "CommentCreate", "RelationCreate"):
            applied = [v["input"]["id"] for _, o, v in fake.applied if o == kind]
            assert len(applied) == len(set(applied)), f"{kind} applied twice"


def _card(ctx: _Ctx, seed: int) -> str:
    return kb.create_task(ctx.conn, title=synthetic_text(seed, 4), body=synthetic_text(seed + 1, 10))


def _new_fake(ctx: _Ctx) -> FaultyLinear:
    return FaultyLinear(ctx.clock, team_id=TEAM, client_id="cid", client_secret="csecret")


def test_isolated_sender_fault_and_toggle_matrix(tmp_path, monkeypatch):
    ctx = _Ctx(tmp_path, monkeypatch)
    p, c, d = _card(ctx, 1), _card(ctx, 3), _card(ctx, 5)
    kb.link_tasks(ctx.conn, p, c)
    kb.link_tasks(ctx.conn, p, d, kind="derived-from")
    kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(7, 6))
    kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(8, 6))

    with _new_fake(ctx) as fake:
        s = ctx.sender(fake)
        setup_requests = len(fake.log)

        # 1. no bypass of the gate -------------------------------------------------------------
        s.run(rounds=3)
        assert len(fake.log) == setup_requests, "a board the owner has not enrolled was sent"
        ctx.config(enrolled=True, destination=OTHER_TEAM)
        s.run(rounds=3)
        assert len(fake.log) == setup_requests, "a board enrolled for another destination was sent"
        ctx.config(enrolled=True)
        kill = ms.state_dir() / "KILL"
        kill.write_text("")
        s.run(rounds=3)
        assert len(fake.log) == setup_requests, "the kill switch was bypassed"
        kill.unlink()
        dirty_before = ctx.dirty()
        assert dirty_before == 3 + 2 + 2

        # 2. dropped reply after apply, a rate limit, a create the provider already holds ----------
        fake.fault("IssueCreate", "drop", when=lambda v: v["input"]["id"] == ctx.rid("card", p))
        fake.fault("IssueCreate", "ratelimit", retry_after="30")
        fake.fault("CommentCreate", "drop")
        ctx.drain(s)
        ctx.assert_mirrored(fake)
        assert not ctx.alarms
        rl_index = next(i for i, (t, o, v) in enumerate(fake.log)
                        if o == "IssueCreate" and v["input"]["id"] != ctx.rid("card", p))
        rl_t = fake.log[rl_index][0]
        assert all(t >= rl_t + 30 for t, _, _ in fake.log[rl_index + 1:]), "sent inside Retry-After"
        creates = [v["input"]["id"] for v in fake.mutations_of("IssueCreate")]
        assert creates.count(ctx.rid("card", p)) == 1, "the dropped create was re-sent, not read back"
        # Every capture row was acknowledged at exactly the generation delivered.
        assert ctx.dirty() == 0

        # 3. hung update applied late: fence, latest generation wins, verbs not delayed -----------
        t1, t2 = synthetic_text(20, 3), synthetic_text(21, 3)
        fake.fault("IssueUpdate", "hang", when=lambda v: v["input"]["title"] == t1, hang_s=0.8)
        kb.edit_task(ctx.conn, c, title=t1)
        worker = threading.Thread(target=s.run, kwargs={"rounds": 1})
        worker.start()
        time.sleep(0.1)
        started = time.monotonic()
        kb.add_comment(ctx.conn, d, "fixture-author", synthetic_text(22, 5))  # a worker's write
        kb.edit_task(ctx.conn, c, title=t2)  # the next revision while t1 is unknown
        assert time.monotonic() - started < 0.25, "a kanban verb waited on the sender"
        worker.join()
        assert ctx.inflight() == 1, "the timed-out write must stay of unknown completion"
        ctx.drain(s)
        sent_t2 = next(i for i, (_, o, v) in enumerate(fake.log)
                       if o == "IssueUpdate" and v["input"].get("title") == t2)
        t1_applied = next(t for t, o, v in fake.applied if o == "IssueUpdate" and v["input"]["title"] == t1)
        t2_applied = next(t for t, o, v in fake.applied if o == "IssueUpdate" and v["input"]["title"] == t2)
        assert t1_applied < t2_applied, "the newer revision went out before the older one completed"
        assert sent_t2 > 0
        time.sleep(1.0)  # anything still hanging has landed by now
        assert fake.issues[ctx.rid("card", c)]["title"] == t2, "a late old write won"
        ctx.assert_mirrored(fake)

        # 4. killed between apply and ack, at two cuts, then restarted ------------------------------
        class Killed(BaseException):
            pass

        real_ack, real_settle = cap.ack, ms.Sender._settle

        def ack_then_die(*a, **k):
            monkeypatch.setattr(cap, "ack", real_ack)
            raise Killed()

        e = _card(ctx, 30)
        monkeypatch.setattr(cap, "ack", ack_then_die)  # state confirmed, capture ack lost
        with pytest.raises(Killed):
            s.run(rounds=1)
        f = _card(ctx, 32)
        kb.add_comment(ctx.conn, f, "fixture-author", synthetic_text(33, 4))

        def settle_then_die(self, *a, **k):
            monkeypatch.setattr(ms.Sender, "_settle", real_settle)
            raise Killed()

        monkeypatch.setattr(ms.Sender, "_settle", settle_then_die)  # applied, nothing recorded
        with pytest.raises(Killed):
            s.run(rounds=1)
        assert ctx.inflight() == 1
        s2 = ctx.sender(fake)  # restart: a fresh process state over the same files
        ctx.drain(s2)
        ctx.assert_mirrored(fake)
        creates = [v["input"]["id"] for v in fake.mutations_of("IssueCreate")]
        assert creates.count(ctx.rid("card", e)) == 1 and creates.count(ctx.rid("card", f)) == 1

        # 5. disabled, written to, re-enabled --------------------------------------------------
        ctx.config(enrolled=False)
        before = len(fake.log)
        g = _card(ctx, 40)
        kb.add_comment(ctx.conn, g, "fixture-author", synthetic_text(41, 4))
        kb.edit_task(ctx.conn, p, title=synthetic_text(42, 3))
        with ctx.conn:
            ctx.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (d,))
        kb.link_tasks(ctx.conn, p, g)
        s2.run(rounds=5)
        assert len(fake.log) == before, "a disabled board was sent"
        ctx.config(enrolled=True)
        ctx.drain(s2)
        ctx.assert_mirrored(fake)

        # 6. pause: no new write, the uncertain one resolves, then QUIESCENT ------------------------
        t3 = synthetic_text(50, 3)
        fake.fault("IssueUpdate", "hang", when=lambda v: v["input"]["title"] == t3, hang_s=0.6)
        kb.edit_task(ctx.conn, g, title=t3)
        s2.run(rounds=1)
        assert ms.pause([BOARD]) == [BOARD]
        st = ms.status()["boards"][BOARD]
        assert st["paused"] and len(st["uncertain"]) == 1 and not st["quiescent"]
        kb.edit_task(ctx.conn, p, title=synthetic_text(51, 3))
        mutations_before = fake.sent_mutations()
        for _ in range(200):
            s2.run(rounds=1)
            ctx.clock.sleep(2.0)
            if ms.status()["boards"][BOARD]["quiescent"]:
                break
        st = ms.status()["boards"][BOARD]
        assert st["quiescent"] and not st["uncertain"], st
        assert fake.sent_mutations() == mutations_before, "a write was sent while paused"
        assert st["outstanding"] >= 1, "the pending write must be kept, not dropped"
        ms.pause([BOARD], resume=True)
        ctx.drain(s2)
        ctx.assert_mirrored(fake)

        # 7a. ambiguous auth: halt, one alarm, work kept, verbs fine; next start recovers --------
        fake.fault("IssueUpdate", "auth")
        kb.edit_task(ctx.conn, e, title=synthetic_text(60, 3))
        for _ in range(5):
            s2.run(rounds=1)
        assert len(ctx.alarms) == 1 and "code=auth_failed" in ctx.alarms[0], ctx.alarms
        assert BOARD in ctx.alarms[0] and TEAM not in ctx.alarms[0]
        h = _card(ctx, 61)  # the board keeps running on SQLite
        kb.add_comment(ctx.conn, h, "fixture-author", synthetic_text(62, 3))
        assert ms.status()["boards"][BOARD]["halted"] == "auth_failed"
        assert ctx.dirty() >= 3
        sent = len(fake.log)
        s2.run(rounds=3)
        assert len(fake.log) == sent, "a halted board was sent"
        s3 = ctx.sender(fake)
        ctx.drain(s3)
        ctx.assert_mirrored(fake)

        # 7b. config error: halt, one more alarm ----------------------------------------------
        fake.fault("CommentCreate", "config")
        kb.add_comment(ctx.conn, h, "fixture-author", synthetic_text(70, 3))
        for _ in range(4):
            s3.run(rounds=1)
        assert len(ctx.alarms) == 2 and "code=provider_config" in ctx.alarms[1], ctx.alarms
        s4 = ctx.sender(fake)
        ctx.drain(s4)
        ctx.assert_mirrored(fake)

        # 7c. a write never confirmed: bounded back-off, then halt at the deadline ----------------
        t4 = synthetic_text(80, 3)
        fake.fault("IssueUpdate", "blackhole", times=None, when=lambda v: v["input"]["title"] == t4, hang_s=0.35)
        kb.edit_task(ctx.conn, h, title=t4)
        sent = len(fake.log)
        for _ in range(100):
            s4.run(rounds=1)
            ctx.clock.sleep(10.0)
            if len(ctx.alarms) == 3:
                break
        assert len(ctx.alarms) == 3 and "code=effect_unconfirmed" in ctx.alarms[2], ctx.alarms
        retries = len(fake.log) - sent
        assert retries <= 40, f"retry storm: {retries} requests for one unconfirmed write"
        assert ctx.inflight() == 1 and ctx.dirty() >= 1, "work must be kept on a halt"
        for _ in range(3):
            s4.run(rounds=1)
        assert len(ctx.alarms) == 3, "one alarm line per halt"


def test_fence_mutant_lets_a_late_old_write_win(tmp_path, monkeypatch):
    """Without the completion fence (an unknown write treated as done) the step-3 scenario ends on
    the OLD title: the assertion the matrix makes is what catches it."""
    ctx = _Ctx(tmp_path, monkeypatch)
    ctx.config(enrolled=True)
    c = _card(ctx, 3)

    def no_fence(self, kind, key, **_):
        with ms._txn(self.state):
            self.state.execute("DELETE FROM inflight WHERE kind = ? AND key = ?", (kind, key))

    with _new_fake(ctx) as fake:
        s = ctx.sender(fake)
        ctx.drain(s)
        monkeypatch.setattr(ms.Sender, "_resolve", no_fence)
        t1, t2 = synthetic_text(20, 3), synthetic_text(21, 3)
        fake.fault("IssueUpdate", "hang", when=lambda v: v["input"]["title"] == t1, hang_s=0.6)
        kb.edit_task(ctx.conn, c, title=t1)
        s.run(rounds=1)
        kb.edit_task(ctx.conn, c, title=t2)
        s.run(rounds=1)
        time.sleep(0.8)  # the hung old write lands
        assert fake.issues[ctx.rid("card", c)]["title"] == t1  # stale: the mutant is caught


def test_team_pin_refuses_foreign_team_and_unowned_issue():
    owned = {"issue-ours"}
    client = ms.LinearClient("http://127.0.0.1:9/graphql", "tok", TEAM, owned=lambda: set(owned),
                             post=lambda *a: pytest.fail("a refused mutation reached the wire"))
    for op, variables in (
        ("IssueCreate", {"input": {"id": "x", "teamId": OTHER_TEAM, "title": "a"}}),
        ("IssueUpdate", {"id": "issue-theirs", "input": {"title": "a"}}),
        ("IssueArchive", {"id": "issue-theirs"}),
        ("CommentCreate", {"input": {"issueId": "issue-theirs", "body": "a"}}),
        ("RelationCreate", {"input": {"issueId": "issue-ours", "relatedIssueId": "issue-theirs"}}),
        ("IssueDelete", {"id": "issue-ours"}),
    ):
        with pytest.raises(ms.TeamPinViolation):
            client.call(op, "mutation X { x }", variables)
    client.check_team_pin("IssueUpdate", {"id": "issue-ours", "input": {"title": "a"}})


def test_cli_help_and_single_owner(tmp_path, monkeypatch, capsys):
    _Ctx(tmp_path, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        ms.main(["--help"])
    assert exc.value.code == 0
    text = capsys.readouterr().out
    assert all(verb in text for verb in ("start", "status", "pause"))
    for var in (ms.ENV_CLIENT_ID, ms.ENV_CLIENT_SECRET, ms.ENV_TEAM_ID):
        monkeypatch.setenv(var, "x" if var != ms.ENV_TEAM_ID else TEAM)
    lock_path = ms.state_dir() / "sender.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    import fcntl

    with open(lock_path, "a+", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = []
        rc = ms.main(["start", "--once"], out=type("O", (), {"write": lambda self, s: out.append(s),
                                                             "flush": lambda self: None})())
        assert rc == 3 and "another sender owns" in "".join(out)
        assert ms.status()["sender_running"] is True
    assert ms.status()["sender_running"] is False
