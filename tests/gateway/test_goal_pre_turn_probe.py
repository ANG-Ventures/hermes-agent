"""``goals.pre_turn_probe``: the gateway asks a script before it starts a goal turn of its own (t_b713ee80).

Everything runs through the gateway's own entry points (the post-turn judge and the idle scan) with a real
``config.yaml`` and a real probe process, so the same inputs can be run on a tree without the feature.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from types import SimpleNamespace

import pytest
import yaml

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.session import SessionSource, build_session_key
from gateway.session_local import LocalSessionAdapter
from hermes_cli.goals import manager as goals

SID = "probe-sess"
MIN = 60.0
ITEMS = ["t_1 handed back", "t_2 is ready and unowned"]


class _Adapter(BasePlatformAdapter):
    async def connect(self, *, is_reconnect=False):
        return True

    async def disconnect(self):
        pass

    async def get_chat_info(self, chat_id):
        return {}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        return SendResult(success=True, message_id="wire-1")


class Rig:
    def __init__(self, home):
        self.home, self.verdict = home, "continue"
        self.source = SessionSource(platform=Platform.DISCORD, chat_id="77", user_id="1", chat_type="channel")
        self.key = build_session_key(self.source)
        self.adapter = _Adapter(PlatformConfig(enabled=True, typing_indicator=False), Platform.DISCORD)
        self.received, self.notices = [], []
        self.adapter.set_message_handler(self._handle)
        self.entry = SimpleNamespace(session_key=self.key, session_id=SID, origin=self.source, suspended=False)
        runner = self.runner = object.__new__(GatewayRunner)
        runner.config = GatewayConfig()  # has no goals block: each read goes to config.yaml
        runner._queued_events, runner._running_agents, runner._running_agents_ts = {}, {}, {}
        runner.adapters = {Platform.DISCORD: self.adapter}
        runner.session_store = SimpleNamespace(
            list_sessions=lambda: [self.entry], get_or_create_session=lambda *a, **k: self.entry,
            peek_session_id=lambda key: SID, _generate_session_key=lambda s: self.key)
        runner._restored_source = lambda e: e.origin
        runner._delivery_adapter_for = lambda s: self.adapter
        runner._run_in_executor_with_context = asyncio.to_thread
        self.allowed = True
        runner._is_user_authorized_for_source = lambda source: self.allowed

        async def _nothing(*a, **k):
            return None

        async def _notice(source, text, **k):
            self.notices.append(text)

        runner._warm_goals_session_db = _nothing
        runner._defer_goal_status_notice_after_delivery = _notice
        self.stub = home / "probe.py"
        self.stub.write_text(
            "import json, pathlib, sys, time\n"
            f"home = pathlib.Path({str(home)!r})\n"
            "with open(home / 'asked', 'a') as f: f.write(sys.argv[1] + '\\n')\n"
            "exec((home / 'answer').read_text())\n")
        self.configure()
        self.says("nothing")

    async def _handle(self, event):
        self.received.append(event)
        event._goal_execution_started = True

    def in_dm(self):
        self.source.chat_type = "dm"
        self.key = self.entry.session_key = build_session_key(self.source)

    def configure(self, goals_block=None, **probe):
        block = {"mode": "on", "command": f"{sys.executable} {self.stub}", **probe}
        cfg = {"goals": {"pre_turn_probe": block, **(goals_block or {})}}
        (self.home / "config.yaml").write_text(yaml.safe_dump(cfg))

    def says(self, verdict, items=(), out=()):
        self.runs(f"print('noise')\nprint({json.dumps({'verdict': verdict, 'items': list(items), 'out': list(out)})!r})")

    def runs(self, code):
        (self.home / "answer").write_text(code)

    @property
    def asked(self):
        path = self.home / "asked"
        return path.read_text().split() if path.exists() else []

    @property
    def goal(self):
        return goals.load_goal(SID)

    def pass_time(self, minutes):
        """Every clock of the goal moves ``minutes`` into the past."""
        mgr = goals.GoalManager(SID)
        for name in ("created_at", "last_turn_at", "last_idle_wake_at", "waiting_since", "waiting_until",
                     "last_report_at", "last_status_at"):
            if getattr(mgr.state, name):
                setattr(mgr.state, name, getattr(mgr.state, name) - minutes * MIN)
        mgr._save()
        asked = self.runner.__dict__.get("_goal_probe_asked", {})
        for sid in asked:
            asked[sid] -= minutes * MIN

    def wait_left(self):
        """Minutes until the goal's wait runs out (0 = not waiting)."""
        until = self.goal.waiting_until
        return round((until - time.time()) / MIN) if until else 0

    async def settle(self):
        for task in list(self.runner.__dict__.get("_goal_probe_tasks", {}).values()):
            await asyncio.wait_for(task, 30)
        for task in list(self.adapter._session_tasks.values()):
            await asyncio.wait_for(task, 5)

    async def turn_ends(self, reply="did a step", *, event=None, effect="write"):
        """The goal judge after a turn (a worker's handback unless ``event``); the continuation texts it queued."""
        event = event or MessageEvent(text="t_9 handed back", message_type=MessageType.TEXT, source=self.source, internal=True)
        event._goal_turn_api_calls, event._goal_turn_effect = 3, effect
        await self.runner._post_turn_goal_continuation(
            session_entry=self.entry, source=self.source, final_response=reply, event=event)
        await self.settle()
        queued = [e.text for e in self.adapter._pending_messages.values()]
        self.adapter._pending_messages.clear()
        return queued

    async def scan(self):
        """One idle scan; the turns it started."""
        before = len(self.received)
        await self.runner._goal_idle_wake_scan()
        await self.settle()
        return self.received[before:]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    from pathlib import Path
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    goals._DB_CACHE.clear()
    goals.GoalManager(SID).set("ship the feature", max_turns=100)
    rig = Rig(home)
    monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: (rig.verdict, "more to do", False, None, False))
    yield rig
    goals._DB_CACHE.clear()


