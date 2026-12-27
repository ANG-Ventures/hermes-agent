"""Owner reach: a blocking question met by silence on every gateway earns one text, then one call.

Real ``OwnerReach`` objects over one temp root (two of them = two gateway processes), a fake clock, and a
stand-in for the door script. Nothing here can reach a phone.
"""

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from gateway import owner_reach
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.owner_reach import CALL_AFTER_TEXT_S, HOLD_S, TEXT_AFTER_S, TICK_S, OwnerReach
from gateway.platforms.base import SendResult, merge_pending_message_event
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource

OWNER = "42"
IDS = {"discord": frozenset({OWNER}), "telegram": frozenset({OWNER})}
DELIVERED = (0, "RESULT: DELIVERED text at 10:00:00 (sender=google_voice, received=true)")
SOURCE = SessionSource(platform=Platform.DISCORD, chat_id="7", chat_name="G / #ops", user_id=OWNER, guild_id="9")


class Clock:
    now = 1_800_000_000.0
    set_back = 0.0  # how far the wall clock was set back; ``now`` itself only moves forward

    def __call__(self):
        return self.now - self.set_back

    def monotonic(self):
        return self.now


class Fleet:
    """Gateways of one host. ``sent`` lists what went through the door."""

    def __init__(self, root):
        self.root, self.clock, self.sent = root, Clock(), []
        self.stamps = True  # the door copies the send id into its ledger row
        self.reply = {"text": DELIVERED, "call": (6, "RESULT: NOT-ANSWERED")}
        self.gateways = {}

    def start(self, name="default"):
        home = self.root if name == "default" else self.root / "profiles" / name
        home.mkdir(parents=True, exist_ok=True)

        reach = OwnerReach(self.root, home, IDS, clock=self.clock, monotonic=self.clock.monotonic)

        async def door(kind, q, text, send):
            self.sent.append((kind, text, q.link))
            if self.reply[kind][0] not in (2, 3):
                self.door_row(kind, text, **({"send_id": send} if self.stamps else {}))
            return self.reply[kind]

        reach._door = door
        self.gateways[name] = reach
        return reach

    def door_row(self, kind, question, **extra):
        path = self.root / "state/ace-attention/ledger.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            fh.write(json.dumps({"kind": kind, "ts": self.clock(), "question": question, **extra}) + "\n")

    async def settle(self):
        while tasks := [t for g in self.gateways.values() for t in g._tasks]:
            await asyncio.gather(*tasks)
            await asyncio.sleep(0)  # gather of finished tasks does not yield, and their done callbacks must run

    async def run(self, seconds, *, skip=()):
        end = self.clock.now + seconds
        while self.clock.now < end:
            self.clock.now += TICK_S
            for name, gateway in self.gateways.items():
                if name not in skip:
                    await gateway.tick("")
            await self.settle()

    async def ask(self, name="default", text="Ship it?", key="k1"):
        await self.gateways[name].arm(key, text, SOURCE, since=self.clock(), message_id="55", asks=[], session_key="")

    def ledger(self):
        lines = (self.root / "state/owner-reach/ledger.jsonl").read_text().splitlines()
        return [json.loads(line) for line in lines if line]

    def why(self):
        return [r["why"] for r in self.ledger() if r["event"] == "cancelled"]


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    fleet = Fleet(tmp_path)
    # Every test gateway lives in this process; the real one checks pid and start time.
    monkeypatch.setattr("gateway.status.runtime_status_pid_is_live", lambda state: state.get("alive", True))
    return fleet


def _peer_state(fleet, name, **extra):
    home = fleet.root / "profiles" / name
    home.mkdir(parents=True, exist_ok=True)
    (home / "gateway_state.json").write_text(json.dumps(
        {"pid": os.getpid(), "platforms": {"telegram": {}}, "updated_at": "2020-01-01T00:00:00+00:00", **extra}))


async def _two_gateways(fleet):
    fleet.start()
    peer = fleet.start("aegis")
    _peer_state(fleet, "aegis")
    await fleet.run(60)
    return peer


@pytest.mark.asyncio
async def test_silence_earns_one_text_then_one_call(fleet):
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S - TICK_S)
    assert fleet.sent == []
    await fleet.run(4 * TICK_S)
    assert fleet.sent == [("text", "Ship it?", "https://discord.com/channels/9/7/55")]
    await fleet.run(CALL_AFTER_TEXT_S - 5 * TICK_S)
    assert len(fleet.sent) == 1
    await fleet.run(3600)
    assert [kind for kind, *_ in fleet.sent] == ["text", "call"]
    assert [r["event"] for r in fleet.ledger()] == ["asked", "would_text", "texted", "would_call", "called"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [60, TEXT_AFTER_S + 60])
async def test_an_owner_event_on_another_gateway_cancels_for_good(fleet, wait):
    peer = await _two_gateways(fleet)
    await fleet.ask()
    await fleet.run(wait)
    before = list(fleet.sent)
    peer.saw("telegram", "message")
    await fleet.run(2400)
    assert fleet.sent == before and [k for k, *_ in before] == ["text"] * (wait > TEXT_AFTER_S)
    assert fleet.why() == ["owner event: telegram message on aegis"]


