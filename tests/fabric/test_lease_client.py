"""The session lease on the computer's side (FAB-S2): renew, stop at 45 s, frozen, moved, release.

The tests of the three rules carry the names of the model's properties (SessionLease.tla, card t_32033cf3):
OneHostRuns, StaleWriteRefused, LiveVoiceKept. Every clock is injected; nothing sleeps for a lease. The allocator
lives in hermes-home (scripts/allocd.py); ``Coordinator`` here is its rule and nothing else: a grant lasts 60 s,
and another computer gets a session no sooner than 75 s after the holder computer's last renewal and, for a chat,
45 s after the chat's holder last heard it.
"""
import json
import threading
import time

import pytest

from fabric.contracts import wire
from fabric.lease import (
    ORPHAN_GRACE_S,
    STOP_AFTER_S,
    HolderWord,
    LeaseClient,
    LoopStillRunning,
    lease_client,
    sleep_counting_clock,
)

T0 = 1_800_000_000.0
KEY = b"k" * 32
KEYS = {"k1": KEY}
FABRIC = {"placement": {"sessions": "fabric"}}


class World:
    """Real seconds since the test began, and the link from each computer to the coordinator."""

    def __init__(self):
        self.real = 0.0
        self.cut = set()


class Coordinator:
    def __init__(self, world):
        self.world, self.rows, self.calls = world, {}, []

    def _grant(self, session_id, row):
        return wire.sign_grant({"session_id": session_id, "host": row["host"], "epoch": row["epoch"],
                                "expires_at_ms": int((T0 + row["renewed"] + 60) * 1000), "coordinator_epoch": 1,
                                "held_until_ms": 0, "hold_reason": ""}, "k1", KEY)

    def grant(self, session_id, host, holder_quiet_s=None):
        row, now = self.rows.get(session_id), self.world.real
        if row is None:
            row = {"host": host, "epoch": 1}
        elif row["host"] != host:
            if not row.get("released") and (now - row["renewed"] < 75 or (holder_quiet_s or 0) < 45):
                return None
            row = {"host": host, "epoch": row["epoch"] + 1}
        self.rows[session_id] = dict(row, renewed=now)
        return self._grant(session_id, self.rows[session_id])

    def post_for(self, host):
        def post(path, body):
            if host in self.world.cut:
                raise ConnectionError(f"{host} cannot reach the coordinator")
            self.calls.append((path, host, body))
            return getattr(self, path.rsplit("/", 1)[1])(body)
        return post

    def renew(self, call):
        assert wire.validate("renew_call", call) == [], call
        answers = []
        for shown in call["grants"]:
            row = self.rows[shown["session_id"]]
            if row["epoch"] > shown["epoch"]:
                answers.append({"session_id": shown["session_id"], "result": "moved", "epoch": row["epoch"]})
            elif wire.verify_grant(shown, KEYS) or row.get("released"):
                answers.append({"session_id": shown["session_id"], "result": "refused", "reason": "not current"})
            else:
                row["renewed"] = self.world.real
                answers.append({"session_id": shown["session_id"], "result": "renewed",
                                "grant": self._grant(shown["session_id"], row)})
        return {"v": 1, "coordinator_epoch": 1, "answers": answers}

    def release(self, call):
        released = []
        for shown in call["grants"]:
            row = self.rows[shown["session_id"]]
            if row["epoch"] == shown["epoch"] and not wire.verify_grant(shown, KEYS):
                row["released"] = True
                released.append(shown["session_id"])
        return {"released": released, "refused": {}}

    def progress(self, body):
        return {"recorded": len(body["progress_ms"])}


class Computer:
    """A LeaseClient on its own clock (which may run at another rate, or jump over a sleep), with the gateway's
    part played here: it confirms its sessions every second unless ``gateway_alive`` is False."""

    def __init__(self, name, world, coordinator, rate=1.0, **options):
        self.name, self.world, self.coordinator, self.rate = name, world, coordinator, rate
        self.slept, self.stops, self.word, self.gateway_alive = 0.0, [], {}, True
        self.client = LeaseClient(name, coordinator.post_for(name), clock=self.clock,
                                  holder_word=lambda sid: self.word.get(sid, HolderWord.NOTHING),
                                  on_stop=lambda sid, reason: self.stops.append((sid, reason, self.world.real)),
                                  **options)

    def clock(self):
        return 77.0 + self.world.real * self.rate + self.slept

    def ask(self, session_id, holder_quiet_s=None):
        sent = self.client.now()
        grant = None if self.name in self.world.cut else self.coordinator.grant(session_id, self.name, holder_quiet_s)
        if grant is not None:
            self.client.adopt(grant, sent)
        return grant

    def second(self):
        if self.gateway_alive:
            self.client.confirm({sid: None for sid in self.client.sessions()})
        self.client.tick()