def _park(minutes):
    goals.GoalManager(SID).wait_for_seconds(int(minutes * 60), reason="the render")


# ── Place 1: a continuation is about to be queued ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("schedule, waits", [([30, 30, 58, 58], 30), ([], 120), ([500], 120)])
async def test_nothing_to_do_parks_the_goal_instead_of_continuing(rig, schedule, waits):
    rig.configure(quiet_schedule_minutes=schedule)
    rig.says("nothing", out=["t_7", "render-job"])
    assert await rig.turn_ends() == []
    assert rig.asked == [SID]
    assert rig.wait_left() == waits
    assert "t_7" in rig.goal.waiting_reason and "render-job" in rig.goal.waiting_reason
    assert len(rig.notices) == 1 and "Goal parked" in rig.notices[0]
    rig.says("nothing", out=["t_8"])
    assert await rig.turn_ends() == [] and len(rig.notices) == 1  # one chat line for the quiet stretch


@pytest.mark.asyncio
async def test_work_continues_with_the_items_in_the_prompt(rig):
    rig.says("work", ITEMS)
    (text,) = await rig.turn_ends()
    assert text.startswith("[Continuing toward your standing goal]")
    assert all(f"- {item}" in text for item in ITEMS)
    assert rig.wait_left() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["before", "queued", "judging"])
async def test_the_items_survive_an_edit_of_the_goal(rig, monkeypatch, edit):
    """An edit in place rebuilds every later continuation of the round on the new objective."""
    def reword():
        goals.GoalManager(SID).edit("ship the other feature", expected_title="ship the feature")

    def judge(*a, **k):
        if edit == "judging" and rig.goal.goal == "ship the feature":
            reword()
        return "continue", "more to do", False, None, False

    monkeypatch.setattr(goals, "judge_goal", judge)
    rig.says("work", ITEMS)
    if edit == "before":
        reword()
    (text,) = await rig.turn_ends()
    if edit == "queued":
        reword()
    event = MessageEvent(text=text, message_type=MessageType.TEXT, source=rig.source, internal=True)
    event._goal_round, event.wake_kind = goals.goal_round_key(rig.goal), "goal"
    assert await rig.runner._goal_continuation_is_current(event, rig.entry)
    assert "Goal: ship the other feature\n" in event.text
    assert event.text.endswith("\n".join(f"- {item}" for item in ITEMS)) and event.text.count(ITEMS[0]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [
    "print(json.dumps({'verdict': 'unknown', 'items': ['x']}))",
    "print(json.dumps({'verdict': 'nothing'})); sys.exit(1)",
    "time.sleep(60)",
    "print('not json')",
    "print('[1]')",
    "pass",
], ids=["unknown", "exit-1", "timeout", "bad-json", "not-an-object", "silent"])
async def test_no_answer_continues_as_without_a_probe(rig, code):
    rig.configure(mode="off")
    usual = await rig.turn_ends()
    rig.configure(timeout_s=1 if "sleep" in code else 60)
    rig.runs(code)
    assert await rig.turn_ends() == usual != []
    assert rig.asked == [SID]