@pytest.mark.asyncio
@pytest.mark.parametrize("serves", [False, True])
@pytest.mark.parametrize("life", ["up", "frozen", "restarted", "first start", "gone"])
async def test_a_gateway_counts_only_with_a_platform_that_has_an_owner_id(fleet, life, serves):
    """momus: only an API server, started for a few minutes at any time."""
    def momus():
        adapters = {Platform.API_SERVER: HEARS, **({Platform.TELEGRAM: HEARS} if serves else {})}
        reach, tick = fleet.start("momus"), OwnerReach.tick
        reach.tick = lambda *_: tick(reach, *owner_reach._intake(_runner(adapters), IDS))
        return reach

    fleet.start()
    if life != "first start":
        momus()
        _peer_state(fleet, "momus")
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(60)
    if life in ("restarted", "first start"):
        fleet.gateways.pop("momus", None)
        _peer_state(fleet, "momus", pid=os.getpid() if life == "first start" else -1, gateway_state="starting")
        await fleet.run(TEXT_AFTER_S)
        assert fleet.sent == [] and fleet.why() == []  # not known yet whether it counts
        _peer_state(fleet, "momus", gateway_state="running")
        await momus().tick()  # it reports as soon as it runs
    elif life == "gone":
        del fleet.gateways["momus"]
        _peer_state(fleet, "momus", alive=False, updated_at="2100-01-01T00:00:00+00:00")
    await fleet.run(TEXT_AFTER_S, skip={"momus"} if life == "frozen" else ())
    if serves and life == "frozen":
        assert fleet.sent == [] and fleet.why() == []  # it may report again
        await fleet.run(HOLD_S, skip={"momus"})
    assert [kind for kind, *_ in fleet.sent] == ([] if serves and life != "up" else ["text"])
    assert [why.split(":")[0] for why in fleet.why()] == (["unknown"] if serves and life != "up" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("text_store", [False, True])
async def test_the_asking_gateway_alone_without_an_owner_platform_sends_nothing(fleet, monkeypatch, text_store):
    reach = fleet.start()
    monkeypatch.setattr(owner_reach.owner_reach_texts, "survey",
                        lambda *_: float(fleet.clock()) if text_store else None)
    _peer_state(fleet, "aegis", alive=False)  # the gateway that would hear him: down since before the question
    tick = reach.tick
    reach.tick = lambda *_: tick(*owner_reach._intake(_runner({Platform.API_SERVER: HEARS}), IDS))
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + 60)
    assert fleet.sent == [] and fleet.why() == ["unknown: no gateway reports"]


@pytest.mark.asyncio
async def test_a_beat_from_before_a_restart_does_not_excuse_a_running_peer(fleet):
    """momus got Telegram and restarted: its old beat still says that it serves nothing."""
    fleet.start()
    momus = fleet.start("momus")
    _peer_state(fleet, "momus")
    tick = momus.tick
    momus.tick = lambda *_: tick(*owner_reach._intake(_runner({Platform.API_SERVER: HEARS}), IDS))
    await fleet.run(60)
    del fleet.gateways["momus"]
    _peer_state(fleet, "momus", pid=-1, gateway_state="running")
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + 60)
    assert fleet.sent == [] and fleet.why() == []  # waits for the new process's first beat
    _peer_state(fleet, "momus", gateway_state="running")  # that beat, still without an owner platform
    await fleet.run(60)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
async def test_a_gateway_that_starts_while_the_slot_is_taken_holds_the_send(fleet, monkeypatch):
    reach = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    reserve = reach._reserve

    def slow(*args):
        _peer_state(fleet, "momus", gateway_state="starting")
        return reserve(*args)

    monkeypatch.setattr(reach, "_reserve", slow)
    await fleet.run(TEXT_AFTER_S + 60)
    assert fleet.sent == [] and reach.questions
    _peer_state(fleet, "momus", alive=False)
    monkeypatch.setattr(reach, "_reserve", reserve)
    await fleet.run(60)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
async def test_input_on_a_platform_without_an_owner_id_cancels_nothing(fleet, monkeypatch):
    """Such input names nobody: a script's API request looks like him."""
    monkeypatch.setattr(owner_reach, "_active", fleet.start())
    await fleet.run(60)
    await fleet.ask()
    owner_reach.saw_request({"method": "prompt.submit", "params": {"text": "hi"}})
    owner_reach.saw_http("POST", "/v1/chat/completions")
    await fleet.run(TEXT_AFTER_S + 60)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
async def test_a_reply_merged_into_a_queued_message_cancels(fleet, monkeypatch):
    """The merge keeps the EARLIER message's time; the event was seen before the merge."""
    from tests.gateway.test_ask_callback_nonblocking import _Adapter

    reach = fleet.start()
    monkeypatch.setattr(owner_reach, "_active", reach)
    adapter = _Adapter(PlatformConfig(enabled=True), Platform.TELEGRAM)
    queue = {"s": MessageEvent(text="earlier", message_type=MessageType.TEXT, source=SOURCE)}
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(60)
    adapter.note_inbound(OWNER, "message")
    merge_pending_message_event(
        queue, "s", MessageEvent(text="yes", message_type=MessageType.TEXT, source=SOURCE), merge_text=True)
    assert "yes" in queue["s"].text
    await fleet.run(2400)
    assert fleet.sent == []


@pytest.mark.asyncio
async def test_somebody_else_does_not_cancel(fleet, monkeypatch):
    monkeypatch.setattr(owner_reach, "_active", fleet.start())
    await fleet.run(60)
    await fleet.ask()
    owner_reach.saw(SOURCE, "43", "message")
    await fleet.run(TEXT_AFTER_S + 60)
    assert len(fleet.sent) == 1


@pytest.mark.asyncio
async def test_a_restart_sends_nothing(fleet):
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S - 60)
    fleet.start()  # a new process: same files, empty memory
    await fleet.run(2400)
    assert fleet.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    (5, "RESULT: SENT-UNPROVEN text"), (6, "RESULT: FAILED"),
    (0, "RESULT: DELIVERED text at 1 (sender=google_voice, received=false)"),
    (0, "RESULT: DELIVERED text at 1 (sender=google_voice, received=unknown)"), (0, ""),
])
async def test_an_undelivered_text_places_no_call(fleet, reply):
    fleet.reply["text"] = reply
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(2400)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("after,sent", [(60, []), (TEXT_AFTER_S + 60, ["text"])])
async def test_the_off_file_stops_text_and_call(fleet, after, sent):
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(after)
    (fleet.root / "state/owner-reach/OFF").touch()
    await fleet.run(2400)
    assert [kind for kind, *_ in fleet.sent] == sent
    assert fleet.why() == ["off switch"]