@pytest.fixture
def world():
    return World()


@pytest.fixture
def coordinator(world):
    return Coordinator(world)


def renewals(coordinator, host):
    return [body for path, who, body in coordinator.calls if path == "/session/renew" and who == host]


def cut_off_run(world, coordinator, rate=1.0, **options):
    """A holds s1; at 100 s it is cut off from everything. B asks every second, and the chat's holder answers each
    ask with how long ago the cut was. Returns (A's last renewal, when A stopped, when B was granted, A, B)."""
    a, b = Computer("ace-ai", world, coordinator, rate, **options), Computer("ace-media", world, coordinator)
    assert a.ask("s1")
    stopped = granted = None
    for second in range(1, 400):
        world.real = float(second)
        if second == 100:
            world.cut.add("ace-ai")
        a.second()
        if stopped is None and not a.client.may_work("s1"):
            stopped = world.real
        if granted is None and b.ask("s1", holder_quiet_s=world.real - 100.0):
            granted = world.real
        assert not (a.client.may_work("s1") and b.client.may_work("s1")), f"both may work at {second} s"
        if granted is not None:
            return coordinator.rows_before_grant_renewed, stopped, granted, a, b
        coordinator.rows_before_grant_renewed = coordinator.rows["s1"]["renewed"]
    raise AssertionError("B was never granted the session")


# ── OneHostRuns: once another computer is granted the session, the old one cannot start another step ─────────────────
def test_one_host_runs_the_computer_stops_at_45_s_and_the_new_grant_comes_at_75_s_never_both(world, coordinator):
    last, stopped, granted, a, b = cut_off_run(world, coordinator)
    assert last == 90.0                                   # renewals at 15 s, 30 s, ... 90 s; the cut is at 100 s
    assert stopped - last == STOP_AFTER_S
    assert granted - last == 75.0
    assert a.stops == [("s1", "lease", last + STOP_AFTER_S)]   # the gateway is told once, at 45 s, to end the work
    assert stopped + ORPHAN_GRACE_S < granted             # its commands are dead before the new grant
    assert b.client.may_work("s1") and not a.client.may_work("s1")


@pytest.mark.parametrize("rate", [0.8, 1.25])
def test_one_host_runs_with_a_computer_clock_that_runs_slow_or_fast(world, coordinator, rate):
    """At 0.8 the computer's 45 s take 56.25 real seconds, and its 10 s of grace end at 68.75 s: before 75 s."""
    last, stopped, granted, _a, _b = cut_off_run(world, coordinator, rate)
    assert stopped is not None and stopped + ORPHAN_GRACE_S / rate < granted
    assert granted - last == pytest.approx(75.0, abs=1.0)


def test_one_host_runs_the_first_step_after_a_sleep_is_refused(world, coordinator):
    """The lid is closed 5 s after a renewal and opened 10 minutes later. Nothing ticked in between; the first
    question after the wake is ``may_work``, and the clock it reads counted the sleep."""
    a = Computer("mbp-2026", world, coordinator)
    a.ask("s1")
    world.real = 5.0
    assert a.client.may_work("s1")
    a.slept = 600.0
    assert not a.client.may_work("s1")
    assert a.stops == [("s1", "lease", 5.0)]


def test_one_host_runs_an_answer_that_took_too_long_acknowledges_nothing(world, coordinator):
    """The 45 s count from when the renewal was SENT. One whose answer comes back 50 s later (the coordinator
    counts its 75 s from the arrival) does not let the session work."""
    a = Computer("ace-ai", world, coordinator)
    a.ask("s1")
    post = a.client._post

    def slow(path, body):
        answer = post(path, body)
        world.real += 50.0
        return answer
    a.client._post = slow
    world.real = 15.0
    a.second()
    assert len(renewals(coordinator, "ace-ai")) == 1 and not a.client.may_work("s1")