@pytest.mark.asyncio
async def test_a_missing_command_is_no_answer(rig):
    rig.configure(command="")
    assert len(await rig.turn_ends()) == 1


@pytest.mark.asyncio
async def test_the_judge_and_the_read_only_hold_decide_first(rig):
    assert await rig.turn_ends(effect="read") == []
    assert rig.wait_left() == 0
    rig.verdict = "done"
    assert await rig.turn_ends() == []
    assert rig.goal.status == "done" and rig.asked == []


# ── Places 2 and 3: an expired park, a quiet check-in ─────────────────


@pytest.mark.asyncio
async def test_an_expired_park_with_nothing_to_do_waits_for_the_next_scheduled_turn(rig):
    _park(12)
    rig.pass_time(13)
    assert await rig.scan() == []
    assert rig.wait_left() == 17  # the first scheduled turn is 30 min after the park was set
    assert rig.goal.waiting_reason == "the render" and rig.goal.turns_used == 0
    rig.says("work", ITEMS)
    rig.pass_time(18)
    (event,) = await rig.scan()
    assert event.text.startswith("[Continuing toward your standing goal]")


@pytest.mark.asyncio
async def test_an_expired_park_starts_its_turn_with_the_items_found(rig):
    rig.says("work", ITEMS)
    _park(12)
    rig.pass_time(13)
    (event,) = await rig.scan()
    assert ITEMS[0] in event.text


@pytest.mark.asyncio
async def test_a_quiet_check_in_with_nothing_to_do_spends_nothing(rig):
    rig.configure(quiet_schedule_minutes=[58])
    rig.pass_time(31)
    assert await rig.scan() == []
    assert rig.goal.idle_wakes == 0 and rig.wait_left() == 27
    rig.pass_time(28)
    assert len(await rig.scan()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["print('{\"verdict\": \"nothing\"}')", "sys.exit(1)", "time.sleep(60)"])