@pytest.mark.asyncio
async def test_a_gateway_that_restarted_or_went_quiet_means_no_text(fleet):
    peer = await _two_gateways(fleet)
    await fleet.ask(key="gap")
    await fleet.run(60)
    peer.gap("new Discord session")
    await fleet.run(60)
    assert "aegis was not listening the whole time" in fleet.why()[0]
    await fleet.ask(key="quiet")
    await fleet.run(TEXT_AFTER_S + HOLD_S, skip={"aegis"})
    assert "aegis does not report" in fleet.why()[1]
    await fleet.run(3600)
    assert fleet.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["text", "call"])
async def test_a_peer_that_is_quiet_for_a_moment_before_the_due_time_costs_nothing(fleet, stage):
    await _two_gateways(fleet)
    await fleet.ask()
    if stage == "call":
        await fleet.run(TEXT_AFTER_S + 60)
    before = [kind for kind, *_ in fleet.sent]
    await fleet.run(270, skip={"aegis"})  # its last beat is over ``BEAT_STALE_S`` old for 150 s
    assert fleet.gateways["default"].questions and fleet.why() == []
    await fleet.run(TEXT_AFTER_S - 270 - TICK_S)
    assert [kind for kind, *_ in fleet.sent] == before
    await fleet.run(4 * TICK_S)
    assert [kind for kind, *_ in fleet.sent] == [*before, stage]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["text", "call"])
@pytest.mark.parametrize("silence", ["quiet", "starting"])
async def test_a_peer_still_silent_after_the_hold_drops_the_question(fleet, stage, silence):
    await _two_gateways(fleet)
    await fleet.ask()
    if stage == "call":
        await fleet.run(TEXT_AFTER_S + 60)
    before = list(fleet.sent)
    [q] = fleet.gateways["default"].questions.values()
    if silence == "starting":
        _peer_state(fleet, "aegis", pid=-1, gateway_state="starting")
    await fleet.run(q.due + HOLD_S - TICK_S - fleet.clock(), skip={"aegis"})
    assert fleet.gateways["default"].questions and fleet.sent == before
    await fleet.run(2 * TICK_S, skip={"aegis"})
    assert fleet.why() == [f"unknown: aegis {'does not report' if silence == 'quiet' else 'is still starting'}"]
    await fleet.run(3600)
    assert fleet.sent == before


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", ["default", "aegis"])
@pytest.mark.parametrize("ends", ["reads again", "adapter reconnected", "never reads again"])
async def test_a_gateway_that_ticks_again_before_its_platform_answers(fleet, stalled, ends):
    """The first beats after a stall carry the last read from before it."""
    await _two_gateways(fleet)
    reach, telegram = fleet.gateways[stalled], SimpleNamespace(intake_age=0.0)
    tick = reach.tick
    reach.tick = lambda *_: tick(*owner_reach._intake(_runner({Platform.TELEGRAM: telegram}), IDS))
    await fleet.ask()
    await fleet.run(60)
    fleet.clock.now += 200  # nothing on the host runs
    for _ in range(3):
        telegram.intake_age = 200.0 + TICK_S if not telegram.intake_age else telegram.intake_age + TICK_S
        await fleet.run(TICK_S)
    assert fleet.gateways["default"].questions and fleet.why() == []
    if ends == "never reads again":
        [q] = fleet.gateways["default"].questions.values()
        while fleet.clock() < q.due + HOLD_S - TICK_S:
            telegram.intake_age += TICK_S
            await fleet.run(TICK_S)
        assert fleet.gateways["default"].questions and fleet.sent == []
        telegram.intake_age += TICK_S
        await fleet.run(TICK_S)
        assert fleet.why() == [f"unknown: {stalled} is behind with reading its input"]
        return
    telegram.intake_age = None if ends == "adapter reconnected" else 0.0
    await fleet.run(TICK_S)
    telegram.intake_age = 0.0
    await fleet.run(TEXT_AFTER_S)
    assert [kind for kind, *_ in fleet.sent] == (["text"] if ends == "reads again" else [])
    assert len(fleet.why()) == (ends == "adapter reconnected")


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled", ["default", "aegis"])
@pytest.mark.parametrize("he_wrote", [False, True])
async def test_a_read_from_before_a_stall_sends_nothing_although_it_reached_the_due_time(fleet, stalled, he_wrote):
    await _two_gateways(fleet)
    reach, telegram = fleet.gateways[stalled], SimpleNamespace(intake_age=0.0)
    tick = reach.tick
    reach.tick = lambda *_: tick(*owner_reach._intake(_runner({Platform.TELEGRAM: telegram}), IDS))
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S)  # read up to the due time; the next tick would send
    assert fleet.sent == [] and fleet.gateways["default"].questions
    fleet.clock.now += 200
    telegram.intake_age = 200.0
    for _ in range(3):
        telegram.intake_age += TICK_S
        await fleet.run(TICK_S)
    assert fleet.sent == [] and fleet.why() == []
    if he_wrote:
        reach.saw("telegram", "message")
    telegram.intake_age = 0.0
    await fleet.run(4 * TICK_S)
    assert [kind for kind, *_ in fleet.sent] == ([] if he_wrote else ["text"])


@pytest.mark.asyncio
async def test_a_peer_that_reports_again_during_the_hold_lets_the_text_go(fleet):
    await _two_gateways(fleet)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + 300, skip={"aegis"})
    assert fleet.sent == [] and fleet.why() == []
    await fleet.run(60)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before it went quiet", "while it was quiet"])