def test_one_host_runs_a_stopped_session_works_again_only_after_an_acknowledged_renewal(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    a.ask("s1")
    world.cut.add("ace-ai")
    for second in range(1, 61):
        world.real = float(second)
        a.second()
    assert not a.client.may_work("s1")
    a.word["s1"] = HolderWord.COORDINATOR_UNREACHABLE     # "frozen" arriving late revives nothing
    assert not a.client.may_work("s1")
    world.cut.clear()
    world.real = 61.0
    a.client.renew_once()                                  # nobody took it: renewed under the same epoch
    assert a.client.may_work("s1") and a.client.sessions()["s1"]["epoch"] == 1


# ── StaleWriteRefused: nothing of the old computer counts after the grant went elsewhere ─────────────────────────────
def test_stale_write_refused_a_renewal_answered_moved_stops_the_session_and_drops_it(world, coordinator):
    _last, _stopped, granted, a, b = cut_off_run(world, coordinator)
    world.cut.clear()
    world.real = granted + 30.0
    a.second()
    assert a.stops[-1] == ("s1", "moved", granted + 30.0)
    assert "s1" not in a.client.sessions() and not a.client.may_work("s1")
    assert coordinator.rows["s1"]["host"] == "ace-media" and b.client.may_work("s1")


def test_stale_write_refused_a_renewed_grant_signed_with_the_wrong_key_acknowledges_nothing(world, coordinator):
    a = Computer("ace-ai", world, coordinator, keys={"k1": b"x" * 32})
    a.ask("s1")
    for second in range(1, 46):
        world.real = float(second)
        a.second()
    assert len(renewals(coordinator, "ace-ai")) == 3 and not a.client.may_work("s1")


# ── LiveVoiceKept: a chat is never taken from a computer its holder still hears at work ──────────────────────────────
def test_live_voice_kept_a_frozen_computer_keeps_answering_until_its_own_renewal_is_answered(world, coordinator):
    """The model's path: the coordinator is cut off from the computer and the holder; the holder tells the computer
    to keep what it has; more than 75 s pass; the network heals; another computer asks before the old one's next
    renewal. The holder heard the old computer 1 s ago, so the ask is refused, and the old one renews at epoch 1."""
    a, b = Computer("ace-ai", world, coordinator), Computer("ace-media", world, coordinator)
    a.ask("s1")
    world.cut.add("ace-ai")
    a.word["s1"] = HolderWord.COORDINATOR_UNREACHABLE
    for second in range(1, 201):
        world.real = float(second)
        a.second()
        assert a.client.may_work("s1")
    assert a.stops == [] and a.client.sessions()["s1"]["frozen"]
    world.cut.clear()                                      # healed: the holder reaches the coordinator again
    a.word["s1"] = HolderWord.NOTHING
    assert b.ask("s1", holder_quiet_s=1.0) is None
    assert a.client.may_work("s1")                         # still frozen: its own renewal is not answered yet
    world.real = 215.0
    a.second()
    assert renewals(coordinator, "ace-ai")[-1]["grants"][0]["epoch"] == 1
    assert a.client.may_work("s1") and not a.client.sessions()["s1"]["frozen"] and a.stops == []
    assert coordinator.rows["s1"] == {"host": "ace-ai", "epoch": 1, "renewed": 215.0}


def test_live_voice_kept_frozen_ends_when_the_holder_is_lost(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    a.ask("s1")
    world.cut.add("ace-ai")
    a.word["s1"] = HolderWord.COORDINATOR_UNREACHABLE
    world.real = 100.0
    assert a.client.may_work("s1")
    a.word["s1"] = HolderWord.LOST
    assert not a.client.may_work("s1") and a.stops == [("s1", "lease", 100.0)]


# ── the loop's own process earns the renewal ─────────────────────────────────────────────────────────────────────────
def test_only_sessions_the_gateway_confirmed_in_the_last_15_s_are_renewed(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    a.ask("alive")
    a.ask("hung")
    a.gateway_alive = False
    progress = int((T0 - 9000) * 1000)                     # its last step was 2.5 hours ago: shown, never judged
    for second in range(1, 61):
        world.real = float(second)
        a.client.confirm({"alive": progress})
        a.second()
    shown = [[g["session_id"] for g in call["grants"]] for call in renewals(coordinator, "ace-ai")]
    assert shown == [["alive", "hung"], ["alive"], ["alive"], ["alive"]]     # 15 s: confirmed at adoption
    assert a.client.may_work("alive") and not a.client.may_work("hung")
    assert a.stops == [("hung", "lease", 60.0)]
    sent = [body for path, _who, body in coordinator.calls if path == "/session/progress"]
    assert sent == [{"host": "ace-ai", "progress_ms": {"alive": progress}}] * 4


def test_a_pull_that_hangs_is_renewed_for_ten_minutes_and_then_another_computer_gets_the_session(world, coordinator):
    """ead0ca28c1c5: nothing ends a pull that waits for a lock, and its renewals kept the session here for good."""
    a, b = Computer("ace-ai", world, coordinator), Computer("ace-media", world, coordinator)
    granted = None
    with a.client.arriving(coordinator.grant("s1", "ace-ai"), a.client.now()):
        while granted is None and world.real < 900:
            world.real += 1.0
            a.second()
            granted = b.ask("s1", holder_quiet_s=world.real)
    assert granted and world.real == 600 + 75
    assert not a.client.may_work("s1") and b.client.may_work("s1")      # the pull came to an end after all
    a.client.renew_once()
    assert a.client.sessions() == {}


def test_a_gateway_that_confirms_nothing_sends_no_renewal(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    a.ask("s1")
    a.gateway_alive = False
    for second in range(16, 61):
        world.real = float(second)
        a.second()
    assert coordinator.calls == [] and not a.client.may_work("s1")


def test_one_call_renews_50_sessions_and_a_lost_progress_call_changes_nothing(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    for i in range(50):
        a.ask(f"s{i}")
    coordinator.progress = lambda body: (_ for _ in ()).throw(ConnectionError("dropped"))
    for second in range(1, 31):
        world.real = float(second)
        a.client.confirm({f"s{i}": int(T0 * 1000) for i in range(50)})
        a.second()
    calls = renewals(coordinator, "ace-ai")
    assert [len(call["grants"]) for call in calls] == [50, 50]
    world.real = 70.0
    assert all(a.client.may_work(f"s{i}") for i in range(50))               # acknowledged at 30 s


# ── release: only after the loop has ended ───────────────────────────────────────────────────────────────────────────
def test_a_release_is_refused_until_the_loop_has_ended_and_then_frees_the_session_at_once(world, coordinator):
    a, b = Computer("ace-ai", world, coordinator), Computer("ace-media", world, coordinator)
    a.ask("s1")
    world.real = 20.0
    with pytest.raises(LoopStillRunning):
        a.client.release("s1")
    assert [path for path, _who, _body in coordinator.calls] == [] and b.ask("s1") is None
    a.client.stop("s1", "planned move")
    assert a.stops == [("s1", "planned move", 20.0)] and not a.client.may_work("s1")
    with pytest.raises(LoopStillRunning):                  # told to stop is not stopped
        a.client.release("s1")
    a.client.ended("s1")
    assert a.client.release("s1") is True
    assert [path for path, _who, _body in coordinator.calls] == ["/session/release"]
    assert "s1" not in a.client.sessions()
    assert b.ask("s1") is not None and b.client.sessions()["s1"]["epoch"] == 2    # 20 s in, no 75 s wait


def test_the_held_grants_are_readable_and_kept_in_a_file_for_the_sync_loop(world, coordinator, tmp_path):
    held = tmp_path / "grants.json"
    a = Computer("ace-ai", world, coordinator, grants_file=held)
    first = a.ask("s1")
    assert a.client.grant("s1") == first and a.client.grant("s2") is None
    assert json.loads(held.read_text()) == {"s1": first}
    for world.real in range(1, 17):
        a.second()
    renewed = a.client.grant("s1")
    assert renewed["expires_at_ms"] > first["expires_at_ms"] and json.loads(held.read_text()) == {"s1": renewed}
    a.client.ended("s1")
    assert a.client.grant("s1") == renewed      # its last rows are pushed under it
    assert held.stat().st_mode & 0o777 == 0o600 and not list(tmp_path.glob("grants.json.*"))
    # Released: the file still names the grant, since a last row may be unpushed; held again, it is the new one.
    assert a.client.release("s1") and a.client.grant("s1") is None and json.loads(held.read_text()) == {"s1": renewed}
    again = a.ask("s1")
    assert again and json.loads(held.read_text()) == {"s1": again}


def test_the_grants_file_keeps_the_grant_of_a_session_that_moved_away_for_its_late_rows(world, coordinator, tmp_path):
    held = tmp_path / "grants.json"
    _last, _stopped, granted, a, _b = cut_off_run(world, coordinator, grants_file=held)
    old = a.client.grant("s1")
    world.cut.clear()
    world.real = granted + 30.0
    a.second()
    assert a.stops[-1][:2] == ("s1", "moved") and a.client.grant("s1") is None
    assert old["epoch"] == 1 and json.loads(held.read_text()) == {"s1": old}


def test_a_grants_file_that_cannot_be_written_does_not_end_the_renewals(world, coordinator, tmp_path):
    """Card t_8ce58cd5 (Prism da54ce3c2560 on #1645): the renewal thread dies of an exception that leaves ``tick``."""
    folder = tmp_path / "state"
    folder.mkdir()
    a = Computer("ace-ai", world, coordinator, grants_file=folder / "grants.json")
    first = a.ask("s1")
    (folder / "grants.json").unlink()
    folder.rmdir()                          # the folder is gone: every write of the file fails
    for world.real in range(1, 61):
        a.second()                          # raises nothing
    renewed = a.client.grant("s1")
    assert a.client.may_work("s1") and renewed["expires_at_ms"] > first["expires_at_ms"] and a.stops == []
    folder.mkdir()
    for world.real in range(61, 77):
        a.second()
    assert json.loads((folder / "grants.json").read_text()) == {"s1": a.client.grant("s1")}
    (folder / "grants.json").unlink()
    folder.rmdir()
    with pytest.raises(OSError):            # a session is not taken on while its grant cannot be given to the loop
        a.ask("s2")


def test_a_session_whose_loop_has_ended_is_not_renewed(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    a.ask("s1")
    a.client.ended("s1")
    for second in range(1, 31):
        world.real = float(second)
        a.second()
    assert coordinator.calls == [] and not a.client.may_work("s1")


# ── off, and the edges ───────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("config", [{}, {"placement": {"sessions": "local"}}, {"placement": {"sessions": "nas"}}, None])
def test_with_placement_sessions_local_there_is_no_client_and_nothing_is_sent(config):
    sent = []
    assert lease_client(config, "ace-ai", lambda path, body: sent.append(path)) is None
    assert sent == []


def test_with_placement_sessions_fabric_the_client_is_built_and_still_sends_nothing_by_itself(world, coordinator):
    client = lease_client(FABRIC, "ace-ai", coordinator.post_for("ace-ai"), clock=lambda: world.real)
    assert isinstance(client, LeaseClient)
    world.real = 100.0
    client.tick()
    assert coordinator.calls == []                         # it holds no session


def test_a_grant_for_another_computer_is_not_adopted_and_an_unknown_session_may_not_work(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    with pytest.raises(ValueError):
        a.client.adopt(coordinator.grant("s1", "ace-media"), a.client.now())
    assert not a.client.may_work("s1")


def test_run_ticks_until_it_is_told_to_stop(world, coordinator):
    a = Computer("ace-ai", world, coordinator)
    a.ask("s1")
    world.real = 15.0

    class Twice(threading.Event):
        waits = 0

        def wait(self, timeout=None):
            self.waits += 1
            return self.waits > 2
    a.client.confirm({"s1": None})
    a.client.run(Twice(), tick_s=0.0)
    assert len(renewals(coordinator, "ace-ai")) == 1


@pytest.mark.platforms("linux")
def test_on_linux_the_lease_clock_is_the_one_that_counts_suspend():
    assert abs(sleep_counting_clock()() - time.clock_gettime(time.CLOCK_BOOTTIME)) < 2.0