async def test_the_maximum_wait_always_starts_a_turn(rig, code):
    rig.configure(quiet_schedule_minutes=[], timeout_s=1)
    assert await rig.turn_ends() == []
    rig.runs(code)
    rig.pass_time(119)
    assert await rig.scan() == []
    rig.pass_time(2)
    assert len(await rig.scan()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("checkins", [30, 0])
async def test_silent_checks_follow_the_schedule_and_work_restarts_it(rig, checkins):
    """30, 30, 58, 58, then the maximum wait each time, also with the idle check-ins off."""
    rig.configure({"checkin_minutes": checkins})
    assert await rig.turn_ends() == []
    gaps = []
    for _ in range(6):
        gaps.append(rig.wait_left())
        rig.pass_time(gaps[-1] - 1)
        assert await rig.scan() == []
        rig.pass_time(1.1)
        (event,) = await rig.scan()
        assert await rig.turn_ends("", event=event, effect="none") == []  # NO_REPLY
    assert gaps == [30, 30, 58, 58, 120, 120]
    rig.pass_time(rig.wait_left() + 1)
    (event,) = await rig.scan()
    assert await rig.turn_ends("landed the PR", event=event) == []  # a scheduled turn that changed something
    assert rig.wait_left() == 30


@pytest.mark.asyncio
async def test_a_real_event_ends_the_wait_and_the_goal_is_judged(rig):
    assert await rig.turn_ends() == []
    rig.pass_time(31)
    (event,) = await rig.scan()
    await rig.turn_ends("", event=event, effect="none")
    assert rig.goal.probe.step == 1 and rig.wait_left() == 30
    assert await rig.turn_ends("", effect="none") == []  # an event nobody had to answer leaves the wait alone
    assert rig.goal.probe.step == 1 and rig.wait_left() == 30
    rig.says("work", ITEMS)
    assert len(await rig.turn_ends()) == 1
    assert rig.goal.probe.step == 0
    rig.says("nothing")
    assert await rig.turn_ends() == []
    rig.verdict = "done"
    assert await rig.turn_ends("all shipped") == []
    assert rig.goal.status == "done"


@pytest.mark.asyncio
async def test_after_a_read_only_event_the_schedule_runs_from_that_event(rig):
    rig.configure(quiet_schedule_minutes=[30])
    assert await rig.turn_ends() == []
    rig.pass_time(31)
    (event,) = await rig.scan()
    await rig.turn_ends("", event=event, effect="none")
    rig.pass_time(50)
    assert await rig.turn_ends("still running", effect="read") == []
    assert await rig.scan() == []
    rig.pass_time(31)
    assert len(await rig.scan()) == 1


@pytest.mark.asyncio
async def test_the_probe_acts_for_the_session_s_profile(rig, tmp_path):
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    other = tmp_path / ".hermes" / "profiles" / "other"
    other.mkdir(parents=True)
    rig.runs("import os\nprint(json.dumps({'verdict': 'work', 'items': [os.environ['HERMES_HOME']]}))")
    probe = rig.runner._goal_probe(SID, rig.source)
    token = set_hermes_home_override(other)
    try:
        answer = await asyncio.to_thread(probe.ask, SID, "1")
    finally:
        reset_hermes_home_override(token)
    assert answer.items == (str(other),)


@pytest.mark.asyncio
async def test_a_status_due_turn_is_not_gated(rig):
    goals.GoalManager(SID).set_report_minutes(58)
    rig.pass_time(59)
    (event,) = await rig.scan()
    assert event.metadata["wake_sub"] == "status due" and rig.asked == []


async def _next_scheduled(rig):
    rig.pass_time(rig.wait_left() + 1)
    return await rig.scan()


async def _backed_off(rig):
    """A goal whose next scheduled turn has just started with two silent ones behind it."""
    assert await rig.turn_ends() == []
    for _ in range(2):
        (event,) = await _next_scheduled(rig)
        await rig.turn_ends("", event=event, effect="none")
    assert rig.goal.probe.step == 2
    (event,) = await _next_scheduled(rig)
    return event


@pytest.mark.asyncio
@pytest.mark.parametrize("parker", ["agent", "judge"])
@pytest.mark.parametrize("reply, effect, step", [
    ("landed the PR", "write", 0), ("still running", "read", 3), ("", "write", 3)], ids=["work", "read-only", "silent"])
async def test_a_scheduled_turn_that_worked_and_parked_starts_the_schedule_over(rig, monkeypatch, parker, reply, effect, step):
    event = await _backed_off(rig)
    if parker == "agent":
        _park(12)
    else:
        monkeypatch.setattr(goals, "judge_goal", lambda *a, **k: ("wait", "the build", False, {"seconds": 720}, False))
    assert await rig.turn_ends(reply, event=event, effect=effect) == []
    assert rig.goal.probe.step == step
    if reply:  # the next park with nothing to do runs by that entry: 30 min from its start, or 120
        assert rig.wait_left() == 12
        rig.pass_time(13)
        assert await rig.scan() == [] and rig.wait_left() == (17 if step == 0 else 45)


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["nothing", "work"])
async def test_a_silent_turn_that_parks_the_goal_again_still_counts(rig, verdict):
    goals.GoalManager(SID).set("ship the feature", max_turns=3)
    assert await rig.turn_ends() == []
    assert rig.goal.turns_used == 1
    rig.says(verdict, ITEMS if verdict == "work" else ())
    for used in (2, 3):
        (event,) = await _next_scheduled(rig) or await _next_scheduled(rig)  # the agent's park, then the schedule
        _park(1)
        await rig.turn_ends("", event=event, effect="none")
        assert rig.goal.turns_used == used
    assert rig.goal.status == "paused" and rig.wait_left() == 0


@pytest.mark.asyncio
async def test_only_the_scheduled_turn_itself_is_counted(rig):
    event = await _backed_off(rig)
    _park(12)
    await rig.turn_ends("still running", event=event, effect="read")
    used = rig.goal.turns_used
    await rig.turn_ends("", event=event, effect="none")  # a later silent turn of the goal
    assert rig.goal.turns_used == used


@pytest.mark.asyncio
async def test_a_scheduled_turn_carries_the_work_found_at_its_deadline(rig):
    event = await _backed_off(rig)
    await rig.turn_ends("", event=event, effect="none")
    assert rig.goal.probe.step == 3
    rig.says("work", ITEMS)
    (event,) = await _next_scheduled(rig)
    assert all(f"- {item}" in event.text for item in ITEMS)
    assert rig.goal.probe.step == 0
    await rig.turn_ends("", event=event, effect="none")
    assert rig.wait_left() == 30
    (event,) = await _next_scheduled(rig)  # the same items, left alone: in the prompt, but the schedule goes on
    assert ITEMS[0] in event.text and rig.goal.probe.step == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["nothing", "work"])