async def test_an_owner_event_on_a_quiet_peer_cancels(fleet, when):
    peer = await _two_gateways(fleet)
    await fleet.ask()
    await fleet.run(60)
    if when == "before it went quiet":
        peer.saw("telegram", "message")
        await fleet.settle()  # the beat with his event is written, and nobody has read it yet
        fleet.clock.now += 300
    else:
        await fleet.run(300, skip={"aegis"})
        assert fleet.why() == []
        peer.saw("telegram", "message")
        await fleet.settle()
    await fleet.run(TICK_S, skip={"aegis"})
    assert fleet.why() == ["owner event: telegram message on aegis"]
    await fleet.run(3600)
    assert fleet.sent == []


@pytest.mark.asyncio
async def test_a_message_that_waited_out_a_stall_is_read_before_deciding(fleet):
    reach = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(60)
    fleet.clock.now += TEXT_AFTER_S  # the loop froze; his message is queued behind the first tick
    await reach.tick("")
    await fleet.settle()
    assert fleet.sent == []
    reach.saw("discord", "message")
    assert reach.questions == {}  # at arrival, not at the next tick
    await fleet.run(3600)
    assert fleet.sent == []


@pytest.mark.asyncio
async def test_a_gateway_that_never_reported_means_no_text(fleet):
    fleet.start()
    _peer_state(fleet, "old-code")
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(3600)
    assert fleet.sent == []


@pytest.mark.asyncio
async def test_a_gateway_that_was_down_all_along_does_not_block(fleet):
    fleet.start()
    _peer_state(fleet, "retired", alive=False)
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + 60)
    assert len(fleet.sent) == 1


@pytest.mark.asyncio
async def test_a_hand_text_or_call_since_the_question_stops_ours(fleet):
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    fleet.door_row("text", "Something else?")
    await fleet.run(3600)
    assert fleet.sent == []
    assert fleet.why() == ["hand text since the question"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stamps", [True, False])
async def test_a_hand_call_in_our_own_words_or_an_unstamped_text_stops_our_call(fleet, stamps):
    fleet.stamps = stamps
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + 60)
    if stamps:
        fleet.door_row("call", "Ship it?")
    await fleet.run(3600)
    assert [kind for kind, *_ in fleet.sent] == ["text"]
    assert fleet.why() == [f"hand {'call' if stamps else 'text'} since the question"]


@pytest.mark.asyncio
async def test_the_daily_text_cap_holds_across_restarts_and_calls_have_none(fleet):
    fleet.clock.now -= fleet.clock.now % 86400  # the whole run fits in one day (tests run in UTC)
    for i in range(9):
        fleet.start()
        await fleet.run(60)
        await fleet.ask(text=f"Q{i}?", key=str(i))
        await fleet.run(TEXT_AFTER_S + CALL_AFTER_TEXT_S + 120)
    kinds = [kind for kind, *_ in fleet.sent]
    assert (kinds.count("text"), kinds.count("call")) == (8, 8)


@pytest.mark.asyncio
async def test_a_text_the_door_refused_waits_and_is_not_counted(fleet):
    fleet.reply["text"] = (3, "RESULT: REFUSED another text went to him 2 min ago")
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + 60)
    fleet.reply["text"] = DELIVERED
    await fleet.run(3 * 60)
    assert [r["event"] for r in fleet.ledger()][-1] == "texted"


@pytest.mark.asyncio
async def test_a_call_leaves_only_its_result_line(fleet):
    fleet.reply["call"] = (0, "HE SAID: yes ship it\nRESULT: ANSWERED Echo call X")
    fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(TEXT_AFTER_S + CALL_AFTER_TEXT_S + 120)
    row = fleet.ledger()[-1]
    assert (row["event"], row["rc"], row["result"]) == ("called", 0, "RESULT: ANSWERED Echo call X")
    assert "yes ship it" not in json.dumps(fleet.ledger())


@pytest.mark.asyncio
async def test_only_a_blocking_question_that_was_posted_is_timed(fleet, monkeypatch):
    reach = fleet.start()
    monkeypatch.setattr(owner_reach, "_active", reach)
    monkeypatch.setattr(owner_reach.time, "time", fleet.clock)
    q = {"question": "Ship?", "blocking": True}
    await owner_reach.Asked([{**q, "blocking": False}]).posted(SOURCE, SendResult(success=True, message_id="1"))
    await owner_reach.Asked([q]).posted(SOURCE, SendResult(success=False))
    answered = owner_reach.Asked([q])
    answered.closed()
    await answered.posted(SOURCE, SendResult(success=True, message_id="1"))
    assert reach.questions == {}
    early = owner_reach.Asked([q])
    fleet.clock.now += 5
    reach.saw("discord", "message")  # he wrote while the turn was still ending
    await early.posted(SOURCE, SendResult(success=True, message_id="1"))
    assert reach.questions == {}
    fleet.clock.now += 5
    asked = owner_reach.Asked([q])
    fleet.clock.now += 5
    await asked.posted(SOURCE, SendResult(success=True, message_id="1"))
    assert len(reach.questions) == 1
    asked.closed()
    assert reach.questions == {}
    await fleet.settle()


