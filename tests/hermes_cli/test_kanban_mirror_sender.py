"""Standalone kanban mirror sender (store slice 2, S2-D), hermetic against the loopback Linear fake.

``test_isolated_sender_fault_and_toggle_matrix`` is the card's proving test, one named case per rule
in the module docstring (b1..b7: the three results, read-back resolution, rejected revisions, pacing,
the gate at the wire, quarantine, pause) and per consistency guarantee (c: a stale overwrite is
repaired), plus the toggle/restart scenario: gate bypass, kill switch, dropped replies, Retry-After,
kills between apply and ack, disable/re-enable, auth and redirect halts, an unanswered write.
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
        # Reads lag writes (measured live): after an applied issue update or archive, the next
        # ``stale_reads`` reads of that issue return the row from before it.
        self.stale_reads = 0
        self._stale: dict[str, list] = {}  # issue id -> [reads left, view before the write]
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
        if kind == "redirect":  # an ambiguous configuration answer: never followed
            return 302, {}, {"Location": "http://127.0.0.1:9/graphql"}
        if kind == "blackhole":  # never applied, never answered
            time.sleep(f["hang_s"])
            raise _Drop()
        if kind == "hang":  # answered (and applied) after the client gave up: a reordered reply
            time.sleep(f["hang_s"])
        with self._flock:
            lag = self._stale.get(var.get("id")) if op == "Issue" else None
            if lag and lag[0] > 0:
                lag[0] -= 1
                return 200, {"data": {"issue": lag[1]}}, {}
            before = self.issues.get(var.get("id")) if op in ("IssueUpdate", "IssueArchive") else None
            before = self._issue_view(dict(before)) if before and self.stale_reads else None
        out = super()._handle(path, headers, raw)
        if before is not None and not out[1].get("errors"):
            self._stale[var["id"]] = [self.stale_reads, before]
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
        # Settle 120 virtual s: >= 60 rounds of >= 0.03 s real sleep, so >= 1.8 s real, longer than
        # any scripted hang (<= 0.8 s): a late write has landed before its settle re-read.
        config = ms.SenderConfig(**{"request_timeout_s": 0.3, "poll_s": 2.0, "settle_delay_s": 120.0, **cfg})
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

    def unsettled(self) -> int:
        st = ms.open_state()
        try:
            return st.execute("SELECT count(*) FROM remotes WHERE verify_at IS NOT NULL OR repair = 1").fetchone()[0]
        finally:
            st.close()

    def drain(self, sender: ms.Sender, rounds: int = 400, *, settled: bool = False) -> None:
        """Run until nothing is dirty or uncertain (and, with ``settled``, every settle re-read done)."""
        for _ in range(rounds):
            sender.run(rounds=1)
            if self.dirty() == 0 and self.inflight() == 0 and not (settled and self.unsettled()):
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



def _mirrored(tmp_path, monkeypatch, fake_kw=None):
    ctx = _Ctx(tmp_path, monkeypatch)
    ctx.config(enrolled=True)
    return ctx, FaultyLinear(ctx.clock, team_id=TEAM, client_id="cid", client_secret="csecret", **(fake_kw or {}))


def _titles_sent(fake: FaultyLinear, op: str, title: str) -> int:
    return sum(1 for v in fake.mutations_of(op) if v["input"].get("title") == title)


# --- the proving test: one named case per rule (B1-B7, C) plus the toggle/restart scenario --------

def case_toggle_kill_restart(tmp_path, monkeypatch):
    """Gate bypass, kill switch, dropped reply, Retry-After, killed between apply and ack (two cuts),
    disable/re-enable, auth and redirect halts with one alarm each, and a never-answered write:
    nothing lost, nothing duplicated, no retry storm, verbs never wait on the sender."""
    ctx = _Ctx(tmp_path, monkeypatch)
    p, c, d = _card(ctx, 1), _card(ctx, 3), _card(ctx, 5)
    kb.link_tasks(ctx.conn, p, c)
    kb.link_tasks(ctx.conn, p, d, kind="derived-from")
    kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(7, 6))
    kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(8, 6))

    with _new_fake(ctx) as fake:
        s = ctx.sender(fake)
        setup_requests = len(fake.log)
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
        assert ctx.dirty() == 3 + 2 + 2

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

        # verbs are never delayed by a request on the wire (no transaction held across the network)
        t1 = synthetic_text(20, 3)
        fake.fault("IssueUpdate", "hang", when=lambda v: v["input"]["title"] == t1, hang_s=0.8)
        kb.edit_task(ctx.conn, c, title=t1)
        worker = threading.Thread(target=s.run, kwargs={"rounds": 1})
        worker.start()
        time.sleep(0.1)
        started = time.monotonic()
        kb.add_comment(ctx.conn, d, "fixture-author", synthetic_text(22, 5))
        kb.edit_task(ctx.conn, c, title=synthetic_text(21, 3))
        assert time.monotonic() - started < 0.25, "a kanban verb waited on the sender"
        worker.join()
        ctx.drain(s, settled=True)
        ctx.assert_mirrored(fake)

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

        fake.fault("IssueUpdate", "auth")
        kb.edit_task(ctx.conn, e, title=synthetic_text(60, 3))
        for _ in range(5):
            s2.run(rounds=1)
        assert len(ctx.alarms) == 1 and "code=auth_failed" in ctx.alarms[0], ctx.alarms
        assert BOARD in ctx.alarms[0] and TEAM not in ctx.alarms[0]
        h = _card(ctx, 61)  # the board keeps running on SQLite
        kb.add_comment(ctx.conn, h, "fixture-author", synthetic_text(62, 3))
        assert ms.status()["boards"][BOARD]["halted"] == "auth_failed"
        sent = len(fake.log)
        s2.run(rounds=3)
        assert len(fake.log) == sent, "a halted board was sent"
        s3 = ctx.sender(fake)
        ctx.drain(s3)
        ctx.assert_mirrored(fake)

        fake.fault("CommentCreate", "redirect")
        kb.add_comment(ctx.conn, h, "fixture-author", synthetic_text(70, 3))
        for _ in range(4):
            s3.run(rounds=1)
        assert len(ctx.alarms) == 2 and "code=provider_config" in ctx.alarms[1], ctx.alarms
        s4 = ctx.sender(fake)
        ctx.drain(s4)
        ctx.assert_mirrored(fake)

        t4 = synthetic_text(80, 3)
        fake.fault("IssueUpdate", "blackhole", times=None, when=lambda v: v["input"]["title"] == t4, hang_s=0.35)
        kb.edit_task(ctx.conn, h, title=t4)
        sent = len(fake.log)
        for _ in range(100):
            s4.run(rounds=1)
            ctx.clock.sleep(10.0)
        retries = len(fake.log) - sent
        # Back-off doubles from 2 s to 300 s: at most 10 re-sends in 1000 s, each after one read-back
        # ladder and one team check; nothing else is sent for this write.
        sends = _titles_sent(fake, "IssueUpdate", t4)
        per_send = len(s4.cfg.readback_delays) + 2
        assert sends <= 10 and retries <= sends * per_send + per_send, (
            f"retry storm: {retries} requests ({sends} sends) in 1000 s for one unanswered write")
        assert ctx.inflight() == 1 and ctx.dirty() >= 1, "work must be kept"
        assert len(ctx.alarms) == 2
        fake.faults.clear()
        ctx.drain(s4)
        ctx.assert_mirrored(fake)


def case_b1_three_results(tmp_path, monkeypatch):
    def r(status, data=None, errors=None):
        return ms.Response(status, data, errors, {})

    def err(msg, code="INVALID_INPUT"):
        return [{"message": msg, "extensions": {"code": code}}]

    ok = {"issueUpdate": {"success": True, "issue": {"id": "x"}}}
    assert ms.classify("IssueUpdate", r(200, ok)) == ms.CONFIRMED
    assert ms.classify("IssueUpdate", r(200, None, err("Argument Validation Error"))) == ms.REJECTED_RESULT
    assert ms.classify("IssueUpdate", r(400, None, err("Entity not found"))) == ms.REJECTED_RESULT
    for resp in (r(429, None, err("Rate limit exceeded", "RATELIMITED")), r(200, {"issueUpdate": {"success": False}}),
                 r(200, None, err("conflict on insert")), r(200, None, err("something else", "INTERNAL"))):
        assert ms.classify("IssueUpdate", resp) == ms.UNCERTAIN, resp


def case_b2_uncertain_by_readback(tmp_path, monkeypatch):
    """An uncertain update is settled by read-back at once (no timer), or the same revision goes out
    again; a throttled replay of an applied create keeps its fence and the issue is not lost."""
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    c = _card(ctx, 3)
    with fake:
        s = ctx.sender(fake)
        ctx.drain(s)
        t = synthetic_text(60, 3)
        fake.fault("IssueUpdate", "blackhole", when=lambda v: v["input"]["title"] == t, hang_s=0.35)
        kb.edit_task(ctx.conn, c, title=t)
        ctx.drain(s, rounds=10)  # 20 virtual s: settled by read-back, not by elapsed time
        assert _titles_sent(fake, "IssueUpdate", t) == 2 and fake.issues[ctx.rid("card", c)]["title"] == t
        t2 = synthetic_text(61, 3)
        fake.fault("IssueUpdate", "drop", when=lambda v: v["input"]["title"] == t2)
        kb.edit_task(ctx.conn, c, title=t2)
        ctx.drain(s, rounds=10)
        assert _titles_sent(fake, "IssueUpdate", t2) == 1, "an applied update was sent again"

        d = _card(ctx, 5)
        rid = ctx.rid("card", d)
        fake.fault("IssueCreate", "drop")  # applied, reply lost
        fake.fault("IssueCreate", "ratelimit", retry_after="5")  # the replay is throttled
        s.run(rounds=1)
        assert rid in fake.issues and ctx.inflight() == 1
        fake.issues[rid]["_hide"] = len(s.cfg.readback_delays)  # a whole ladder misses it: replayed
        kb.delete_task(ctx.conn, d)
        for _ in range(3):
            ctx.clock.sleep(10.0)
            s.run(rounds=1)
        ctx.drain(s)
        assert fake.issues[rid]["archivedAt"], "the applied create was lost; its issue was left live"
    assert not ctx.alarms, ctx.alarms


def case_b2_reads_lag_writes(tmp_path, monkeypatch):
    """Linear's reads lag its writes: a create not yet readable does not quarantine its comment, a
    stale read-back of an applied update does not send it again, and a settle re-read that is stale
    at first is not a mismatch (no repair write)."""
    ctx, fake = _mirrored(tmp_path, monkeypatch, {"visibility_lag_s": 0.05})
    c = _card(ctx, 3)
    kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(40, 4))
    with fake:
        fake.stale_reads = 3
        s = ctx.sender(fake)
        ctx.drain(s, settled=True)
        ctx.assert_mirrored(fake)
        t = synthetic_text(60, 3)
        fake.fault("IssueUpdate", "drop", when=lambda v: v["input"]["title"] == t)  # applied, reply lost
        kb.edit_task(ctx.conn, c, title=t)
        ctx.drain(s, settled=True)
        assert _titles_sent(fake, "IssueUpdate", t) == 1, "a stale read-back sent an applied update again"
        assert len(fake.mutations_of("IssueUpdate")) == 1, "a stale settle re-read triggered a repair"
        ctx.assert_mirrored(fake)
    assert not ctx.alarms, ctx.alarms


def case_b3_rejected_never_replayed(tmp_path, monkeypatch):
    long_title, short_title = synthetic_text(80, 4), synthetic_text(81, 1)
    ctx, fake = _mirrored(tmp_path, monkeypatch, {"max_title": len(short_title)})
    c = kb.create_task(ctx.conn, title=long_title, body=synthetic_text(82, 5))
    kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(83, 4))
    with fake:
        s = ctx.sender(fake)
        s.run(rounds=3)
        s = ctx.sender(fake)  # restart
        s.run(rounds=3)
        assert _titles_sent(fake, "IssueCreate", long_title) == 1, "a rejected revision was replayed"
        assert any(v == ms.REJECTED for v in ms.status()["boards"][BOARD]["held"].values())
        assert not fake.comments, "a comment went out before its card"
        kb.edit_task(ctx.conn, c, title=short_title)
        ctx.drain(s, rounds=30)
        ctx.assert_mirrored(fake)  # the card and the comment that waited on it
    assert not ctx.alarms, ctx.alarms


def case_b4_throttle_is_pacing(tmp_path, monkeypatch):
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    _card(ctx, 3)
    fake.fault("IssueCreate", "ratelimit", retry_after="300")
    with fake:
        s = ctx.sender(fake)
        n0 = len(fake.log)
        ctx.drain(s, rounds=400)
        t429 = next(t for t, o, _ in fake.log[n0:] if o == "IssueCreate")
        assert all(t >= t429 + 300 for t, _, _ in fake.log[n0 + 1:]), "sent inside Retry-After"
        ctx.assert_mirrored(fake)
    assert not ctx.alarms, ctx.alarms


def case_b5_gate_at_the_wire(tmp_path, monkeypatch):
    """The issue moves, or the kill switch appears, during the pacing wait: the write never leaves."""
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    c = _card(ctx, 3)
    with fake:
        s = ctx.sender(fake, settle_delay_s=1e9)  # no settle re-read: only the write's own check
        ctx.drain(s)
        real = s.pacer.delay
        events = [lambda: (ms.state_dir() / "KILL").write_text(""),
                  lambda: fake.issues[ctx.rid("card", c)].__setitem__("teamId", OTHER_TEAM)]

        waiting = [False]

        def delay(cost, n=1):  # one event per write: the first budget check of each write waits
            if cost == s.cfg.cost_of("IssueUpdate") + 1 and events and not waiting[0]:
                waiting[0] = True
                events.pop(0)()  # happens while the write waits for budget
                return 30.0
            waiting[0] = False
            return real(cost, n)

        monkeypatch.setattr(s.pacer, "delay", delay)
        kb.edit_task(ctx.conn, c, title=synthetic_text(74, 3))
        before = fake.sent_mutations()
        s.run(rounds=2)
        assert fake.sent_mutations() == before, "a write left after the kill switch was set"
        (ms.state_dir() / "KILL").unlink()
        s.run(rounds=3)
        assert fake.sent_mutations() == before, "a write left on a team check made before the wait"
    assert len(ctx.alarms) == 1 and "code=foreign_record" in ctx.alarms[0], ctx.alarms


def case_b6_moved_issue_quarantined(tmp_path, monkeypatch):
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    c, d = _card(ctx, 3), _card(ctx, 5)
    with fake:
        s = ctx.sender(fake)
        ctx.drain(s)
        fake.issues[ctx.rid("card", c)]["teamId"] = OTHER_TEAM
        kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(71, 4))
        kb.edit_task(ctx.conn, c, title=synthetic_text(72, 3))
        kb.edit_task(ctx.conn, d, title=synthetic_text(73, 3))
        before = [v for o in ms.MUTATIONS for v in fake.mutations_of(o)]
        for _ in range(5):
            s.run(rounds=1)
            ctx.clock.sleep(2.0)
        after = [v for o in ms.MUTATIONS for v in fake.mutations_of(o)][len(before):]
        rid = ctx.rid("card", c)
        assert not any(rid in json.dumps(v) for v in after), "a write reached the moved issue"
        assert fake.issues[ctx.rid("card", d)]["title"] == synthetic_text(73, 3), "the rest of the board stopped"
    assert len(ctx.alarms) == 1 and "quarantined code=foreign_record" in ctx.alarms[0], ctx.alarms


def case_b7_pause_quiescence(tmp_path, monkeypatch):
    import io

    ctx, fake = _mirrored(tmp_path, monkeypatch)
    c = _card(ctx, 3)
    with fake:
        s = ctx.sender(fake)
        ctx.drain(s)
        t = synthetic_text(73, 3)
        fake.fault("IssueUpdate", "blackhole", when=lambda v: v["input"]["title"] == t, hang_s=0.35)
        kb.edit_task(ctx.conn, c, title=t)
        s.run(rounds=1)
        assert ctx.inflight() == 1
        out = io.StringIO()
        assert ms.main(["pause", "--wait", "0"], out=out) == 1, out.getvalue()
        assert "uncertain=1" in out.getvalue()
        ctx.config(enrolled=False)  # removed from the config: still counted by the default scope
        assert ms.main(["pause", "--wait", "0"], out=io.StringIO()) == 1
        ctx.config(enrolled=True)
        mutations = fake.sent_mutations()
        for _ in range(20):  # paused: read-back only; the unapplied write may not go out again
            s.run(rounds=1)
            ctx.clock.sleep(2.0)
        assert fake.sent_mutations() == mutations, "a write was sent while paused"
        assert ctx.inflight() == 1, "an uncertain write was dropped on pause"
        assert ms.main(["pause", "--wait", "0"], out=io.StringIO()) == 1, "quiescent with an uncertain write"
        ms.pause([], resume=True)
        ctx.drain(s)
        ms.pause([])
        assert ms.main(["pause", "--wait", "0"], out=io.StringIO()) == 0


def case_c_stale_overwrite_repaired(tmp_path, monkeypatch):
    """A timed-out old update applies after the newer one was acknowledged; the settle re-read sends
    the current revision again and the issue ends at the newer revision."""
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    c = _card(ctx, 3)
    with fake:
        s = ctx.sender(fake)
        ctx.drain(s)
        t1, t2 = synthetic_text(20, 3), synthetic_text(21, 3)
        fake.fault("IssueUpdate", "hang", when=lambda v: v["input"]["title"] == t1, hang_s=0.8)
        kb.edit_task(ctx.conn, c, title=t1)
        s.run(rounds=1)
        kb.edit_task(ctx.conn, c, title=t2)
        ctx.drain(s)
        assert ctx.dirty() == 0
        ctx.drain(s, settled=True)
        time.sleep(1.0)
        assert fake.issues[ctx.rid("card", c)]["title"] == t2, "a late old write was not repaired"
        late = [t for t, o, v in fake.applied if o == "IssueUpdate" and v["input"]["title"] == t1]
        acked_t2 = max(t for t, o, v in fake.applied if o == "IssueUpdate" and v["input"]["title"] == t2)
        assert max(late) < acked_t2 and _titles_sent(fake, "IssueUpdate", t2) >= 2, "the repair never ran"


CASES = {f.__name__[5:]: f for f in (
    case_toggle_kill_restart, case_b1_three_results, case_b2_uncertain_by_readback, case_b2_reads_lag_writes,
    case_b3_rejected_never_replayed,
    case_b4_throttle_is_pacing, case_b5_gate_at_the_wire, case_b6_moved_issue_quarantined,
    case_b7_pause_quiescence, case_c_stale_overwrite_repaired)}


@pytest.mark.parametrize("case", list(CASES))
def test_isolated_sender_fault_and_toggle_matrix(case, tmp_path, monkeypatch):
    CASES[case](tmp_path, monkeypatch)


def test_comments_waiting_on_their_card_do_not_starve_it(tmp_path, monkeypatch):
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    c = _card(ctx, 3)
    for i in range(5):
        kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(40 + i, 4))
    kb.edit_task(ctx.conn, c, title=synthetic_text(50, 3))
    with fake:
        s = ctx.sender(fake, batch=3)
        ctx.drain(s, rounds=30)
        ctx.assert_mirrored(fake)


def test_fixing_a_refused_ancestor_releases_its_descendant(tmp_path, monkeypatch):
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    p = kb.create_task(ctx.conn, title="private", body=synthetic_text(2, 10))
    c = _card(ctx, 3)
    kb.link_tasks(ctx.conn, p, c)
    with fake:
        s = ctx.sender(fake)
        s.run(rounds=3)
        held = ms.status()["boards"][BOARD]["held"]
        assert any(k.startswith(f"card:{c}@") for k in held), held
        kb.edit_task(ctx.conn, p, title=synthetic_text(4, 3))
        ctx.drain(s, rounds=30)
        ctx.assert_mirrored(fake)


def test_create_reply_with_another_id_halts(tmp_path, monkeypatch):
    ctx, fake = _mirrored(tmp_path, monkeypatch, {"caller_ids": False})
    _card(ctx, 3)
    with fake:
        ctx.sender(fake).run(rounds=3)
    assert len(ctx.alarms) == 1 and "code=caller_id_not_honoured" in ctx.alarms[0], ctx.alarms
    assert ctx.dirty() == 1, "the unconfirmed create was acknowledged"


def test_destination_change_halts_before_any_write(tmp_path, monkeypatch):
    ctx, fake = _mirrored(tmp_path, monkeypatch)
    c = _card(ctx, 3)
    with fake:
        ctx.drain(ctx.sender(fake))
    ctx.config(enrolled=True, destination=OTHER_TEAM)
    kb.add_comment(ctx.conn, c, "fixture-author", synthetic_text(70, 4))
    other = FaultyLinear(ctx.clock, team_id=OTHER_TEAM, client_id="cid", client_secret="csecret")
    with other:
        token = ms.mint_token(other.token_url, "cid", "csecret")
        s = ms.Sender(team_id=OTHER_TEAM, token=token, api_url=other.api_url, clock=ctx.clock,
                      config=ms.SenderConfig(request_timeout_s=0.3), alarm=ctx.alarms.append)
        s.clear_halts()
        s.resolve_states()
        s.run(rounds=3)
        assert other.sent_mutations() == 0
    assert len(ctx.alarms) == 1 and "code=destination_changed" in ctx.alarms[0], ctx.alarms


def test_team_pin_refuses_foreign_team_and_unowned_issue():
    """Every refusal is decided before the wire; a real mutation document behind a GraphQL comment
    is refused too (the pin binds the approved name to its exact document)."""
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
            client.call(op, ms.MUTATIONS.get(op, "mutation X { x }"), variables)
    with pytest.raises(ms.TeamPinViolation):
        client.call("IssueUpdate", "# a comment\n" + ms.M_ISSUE_UPDATE, {"id": "issue-theirs", "input": {"title": "a"}})
    with pytest.raises(ms.TeamPinViolation):
        client.call("Issue", "mutation Issue { x }", {"id": "issue-theirs"})
    client.check_team_pin("IssueUpdate", {"id": "issue-ours", "input": {"title": "a"}})


def test_redirect_is_not_followed_and_the_token_stays_home():
    import http.server

    seen: list = []

    class Other(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    other = http.server.HTTPServer(("127.0.0.1", 0), Other)

    class Redirect(Other):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other.server_port}/graphql")
            self.end_headers()

    first = http.server.HTTPServer(("127.0.0.1", 0), Redirect)
    for srv in (first, other):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        status, _, _ = ms.http_post(f"http://127.0.0.1:{first.server_port}/graphql", b"{}",
                                    {"Authorization": "Bearer secret"}, 5.0)
        assert status == 302 and seen == [], seen
        client = ms.LinearClient(f"http://127.0.0.1:{first.server_port}/graphql", "secret", TEAM, owned=set)
        assert client.call("Team", ms.Q_TEAM, {"id": TEAM}).status == 302
        assert seen == []
    finally:
        for srv in (first, other):
            srv.shutdown()
            srv.server_close()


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

    with open(lock_path, "a+", encoding="utf-8") as held:
        assert ms._lock_nb(held)
        out = []
        rc = ms.main(["start"], rounds=1, out=type("O", (), {"write": lambda self, s: out.append(s),
                                                             "flush": lambda self: None})())
        assert rc == 3 and "another sender owns" in "".join(out)
        assert ms.status()["sender_running"] is True
    assert ms.status()["sender_running"] is False