async def test_a_park_on_named_events_ends_in_a_turn_at_its_maximum_wait(rig, verdict):
    rig.says(verdict, ITEMS if verdict == "work" else ())
    goals.GoalManager(SID).wait_on_events(["card:t_1234abcd"], 300)
    rig.pass_time(6)
    (event,) = await rig.scan()
    assert (ITEMS[0] in event.text) == (verdict == "work")
    await rig.turn_ends("", event=event, effect="none")
    assert rig.goal.waiting_on_events == ["card:t_1234abcd"] and rig.wait_left() == 5


@pytest.mark.asyncio
async def test_a_goal_that_waits_on_its_owner_is_not_probed(rig):
    goals.GoalManager(SID).wait_on_owner("", time.time() + 30 * MIN)
    rig.pass_time(20)
    assert await rig.scan() == []
    rig.pass_time(11)
    assert len(await rig.scan()) == 1 and rig.asked == []


# ── Parked goals: the recheck ─────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("own_park", [True, False])
async def test_a_waiting_goal_is_probed_every_recheck_and_woken_by_new_work(rig, own_park):
    if own_park:
        _park(240)
        assert await rig.scan() == [] and rig.asked == []
    else:
        rig.configure(quiet_schedule_minutes=[])
        assert await rig.turn_ends() == []
        assert await rig.scan() == [] and len(rig.asked) == 1
    base = len(rig.asked)
    rig.pass_time(11)
    assert await rig.scan() == [] and await rig.scan() == []
    assert len(rig.asked) == base + 1  # the second scan is inside the same interval
    left = rig.wait_left()
    rig.says("work", ITEMS)
    rig.pass_time(11)
    (event,) = await rig.scan()
    assert ITEMS[1] in event.text and rig.wait_left() == 0
    await rig.turn_ends("", event=event, effect="none")  # the agent leaves the items alone: the wait goes on
    assert rig.wait_left() > 0
    rig.pass_time(11)
    assert await rig.scan() == []  # the same items do not start a turn at every recheck
    rig.says("work", ["t_3 merged"])
    rig.pass_time(11)
    assert len(await rig.scan()) == 1
    assert left > 0


@pytest.mark.asyncio
async def test_the_same_items_in_another_order_are_not_news(rig):
    rig.configure(quiet_schedule_minutes=[])
    assert await rig.turn_ends() == []
    rig.says("work", ITEMS)
    rig.pass_time(11)
    (event,) = await rig.scan()
    await rig.turn_ends("", event=event, effect="none")
    for items in (ITEMS[::-1], ITEMS, ITEMS[::-1] + ITEMS[:1]):
        rig.says("work", items)
        rig.pass_time(11)
        assert await rig.scan() == []


def _aged(hours):
    """What the fleet's own probe script prints for a card nobody takes and for a dead worker: only the ages move."""
    return [f"t_aaaa0001: todo for {hours:.1f} h, assigned to human:ace, not a worker, nobody on it",
            f"t_aaaa0002: reads running, no heartbeat for {hours * 60:.0f} min and no live worker"]


@pytest.mark.asyncio
@pytest.mark.parametrize("new", [
    "t_aaaa0003: todo for 2.0 h, assigned to human:ace, not a worker, nobody on it",
    "build-5min: job ended 14:03 rc=0, no turn since names it",
])
async def test_an_item_whose_age_alone_grows_wakes_a_waiting_goal_once(rig, new):
    goals.GoalManager(SID).wait_on_events(["card:t_9"], 8 * 3600)
    extra, woken = ["build-4min: job ended 14:03 rc=0, no turn since names it"], []
    for step in range(1, 13):
        rig.says("work", _aged(2 + step / 6) + extra)
        rig.pass_time(11)
        for event in await rig.scan():
            woken.append(step)
            await rig.turn_ends("", event=event, effect="none")
    assert woken == [1]
    rig.says("work", _aged(4.2) + [new])  # as many items as before, one of them new
    rig.pass_time(11)
    (event,) = await rig.scan()
    assert new in event.text and "todo for 4.2 h" in event.text


@pytest.mark.asyncio
async def test_an_item_whose_age_alone_grows_spends_the_check_ins(rig):
    turns = 0
    for step in range(1, 49):  # 8 h
        rig.says("work", _aged(2 + step / 6))
        rig.pass_time(10)
        for event in await rig.scan():
            turns += 1
            await rig.turn_ends("", event=event, effect="none")
    assert turns == 4 and rig.goal.idle_wakes == 3  # the one for news, then the check-in cap