@pytest.mark.asyncio
async def test_the_door_gets_the_question_the_chat_and_the_link(fleet):
    script = fleet.root / "skills-shared/communication/get-ace-attention/scripts/get_attention.py"
    script.parent.mkdir(parents=True)
    script.write_text("import sys, json; import os; print(json.dumps([*sys.argv[1:], os.environ['ATTENTION_SEND_ID']])); print('RESULT: X'); sys.exit(3)")
    reach = fleet.start("aegis")
    q = SimpleNamespace(where="Discord, G / #ops", link="https://discord.com/channels/9/7/55", ask_id="", code="")
    rc, out = await OwnerReach._door(reach, "text", q, "Ship it?", "s1")
    assert rc == 3
    assert json.loads(out.splitlines()[0]) == [
        "text", "--question", "Ship it?", "--where", q.where, "--link", q.link, "--agent", "Aegis", "s1"]


def test_the_gateway_starts_the_watcher():
    from gateway.run import GatewayRunner
    assert "_owner_reach_watcher" in GatewayRunner._POST_RECONNECT_WATCHERS
    assert callable(GatewayRunner._owner_reach_watcher)


@pytest.mark.asyncio
@pytest.mark.parametrize("healthy,kinds", [(True, ["text", "call"]), (False, [])])
async def test_the_real_watcher_from_config_to_door(tmp_path, monkeypatch, healthy, kinds):
    """Root config -> ``watch()`` -> posted question -> the door script, run as a real child process."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(f"gateway:\n  owner_reach:\n    owner_ids:\n      discord: '{OWNER}'\n")
    script = tmp_path / "skills-shared/communication/get-ace-attention/scripts/get_attention.py"
    script.parent.mkdir(parents=True)
    script.write_text(
        "import sys, pathlib\n"
        f"open({str(tmp_path / 'sent')!r}, 'a').write(sys.argv[1] + '\\n')\n"
        "print('RESULT: DELIVERED text (received=true)' if sys.argv[1] == 'text' else 'RESULT: NOT-ANSWERED')\n")
    for name, value in (("TICK_S", 0.02), ("TEXT_AFTER_S", 0.1), ("CALL_AFTER_TEXT_S", 0.1), ("_active", None)):
        monkeypatch.setattr(owner_reach, name, value)
    config = SimpleNamespace(platforms={Platform.DISCORD: PlatformConfig(enabled=True)})
    runner = SimpleNamespace(
        _running=True, config=config, adapters={Platform.DISCORD: SimpleNamespace(intake_age=0.0 if healthy else None)},
        _profile_adapters={}, _profile_failed_platforms={}, _primary_profile_name="default", _served_profile_homes=None,
        _primary_platform_states=lambda: {"discord": "connected"})
    task = asyncio.create_task(owner_reach.watch(runner))
    try:
        async with asyncio.timeout(30):
            while owner_reach._active is None or not owner_reach._active._read_until:
                await asyncio.sleep(0)
            asked = owner_reach.Asked([{"question": "Ship?", "blocking": True}])
            await asked.posted(SOURCE, SendResult(success=True, message_id="55"))
            while owner_reach._active.questions or owner_reach._active._tasks:
                await asyncio.sleep(0)
    finally:
        runner._running = False
        await task
    sent = tmp_path / "sent"
    assert (sent.read_text().split() if sent.exists() else []) == kinds


@pytest.mark.asyncio
async def test_an_off_file_made_while_the_slot_is_taken_stops_the_send(fleet, monkeypatch):
    reach = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    reserve = reach._reserve

    def slow(*args):
        why = reserve(*args)
        (reach.dir / "OFF").touch()
        return why

    monkeypatch.setattr(reach, "_reserve", slow)
    await fleet.run(TEXT_AFTER_S + 60)
    assert fleet.sent == []
    assert fleet.why() == ["off switch"]


@pytest.mark.asyncio
async def test_a_room_name_with_a_line_separator_keeps_the_ledger_readable(fleet):
    reach = fleet.start()
    await fleet.run(60)
    room = SessionSource(platform=Platform.DISCORD, chat_id="7", chat_name="ops\u2028room", user_id=OWNER, guild_id="9")
    await reach.arm("k1", "Ship it?", room, since=fleet.clock.now, message_id="55", asks=[], session_key="")
    await fleet.run(TEXT_AFTER_S + 60)
    assert len(fleet.sent) == 1


# ── is every way in watched? ────────────────────────────────────────────────────────────────────

def _cut_row(cut):
    return (json.dumps({"kind": "text", "ts": 0, "question": "café"}, ensure_ascii=False) + "\n").encode()[:cut]


@pytest.mark.parametrize("cut", [1, 20, -4, -3, -2])  # -4 is inside the two bytes of the é
@pytest.mark.parametrize("name", ["owner-reach", "ace-attention"])
@pytest.mark.asyncio
async def test_a_row_that_is_still_being_written_keeps_the_question(fleet, name, cut):
    """Each ledger gets its rows while a gateway reads it, so the last row can be there in part."""
    fleet.start()
    await fleet.run(60)
    fleet.door_row("text", "before the question")
    fleet.clock.now += 1
    await fleet.ask()
    reach, path = fleet.gateways["default"], fleet.root / "state" / name / "ledger.jsonl"
    whole = path.read_bytes()
    path.write_bytes(whole + _cut_row(cut))
    await fleet.run(60)
    assert reach.questions
    path.write_bytes(whole)
    await fleet.run(TEXT_AFTER_S)
    assert [kind for kind, *_ in fleet.sent] == ["text"]


@pytest.mark.parametrize("raw, rows", [
    (b'{"a": 1}\n{"a": 2}', [{"a": 1}, {"a": 2}]), (b'{"a": 1}\n{"a"', [{"a": 1}]), (b'{"a"', []), (b"", []),
    (b'\xef\xbb\xbf{"a": 1}\n', [{"a": 1}]), (b'{"a"\n{"a": 2}\n', [{"a": 2}]), (b'{"a": 1}\n{"a"\n\xc3\n{"a": 2}\n', [{"a": 1}, {"a": 2}])])
def test_a_torn_row_is_skipped_and_counted_once(tmp_path, caplog, raw, rows):
    path = tmp_path / "ledger.jsonl"
    path.write_bytes(raw)
    assert owner_reach._rows(path) == rows
    torn = sum(line not in (b"", b'{"a": 1}', b'{"a": 2}', b'\xef\xbb\xbf{"a": 1}') for line in raw.split(b"\n"))
    assert [r.args[0] for r in caplog.records] == [torn] * bool(torn)


def _runner(adapters, states=None, profiles=None):
    states = states or {p.value: "connected" for p in adapters}
    return SimpleNamespace(
        adapters=adapters, _profile_adapters=profiles or {}, _profile_failed_platforms={},
        _primary_profile_name="default", _served_profile_homes={"default": None, **(profiles or {})},
        _profile_configs={name: GatewayConfig() for name in profiles or {}}, _unreadable_signatures=None,
        _primary_platform_states=lambda: states,
        _secondary_platform_states=lambda name: {p.value: "connected" for p in profiles[name]})


HEARS, DEAF = SimpleNamespace(intake_age=0.0), SimpleNamespace(intake_age=None)


def test_only_a_gateway_whose_every_platform_with_an_owner_id_reports_is_certain():
    def deaf(runner, ids):
        return owner_reach._intake(runner, ids)[0]

    assert deaf(_runner({Platform.DISCORD: HEARS, Platform.API_SERVER: HEARS}), IDS) == ""
    assert deaf(_runner({}), IDS) == ""  # desktop, web and CLI only
    assert deaf(_runner({Platform.DISCORD: DEAF}), IDS) == "discord intake not certain"
    assert deaf(_runner({Platform.DISCORD: HEARS, Platform.LOCAL: DEAF, Platform.MATRIX: DEAF}), IDS) == ""
    assert deaf(_runner({Platform.DISCORD: HEARS}, {"api_server": "unavailable", "matrix": "retrying"}), IDS) == ""
    assert deaf(_runner({}, {"discord": "retrying"}), IDS) == "discord is retrying"
    assert deaf(_runner({}, {"telegram": "retrying"}), IDS) == "telegram is retrying"
    assert deaf(_runner({}, {"telegram": "unavailable"}), IDS) == "telegram is unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("text,why", [
    ("model: {default: m}\n", ""), ("a: [unclosed\n  b: }", "the config of profile alpha did not load")])
async def test_a_profile_whose_first_config_is_broken_is_unknown(tmp_path, monkeypatch, text, why):
    """The gateway then runs it from .env alone, without the platforms only its config.yaml enables."""
    from tests.gateway.test_multiplex_secondary_connect_parallel import _drain_background_tasks, _make_runner, _mkprofile
    runner, home = _make_runner(tmp_path, monkeypatch)
    _mkprofile(home, "alpha", config_yaml=text)
    runner._profile_configs = {}
    try:
        await runner._start_secondary_profile_adapters()
        assert "alpha" in runner._profile_configs
        assert owner_reach._intake(runner, IDS)[0] == why
    finally:
        await _drain_background_tasks(runner)


def test_a_bot_that_only_a_secondary_profile_runs_counts():
    """The shared config enables Discord; the default profile has no token and skips it."""
    skipped = {"discord": "not_configured"}
    assert owner_reach._intake(_runner({}, skipped, {"work": {Platform.DISCORD: HEARS}}), IDS) == ("", 0.0)
    assert owner_reach._intake(_runner({}, skipped, {"work": {Platform.DISCORD: DEAF}}), IDS)[0] == "discord intake not certain"


def test_an_adapter_reports_nothing_until_it_says_so():
    from gateway.platforms.base_owner_intake import OwnerIntakeMixin
    assert OwnerIntakeMixin().intake_age is None


@pytest.fixture
def seen(monkeypatch):
    seen = []
    monkeypatch.setattr(owner_reach, "_active", SimpleNamespace(
        owner_ids=IDS, is_owner=lambda platform, user: str(user) in IDS.get(platform, ()),
        saw=lambda platform, kind, idle=0.0: seen.append((platform, kind, idle)),
        gap=lambda why: seen.append(("gap", why))))
    return seen


@pytest.mark.parametrize("request_,counts", [
    ({"method": "prompt.submit", "params": {"text": "hi"}}, True),
    ({"method": "prompt.submit", "params": {"text": "hi", "finite": True}}, False),
    ({"method": "session.steer", "params": {}}, True), ({"method": "approval.respond"}, True),
    ({"id": "srq-1", "result": {}}, True), ({"method": "a.method.added.later"}, True),
    ({"method": "cron.manage", "params": {"action": "list"}}, False),
    ({"method": "cron.manage", "params": {"action": "run"}}, True),
    ({"method": "worker.persist"}, False), ({"method": "gateway.ping"}, False),
    ({"method": "client.activity", "params": {"idle_seconds": 40, "away": True}}, False),
])
def test_a_local_request_counts_unless_a_machine_sends_it(seen, request_, counts):
    owner_reach.saw_request(request_)
    assert bool(seen) is counts


def test_a_client_that_reports_him_at_the_computer_counts_from_when_he_was(seen):
    owner_reach.saw_request({"method": "client.activity", "params": {"idle_seconds": 40}})
    assert seen == [("local", "at the computer", 40)]


@pytest.mark.asyncio
async def test_activity_from_before_the_question_does_not_cancel_it(fleet):
    reach = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    await fleet.run(30)
    reach.saw("discord", "typing", 45)
    assert reach.questions
    reach.saw("discord", "typing", 5)
    assert not reach.questions
    await fleet.settle()


def test_matrix_reports_everyone_named_in_a_sync(monkeypatch):
    from plugins.platforms.matrix.adapter_sync import MatrixIntakeMixin
    people, gaps = [], []
    adapter = MatrixIntakeMixin()
    adapter.note_inbound = lambda user, kind: people.append((user, kind))
    adapter.note_intake_gap = gaps.append
    adapter.note_sync({"rooms": {
        "join": {"!a": {
            "timeline": {"limited": True, "events": [{"type": "m.room.encrypted", "sender": "@a"}]},
            "ephemeral": {"events": [
                {"type": "m.typing", "content": {"user_ids": ["@b"]}},
                {"type": "m.receipt", "content": {"$e": {"m.read": {"@c": {"ts": 1}}}}}]}}},
        "invite": {"!b": {"invite_state": {"events": [{"type": "m.room.member", "sender": "@d"}]}}}}})
    assert people == [("@a", "m.room.encrypted"), ("@b", "m.typing"), ("@c", "m.receipt"), ("@d", "m.room.member")]
    assert gaps == ["a Matrix sync was cut short"]
    adapter.note_sync({"next_batch": "s2"})


@pytest.mark.parametrize("user,message,expected", [
    (SimpleNamespace(id=42), None, ("telegram", "update", 0.0)),
    (None, None, ("gap", "a Telegram update without a person")),
    (SimpleNamespace(id=1087968824), SimpleNamespace(sender_chat=object()), ("gap", "a Telegram update without a person")),
])
def test_telegram_reports_a_person_or_a_gap(seen, user, message, expected):
    from gateway.platforms.base_owner_intake import OwnerIntakeMixin
    from plugins.platforms.telegram.telegram_intake import TelegramIntakeHealthMixin

    class Adapter(TelegramIntakeHealthMixin, OwnerIntakeMixin):
        platform = Platform.TELEGRAM

    Adapter().note_update(SimpleNamespace(effective_user=user, effective_message=message))
    assert seen == [expected]


@pytest.mark.asyncio
async def test_the_link_is_the_chat_when_the_message_may_not_hold_the_question(fleet, monkeypatch):
    reach = fleet.start()
    monkeypatch.setattr(owner_reach, "_active", reach)
    asked = owner_reach.Asked([{"question": "Ship?", "blocking": True}])
    await asked.posted(SOURCE, SendResult(success=True, message_id="1"), exact=False)
    (q,) = reach.questions.values()
    assert q.link == "https://discord.com/channels/9/7"
    assert not q.where.startswith("Discord")  # the door refuses "Discord" without a link to a message
    assert "#ops" in q.where


@pytest.mark.asyncio
@pytest.mark.parametrize("held,blocking,exact", [
    (None, (True, True), True),  # the adapter posts one message
    ((0,), (True, True), False), ((0,), (True, False), True), ((1,), (True, False), False), ((0, 1), (True, True), True)])
async def test_only_a_message_with_every_blocking_question_is_exact(monkeypatch, held, blocking, exact):
    from gateway import run_turn_runner_clarify_delivery as delivery
    got = []

    async def posted(self, source, result, *, exact=True, adapter=None):
        got.append(exact)

    async def send_ask(_chat_id, questions, **kwargs):
        raw = None if held is None else {"questions": [questions[i] for i in held]}
        return SendResult(success=True, message_id="1", raw_response=raw)

    monkeypatch.setattr(delivery.Asked, "posted", posted)
    ctx = SimpleNamespace(_status_chat_id="7", source=SOURCE, session_key="s", _status_thread_metadata=None)
    runner = SimpleNamespace(_ctx=ctx, _status_adapter_now=lambda: SimpleNamespace(send_ask=send_ask))
    await delivery.ask_poster(runner, None, [{"question": "Q?", "irreversible": False, "blocking": b} for b in blocking])()
    assert got == [exact]


REPLACEABLE = {"question": "Restart now?", "choices": ["Yes", "-- Wait"], "blocking": True, "irreversible": False, "ref": "r1"}


async def _texted(fleet, monkeypatch, asks, source=SOURCE, approve="print('A47')", door=""):
    """What the door was run with for a question he did not see. ``approve`` stands in for approve.py."""
    for path, body in (("scripts/approvals/approve.py", approve),
                       ("skills-shared/communication/get-ace-attention/scripts/get_attention.py", door)):
        script = fleet.root / path
        script.parent.mkdir(parents=True)
        script.write_text("import json, sys, pathlib\n"
                          "pathlib.Path(__file__ + '.log').open('a').write(json.dumps(sys.argv[1:]) + chr(10))\n" + body)
    reach = fleet.start()
    del reach._door  # the real one
    await fleet.run(60)
    monkeypatch.setattr(owner_reach, "_active", reach)
    monkeypatch.setattr(owner_reach.time, "time", fleet.clock)
    await owner_reach.Asked(asks, "key-1").posted(source, SendResult(success=True, message_id="55"))
    await fleet.run(TEXT_AFTER_S + 60)

    def ran(path):
        log = fleet.root / (path + ".log")
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return ran("scripts/approvals/approve.py"), ran("skills-shared/communication/get-ace-attention/scripts/get_attention.py")


@pytest.mark.asyncio
async def test_the_text_carries_the_code_and_the_choices_to_answer_by_text(fleet, monkeypatch):
    (registered,), (text,) = await _texted(fleet, monkeypatch, [REPLACEABLE])
    assert registered[0] == "question" and text[0] == "text"
    assert registered[-2:] == ["--choice=Yes", "--choice=-- Wait"]
    given = dict(zip(registered[1::2], registered[2::2]))
    assert (given["--origin"], given["--session-key"], given["--profile"], given["--ref"], given["--link"]) == (
        "discord:7", "key-1", "default", "r1", "https://discord.com/channels/9/7/55")
    assert text[-4:] == ["--code", "A47", "--choice=Yes", "--choice=-- Wait"]


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [340, 400, 401])
async def test_a_question_is_judged_whole_and_gets_no_code_when_his_text_cuts_it(fleet, monkeypatch, length):
    """A condition at its end decides whether a yes by text may release anything."""
    end = '\nBut do it only if "Argus" is idle.'
    question = "Restart my own gateway now? " + "x" * (length - 28 - len(end)) + end
    registered, (text,) = await _texted(fleet, monkeypatch, [{**REPLACEABLE, "question": question}])
    assert [given[given.index("--question") + 1] for given in registered] == ([question] if length <= 400 else [])
    assert ("--code" in text) == (length <= 400) and len(text[text.index("--question") + 1]) == min(length, 400)


TELEGRAM_DM = SessionSource(platform=Platform.TELEGRAM, chat_id="7", user_id=OWNER)
PLAIN = {k: v for k, v in REPLACEABLE.items() if k != "ref"} | {"prefix": ""}  # as clarify makes it without buttons or list


@pytest.mark.asyncio
@pytest.mark.parametrize("approve", ["print('A47')", "sys.exit(2)"])
async def test_a_telegram_dm_gets_a_code_with_the_needs_you_list_off(fleet, monkeypatch, approve):
    """Through the real poster: the tool gave no ref, so owner reach makes one and saves the question for approve.py."""
    from gateway import run_turn_runner_clarify_delivery as delivery
    monkeypatch.setattr("gateway.ask_store.owner_lane", lambda: "")
    asks, asks_dir = [dict(PLAIN)], fleet.root / "gateway" / "asks"
    real = owner_reach.Asked

    async def send_ask(*a, **kw):
        return SendResult(success=True, message_id="55")

    class Poster:
        """Stands where ``_texted`` posts the question."""
        def __init__(self, questions, session_key):
            ctx = SimpleNamespace(_status_chat_id="7", source=TELEGRAM_DM, session_key=session_key, _status_thread_metadata=None)
            runner = SimpleNamespace(_ctx=ctx, _status_adapter_now=lambda: SimpleNamespace(send_ask=send_ask))
            self.post = delivery.ask_poster(runner, None, questions)
            assert "ref" not in questions[0]  # the agent's result is made from these

        async def posted(self, *_):
            await self.post()

    monkeypatch.setattr(delivery, "Asked", real)
    monkeypatch.setattr(owner_reach, "Asked", Poster)
    (registered,), (text,) = await _texted(fleet, monkeypatch, asks, approve=approve)
    given = dict(zip(registered[1::2], registered[2::2]))
    saved = [json.loads(path.read_text()) for path in asks_dir.glob("*.json")]
    assert given["--origin"] == "telegram:7" and given["--ref"]
    if "exit" in approve:
        assert "--code" not in text and saved == []
        return
    assert text[text.index("--code") + 1] == "A47"
    (record,) = saved
    assert [(q["ref"], q["answer"]) for q in record["questions"]] == [(given["--ref"], None)] and record["session_key"] == "key-1"
    adapter = SimpleNamespace(asks_have_buttons=False, _asks_dir=asks_dir)
    runner = SimpleNamespace(_ctx=SimpleNamespace(session_key="key-1", source=TELEGRAM_DM), _status_adapter_now=lambda: adapter)
    assert delivery.close_asks(runner, []) is None and delivery.close_asks(runner, ["other"]) is None
    assert delivery.close_asks(runner, [given["--ref"]])["closed"] == [given["--ref"]] and not list(asks_dir.glob("*.json"))


@pytest.mark.asyncio
async def test_a_door_that_does_not_know_the_code_sends_the_text_without_it(fleet, monkeypatch):
    door = "if '--code' in sys.argv: sys.exit(2)\nprint('RESULT: DELIVERED received=true')"
    _, (refused, sent) = await _texted(fleet, monkeypatch, [REPLACEABLE], door=door)
    assert "--code" in refused and "--code" not in sent and "--choice=Yes" not in sent
    (q,) = owner_reach._active.questions.values()
    assert q.texted


@pytest.mark.asyncio
async def test_a_question_closed_just_before_its_text_is_run_is_no_error(fleet, monkeypatch):
    reach = fleet.start()
    del reach._door
    q = owner_reach._Question("k", "Q?", "Discord, G", "l", 0.0, 0.0, [], code="A47", choices=["Yes"])  # ``close`` ran
    script = fleet.root / "skills-shared/communication/get-ace-attention/scripts/get_attention.py"
    script.parent.mkdir(parents=True)
    script.write_text("import sys; print(sys.argv[-1])")
    assert await reach._door("text", q, "Q?", "s1") == (0, "--choice=Yes\n")


@pytest.mark.asyncio
@pytest.mark.parametrize("asks,source,approve", [
    ([REPLACEABLE], SOURCE, "sys.exit(2)"),  # switched off, or no ledger
    ([{**REPLACEABLE, "irreversible": True}], SOURCE, "print('A47')"),
    ([{**REPLACEABLE, "ref": None}], SOURCE, "print('A47')"),  # the agent is still waiting for it
    ([REPLACEABLE, {**REPLACEABLE, "ref": "r2"}], SOURCE, "print('A47')"),  # the text shows only the first
    ([REPLACEABLE], SessionSource(platform=Platform.TELEGRAM, chat_id="7", thread_id="3", user_id=OWNER), "print('A47')"),
    ([REPLACEABLE], SessionSource(platform=Platform.DISCORD, chat_id="7", user_id=OWNER, profile="other"), "print('A47')"),
])
async def test_without_a_code_the_text_still_goes_out(fleet, monkeypatch, asks, source, approve):
    registered, (text,) = await _texted(fleet, monkeypatch, asks, source, approve)
    assert "--code" not in text and text[0] == "text" and len(registered) == ("exit" in approve)