@pytest.mark.asyncio
async def test_a_silent_recheck_turn_leaves_the_deadline_where_it_was(rig):
    goals.GoalManager(SID).wait_on_events(["card:t_1234abcd"], 1800)
    for left, item in ((19, "t_3 merged"), (8, "t_4 merged")):
        rig.says("work", [item])
        rig.pass_time(11)
        (event,) = await rig.scan()
        assert item in event.text
        await rig.turn_ends("", event=event, effect="none")
        assert rig.goal.waiting_on_events == ["card:t_1234abcd"] and rig.wait_left() == left
    rig.says("nothing")
    rig.pass_time(9)
    (event,) = await rig.scan()  # the maximum wait, 31 min after the park was set
    await rig.turn_ends("", event=event, effect="none")
    assert rig.wait_left() == 30  # a turn at the deadline starts the wait over


@pytest.mark.asyncio
async def test_a_failed_turn_retry_is_never_probed(rig):
    mgr = goals.GoalManager(SID)
    mgr.evaluate_after_turn("", turn_completed=False, max_incomplete_turns=1)
    assert rig.goal.incomplete_retry_wait
    rig.pass_time(31)
    assert len(await rig.scan()) == 1 and rig.asked == []


# ── off, shadow, and who it applies to ────────────────────────────────


async def _walk(rig):
    """The same inputs through all three places; what the goal loop decided at each."""
    seen = [await rig.turn_ends()]
    rig.pass_time(31)
    seen.append([e.text for e in await rig.scan()])
    _park(12)
    rig.pass_time(13)
    seen.append([e.text for e in await rig.scan()])
    _park(60)
    rig.pass_time(20)
    seen.append([e.text for e in await rig.scan()])
    state = rig.goal
    return seen, state.idle_wakes, state.turns_used, rig.wait_left(), rig.notices


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["nothing", "work"])
async def test_shadow_logs_at_each_place_and_decides_like_off(rig, caplog, verdict):
    rig.says(verdict, ITEMS if verdict == "work" else ())
    rig.configure(mode="off")
    usual = await _walk(rig)
    assert [len(turns) for turns in usual[0]] == [1, 1, 1, 0] and rig.asked == []

    goals.GoalManager(SID).set("ship the feature", max_turns=100)
    rig.notices.clear()
    rig.configure(mode="shadow")
    with caplog.at_level(logging.INFO):
        assert await _walk(rig) == usual
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("goal probe ")]
    n = len(ITEMS) if verdict == "work" else 0
    assert [line.split(" ms=")[0] for line in lines] == [
        f"goal probe {SID} place={place} verdict={verdict} items={n}" for place in (1, 3, 2)]
    assert all(line.endswith("acted=no") for line in lines)
    assert not any(ITEMS[0] in line for line in lines)


@pytest.mark.asyncio
async def test_switching_off_needs_no_restart(rig):
    """A bare ``on``/``off`` in YAML is a boolean."""
    text = f"goals:\n  pre_turn_probe:\n    mode: on\n    command: {sys.executable} {rig.stub}\n"
    (rig.home / "config.yaml").write_text(text)
    assert await rig.turn_ends() == []
    assert rig.wait_left() == 30
    (rig.home / "config.yaml").write_text(text.replace("mode: on", "mode: off"))
    assert len(await rig.turn_ends()) == 1
    assert len(rig.asked) == 1


@pytest.mark.asyncio
async def test_a_goal_parked_before_switching_off_still_wakes(rig):
    rig.configure({"checkin_minutes": 0})
    assert await rig.turn_ends() == []
    rig.configure({"checkin_minutes": 0}, mode="off")
    rig.pass_time(31)
    (event,) = await rig.scan()
    await rig.turn_ends("", event=event, effect="none")
    assert rig.wait_left() == 0


@pytest.mark.asyncio
async def test_only_the_listed_sessions(rig):
    rig.configure(sessions=["another"])
    assert len(await rig.turn_ends()) == 1 and rig.asked == []
    rig.configure(sessions=[SID])
    assert await rig.turn_ends() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["on", "shadow"])
async def test_a_local_session_which_no_scan_wakes_continues_as_without_a_probe(rig, mode):
    """A Desktop or TUI chat's adapter has no message handler, so the idle scan could not start the promised turn."""
    rig.source = rig.entry.origin = SessionSource(platform=Platform.LOCAL, chat_id="c1", user_id="1", chat_type="dm")
    rig.key = rig.entry.session_key = build_session_key(rig.source)
    rig.adapter = LocalSessionAdapter(SimpleNamespace(runner=rig.runner, sessions={}))
    rig.runner.adapters = {Platform.LOCAL: rig.adapter}
    queued = []

    async def _queue(source, prompt, state, stop_epoch):
        queued.append(prompt)

    rig.runner._queue_goal_continuation = _queue
    rig.configure(mode=mode)
    await rig.turn_ends()
    assert len(queued) == 1 and rig.asked == []
    assert rig.wait_left() == 0 and not any("parked" in notice for notice in rig.notices)


@pytest.mark.asyncio
async def test_one_goal_has_its_own_settings_but_the_config_off_wins(rig):
    goals.GoalManager(SID).set_quiet_schedule([5])
    goals.GoalManager(SID).set_pre_turn_probe(max_wait_minutes=45)
    assert await rig.turn_ends() == []
    assert rig.wait_left() == 5
    goals.GoalManager(SID).set_pre_turn_probe(mode="off")
    assert len(await rig.turn_ends()) == 1
    goals.GoalManager(SID).set_pre_turn_probe(mode="on")
    rig.configure(mode="off")
    assert len(await rig.turn_ends()) == 1
    with pytest.raises(ValueError, match="command"):
        goals.GoalManager(SID).set_pre_turn_probe(command="rm")
    with pytest.raises(ValueError, match="max_wait_minutes"):
        goals.GoalManager(SID).set_pre_turn_probe(max_wait_minutes=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("repeats, last", [(False, 120), (True, 58)])
async def test_a_goals_own_schedule_ends_in_the_maximum_wait_or_repeats(rig, repeats, last):
    goals.GoalManager(SID).set_quiet_schedule([10, 58], repeats=repeats)
    assert await rig.turn_ends() == []
    gaps = []
    for _ in range(4):
        gaps.append(rig.wait_left())
        (event,) = await _next_scheduled(rig)
        await rig.turn_ends("", event=event, effect="none")
    assert gaps == [10, 58, last, last]


@pytest.mark.asyncio
async def test_the_probe_runs_off_the_event_loop_and_a_goal_command_does_not_wait_for_it(rig):
    rig.runs("while not (home / 'go').exists(): time.sleep(0.05)\nprint('{\"verdict\": \"nothing\"}')")
    _park(12)
    rig.pass_time(13)
    await rig.runner._goal_idle_wake_scan()
    assert rig.runner._goal_probe_tasks  # the scan is back while the probe still runs
    async with rig.runner._goal_session_lock(SID):
        await asyncio.to_thread(lambda: goals.GoalManager(SID).pause())
    assert rig.runner._goal_probe_tasks  # and the goal is paused before it answers
    (rig.home / "go").touch()
    await rig.settle()
    assert rig.goal.status == "paused" and rig.received == []


# ── Findings left open when the probe landed (t_28e72aa9) ─────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["on", "shadow"])
async def test_a_local_goal_continues_because_no_scan_could_wake_it(rig, monkeypatch, mode):
    """A Desktop/TUI session's adapter has no message handler, so the idle scan never starts a turn there."""
    from gateway import session_automation
    from gateway.session_local import LocalSessionAdapter
    admitted = []

    async def admit(runner, adapter, source, text, *a, **k):
        admitted.append(text)
        return True

    monkeypatch.setattr(session_automation, "admit_route_wake", admit)
    rig.configure(mode=mode)
    rig.adapter = LocalSessionAdapter(SimpleNamespace(runner=rig.runner, sessions={}))
    rig.source = rig.entry.origin = SessionSource(platform=Platform.LOCAL, chat_id=SID, user_id="1", chat_type="dm")
    await rig.turn_ends()
    assert len(admitted) == 1 and rig.wait_left() == 0
    assert rig.asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("park", ["probe", "events"])
async def test_work_that_left_and_came_back_after_a_deadline_is_news(rig, park):
    if park == "probe":
        assert await rig.turn_ends() == []
    else:
        goals.GoalManager(SID).wait_on_events(["card:t_1234abcd"], 1800)
    rig.says("work", ["card A"])
    rig.pass_time(11)
    (event,) = await rig.scan()
    await rig.turn_ends("", event=event, effect="none")
    rig.says("nothing")
    (event,) = await _next_scheduled(rig)  # the deadline turn: card A is gone
    await rig.turn_ends("", event=event, effect="none")
    rig.says("work", ["card A"])
    rig.pass_time(11)
    (event,) = await rig.scan()
    assert "card A" in event.text


@pytest.mark.asyncio
@pytest.mark.parametrize("off_for", ["everyone", "this goal"])
async def test_a_wait_is_rechecked_and_ends_with_the_check_ins_off(rig, off_for):
    def checkins_off(**probe):
        rig.configure({"checkin_minutes": 0} if off_for == "everyone" else None, **probe)

    checkins_off()
    if off_for == "this goal":
        goals.GoalManager(SID).set_checkin_minutes(0)
    goals.GoalManager(SID).wait_on_events(["card:t_1234abcd"], 1800)
    rig.says("work", ITEMS)
    rig.pass_time(11)
    (event,) = await rig.scan()
    assert ITEMS[0] in event.text
    await rig.turn_ends("", event=event, effect="none")
    rig.says("nothing")
    (event,) = await _next_scheduled(rig)  # the maximum wait
    await rig.turn_ends("", event=event, effect="none")
    checkins_off(mode="off")
    assert await _next_scheduled(rig) == []  # without the probe the check-in switch decides, as before


@pytest.mark.asyncio
async def test_with_the_check_ins_off_only_the_probe_wakes_a_process_wait(rig, monkeypatch):
    monkeypatch.setattr(goals, "_pid_alive", lambda pid: True)
    rig.configure({"checkin_minutes": 0})
    goals.GoalManager(SID).wait_on(4242, reason="the build")
    rig.pass_time(200)
    assert await rig.scan() == [] and len(rig.asked) == 1  # no check-in on the process
    rig.says("work", ITEMS)
    rig.pass_time(11)
    assert len(await rig.scan()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", ["replaced", "paused"])
async def test_probe_settings_from_a_stale_manager_do_not_undo_a_newer_goal(rig, newer):
    stale, other = goals.GoalManager(SID), goals.GoalManager(SID)
    if newer == "replaced":
        other.set("another goal")
    else:
        other.pause()
    with pytest.raises(RuntimeError, match="Goal changed"):
        stale.set_pre_turn_probe(mode="off")
    assert (rig.goal.goal, rig.goal.status) == (
        ("another goal", "active") if newer == "replaced" else ("ship the feature", "paused"))
    assert rig.goal.probe.settings == {}


@pytest.mark.asyncio
async def test_a_silent_recheck_turn_leaves_the_quiet_schedule_where_it_was(rig):
    assert await rig.turn_ends() == []
    assert rig.wait_left() == 30
    rig.says("work", ["t_3 merged"])
    rig.pass_time(11)
    (event,) = await rig.scan()
    await rig.turn_ends("", event=event, effect="none")
    assert rig.wait_left() == 19 and rig.goal.probe.parked
    rig.says("nothing")
    (event,) = await _next_scheduled(rig)  # still a turn of the schedule: silent, it goes on to the next entry
    await rig.turn_ends("", event=event, effect="none")
    assert rig.wait_left() == 30 and rig.goal.probe.step == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("held_by", ["pause", "revoked sender"])
@pytest.mark.parametrize("since", ["before the probe", "during the probe"])
async def test_a_held_wake_starts_no_turn_and_stays_due(rig, held_by, since):
    """The wake is an internal event, which the inbound emergency stop and allowlist let through."""
    from agent import estop

    def hold():
        if held_by == "pause":
            estop.engage()
        else:
            rig.allowed = False

    rig.in_dm()
    rig.configure({"checkin_minutes": 0})
    goals.GoalManager(SID).wait_on_events(["card:t_1234abcd"], 1800)
    rig.pass_time(31)
    if since == "before the probe":
        hold()
        assert await rig.scan() == [] and rig.asked == []
    else:
        rig.runs(f"while not (home / 'go').exists(): time.sleep(0.01)\nprint({json.dumps({'verdict': 'nothing'})!r})")
        await rig.runner._goal_idle_wake_scan()
        hold()
        (rig.home / "go").touch()
        await rig.settle()
        assert rig.received == []
    estop.disengage()
    rig.allowed = True
    assert len(await rig.scan()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("let_in_by", ["a role", "the channel"])
async def test_a_sender_the_saved_session_cannot_vouch_for_keeps_its_wakes(rig, monkeypatch, let_in_by):
    """A role grant is not saved with the session, and a shared channel's session can have no sender at all."""
    if let_in_by == "a role":
        rig.in_dm()
        monkeypatch.setenv("DISCORD_ALLOWED_ROLES", "42")
    rig.allowed = False
    _park(30)
    rig.pass_time(31)
    assert len(await rig.scan()) == 1
