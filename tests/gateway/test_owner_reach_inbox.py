"""Owner reach over the asks filed in the approvals ledger (``gateway.owner_inbox.reach``).

``approve.py`` and the door script are stand-ins throughout. Nothing here can reach a phone.
"""

import asyncio
import contextlib
import json
from types import SimpleNamespace

import pytest

from gateway import owner_reach
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.owner_reach import CALL_AFTER_TEXT_S, HOLD_S, RETRY_S, TEXT_AFTER_S, TICK_S
from gateway.platforms.base import BasePlatformAdapter
from gateway.run import GatewayRunner
from tests.gateway.test_owner_reach import IDS, OWNER, Fleet
from tests.waiting import async_wait_until

NOT_ANSWERED = (6, "RESULT: NOT-ANSWERED")
ECHO_BUSY = (8, "RESULT: BUSY")
ANSWERED = (0, "HE SAID: The new one.\nHE SAID: B.\nRESULT: ANSWERED Echo call DL1f ended_by=bot hangup_by=bot; his words "
               "are above\n")


class InboxFleet(Fleet):
    """``asks`` is the ledger, ``reads`` every ``approve.py`` run that only reads it."""

    def __init__(self, root):
        super().__init__(root)
        self.asks, self.reads, self.broken = {}, [], False
        self.woken, self.wake_fails = [], ()  # (ask id, sid, text) of each wake; the asks whose wake fails
        self.brief = None  # what ``blocking-brief`` prints, when not each open blocking ask in full
        self.reply = {"text": (0, "approve: text delivered"), "call": NOT_ANSWERED}

    def start(self, name="default", *, inbox=True):
        reach = super().start(name)
        reach.inbox = inbox and name == "default"

        async def approve(*args):
            self.reads.append(args)
            if self.broken:
                raise RuntimeError("approve.py list: exit 13")
            if args == ("list",):
                return "".join(f"{i:>6}  {a['state']:<11} decision    {a['problem']}\n" for i, a in self.asks.items())
            if args[0] == "show":
                return json.dumps(self.asks[args[2]])
            assert args == ("blocking-brief",)
            if self.brief:
                return self.brief()
            return " ".join(f"{i}: {a['problem']}" for i, a in self.asks.items() if a["blocking"] and a["state"] == "open")

        async def door(kind, q, text, send):
            self.sent.append((kind, q.ask_id if kind == "text" else text))
            if kind == "call" and self.reply[kind][0] not in (2, 3):  # approve.py text writes no row of the door
                self.door_row(kind, text, send_id=send)
            return self.reply[kind]

        async def wake_agent(ask, sid, body):
            self.woken.append((ask["id"], sid, body))
            if ask["id"] in self.wake_fails:
                raise RuntimeError("wake-agent: exit 2")

        reach._approve, reach._door, reach._wake_agent = approve, door, wake_agent
        return reach

    def file(self, ask_id, problem="Which disk?", *, blocking=True):
        self.asks[ask_id] = {"id": ask_id, "state": "open", "problem": problem, "blocking": blocking,
                             "class": "decision", "options": [{"key": "A", "text": "The old one"}, {"key": "B", "text": "New"}],
                             "at": self.clock(), "surfaces": {"forum": {"url": "https://discord.com/channels/9/7"}}}


@pytest.fixture
def fleet(tmp_path, monkeypatch):
    monkeypatch.setattr("gateway.status.runtime_status_pid_is_live", lambda state: state.get("alive", True))
    return InboxFleet(tmp_path)


async def _listening(fleet, **kw):
    reach = fleet.start(**kw)
    await fleet.run(60)
    return reach


@pytest.mark.asyncio
async def test_a_blocking_ask_gets_one_text_then_one_call_with_the_brief(fleet):
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(TEXT_AFTER_S - TICK_S)
    assert fleet.sent == []
    await fleet.run(4 * TICK_S)
    assert fleet.sent == [("text", "A47")]
    await fleet.run(CALL_AFTER_TEXT_S - 5 * TICK_S)
    assert len(fleet.sent) == 1
    await fleet.run(3600)
    assert fleet.sent == [("text", "A47"), ("call", "A47: Which disk?")]


@pytest.mark.asyncio
async def test_an_ask_that_does_not_block_gets_neither(fleet):
    await _listening(fleet)
    fleet.file("A47", blocking=False)
    fleet.file("A48")
    await fleet.run(3 * 3600)
    assert fleet.sent == [("text", "A48"), ("call", "A48: Which disk?")]


@pytest.mark.asyncio
@pytest.mark.parametrize("after,sent", [(60, []), (TEXT_AFTER_S + 60, [("text", "A47")])])
@pytest.mark.parametrize("stop", ["his message", "answered", "off file"])
async def test_what_ends_the_silence_stops_the_text_and_the_call(fleet, after, sent, stop):
    reach = await _listening(fleet)
    fleet.file("A47")
    await fleet.run(after)
    assert reach.questions
    if stop == "his message":
        reach.saw("discord", "message")
    elif stop == "answered":
        fleet.asks["A47"]["state"] = "answered"
    else:
        (reach.dir / "OFF").touch()
    await fleet.run(2 * 3600)
    assert fleet.sent == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("deaf", ["", "discord is retrying"])
async def test_after_a_restart_an_open_ask_gets_a_new_silent_window(fleet, deaf):
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(600)
    reach = fleet.start()
    for _ in range(3 if deaf else 0):  # the platform is not back yet
        fleet.clock.now += TICK_S
        await reach.tick(deaf)
    await fleet.run(TEXT_AFTER_S)
    assert fleet.sent == [] and fleet.why() == []
    await fleet.run(4 * TICK_S)
    assert fleet.sent == [("text", "A47")]
    await fleet.run(3600)
    assert fleet.sent == [("text", "A47"), ("call", "A47: Which disk?")]


@pytest.mark.asyncio
async def test_his_message_after_the_restart_cancels(fleet):
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(600)
    reach = await _listening(fleet)
    reach.saw("discord", "message")
    await fleet.run(3600)
    assert fleet.sent == [] and fleet.why() == ["owner event: discord message on default"]


@pytest.mark.asyncio
@pytest.mark.parametrize("contact,why", [
    ("a hand call", "hand call since the question"),
    ("his message", "owner event: discord message on default"),
    ("his message before the restart", "owner event: discord message on default"),
    ("his message on another gateway", "owner event: telegram message on aegis")])
async def test_a_contact_between_the_filing_and_the_new_window_cancels(fleet, contact, why):
    """While no process times the ask, nothing else records that he was reached or was there."""
    reach, peer = await _listening(fleet), fleet.start("aegis")
    await fleet.run(60)
    fleet.file("A47")
    await fleet.run(60)
    reach.gap("reconnected")  # drops the ask as "unknown"
    await fleet.run(60)
    if contact == "his message before the restart":
        reach.saw("discord", "message")
        await fleet.run(60)
    reach = fleet.start()
    fleet.clock.now += TICK_S
    await reach.tick("discord is retrying")
    if contact == "a hand call":
        fleet.door_row("call", "About A47: which one?")
    elif contact == "his message":
        reach.saw("discord", "message")
    elif contact == "his message on another gateway":
        peer.saw("telegram", "message")
    await fleet.settle()
    fleet.clock.now += TICK_S
    await reach.tick("discord is retrying")
    await fleet.run(3600)
    assert fleet.sent == [] and fleet.why()[1:] == [why]


@pytest.mark.asyncio
@pytest.mark.parametrize("row,named", [
    ({"question": "A47: which one?"}, True), ({"question": "This is ask A47."}, True), ({"question": "Which disk?"}, True),
    ({"question": "Look here", "link": "https://discord.com/channels/9/7/1234"}, True),
    ({"question": "The UPS beeps, is it on?"}, False), ({"question": "A471: which one?"}, False),
    ({"question": "The MS-A47 is ready"}, False), ({"question": "Look", "link": "https://discord.com/channels/9/71/1"}, False)])
async def test_a_hand_contact_ends_the_timer_of_the_ask_it_names_and_of_no_other(fleet, row, named):
    await _listening(fleet)
    fleet.file("A47")
    fleet.door_row("call", **row)
    await fleet.run(TEXT_AFTER_S + 60)
    assert fleet.sent == ([] if named else [("text", "A47")])
    assert fleet.why() == (["hand call since the question"] if named else [])


class _Discord(BasePlatformAdapter):
    """Hears ``user_id`` type while the gateway is still connecting."""
    intake_age = 0.0

    def __init__(self, user_id):
        super().__init__(PlatformConfig(enabled=True, token="***"), Platform.DISCORD)
        self.user_id = user_id

    async def connect(self, *, is_reconnect=False):
        self.note_inbound(self.user_id, "typing_start")
        return True

    async def disconnect(self):
        self._mark_disconnected()

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        raise NotImplementedError

    async def get_chat_info(self, chat_id):
        return {"id": chat_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id,sent,why", [
    (OWNER, [], ["owner event: discord typing_start on default"]),
    ("somebody else", [("text", "A47"), ("call", "A47: Which disk?")], [])])
async def test_what_he_does_while_the_gateway_connects_cancels(fleet, monkeypatch, user_id, sent, why):
    """The real ``GatewayRunner.start()`` and ``watch()`` as the new process."""
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(600)
    monkeypatch.setenv("HERMES_HOME", str(fleet.root))
    monkeypatch.setattr(owner_reach, "_active", None)
    monkeypatch.setattr(owner_reach, "configured_owner_ids", lambda: IDS)
    monkeypatch.setattr(owner_reach, "OwnerReach", lambda *args, **kwargs: fleet.start())
    runner = GatewayRunner(GatewayConfig(platforms={Platform.DISCORD: PlatformConfig(enabled=True, token="***")},
                                         sessions_dir=fleet.root / "sessions"))
    monkeypatch.setattr(runner, "_create_adapter", lambda *_: _Discord(user_id))
    monkeypatch.setattr(runner, "_start_spawn_background_watchers", lambda: None)
    assert await runner.start()
    fleet.clock.now += TICK_S
    watcher = asyncio.create_task(owner_reach.watch(runner))
    try:
        await async_wait_until(lambda: owner_reach._active and owner_reach._active._inbox_seen, timeout=30)
        await fleet.run(3600)
    finally:
        watcher.cancel()
        await runner.stop()
    assert fleet.sent == sent and fleet.why() == why


@pytest.mark.asyncio
async def test_a_peer_that_heard_him_before_its_first_tick_still_counts(fleet):
    """Its early beat must not read as "serves no platform of his", which would let the others send without it."""
    await _listening(fleet)
    peer = fleet.start("aegis")
    peer.saw("telegram", "message")
    await fleet.settle()
    assert json.loads(peer._beat_path("aegis").read_text())["serves"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("beat", ["", "{}", '{"owner": {"at": 9e9, "platform": "discord", "kind": "message"}}'])
async def test_a_last_beat_that_cannot_be_used_does_not_stop_the_start(fleet, beat):
    path = fleet.root / "state/owner-reach/gateways/default.json"
    path.parent.mkdir(parents=True)
    path.write_text(beat)
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(TEXT_AFTER_S + 60)
    assert fleet.sent == [("text", "A47")]


@pytest.mark.asyncio
async def test_every_restart_starts_the_window_again(fleet):
    """Also for an ask that an "unknown" had dropped."""
    reach = await _listening(fleet)
    fleet.file("A47")
    await fleet.run(60)
    reach.gap("reconnected")
    await fleet.run(60)
    assert [why.split(":")[0] for why in fleet.why()] == ["unknown"]
    for _ in range(3):
        fleet.start()
        await fleet.run(600)
    assert fleet.sent == []
    await fleet.run(600)
    assert fleet.sent == [("text", "A47")]


@pytest.mark.asyncio
@pytest.mark.parametrize("end,sent", [("his message", []), ("a hand call", []), ("texted", ["A47"]),
                                      ("died in the send", []), ("held back", ["A47"])])
async def test_a_restart_times_only_what_was_neither_texted_nor_ended(fleet, end, sent):
    reach = await _listening(fleet)
    fleet.file("A47")
    await fleet.run(60)
    if end == "his message":
        reach.saw("discord", "typing_start")
    elif end == "a hand call":
        fleet.door_row("call", "About A47: which one?")
    elif end != "texted":
        reach._append("would_text", "inbox-A47", send="s1")
        if end == "held back":  # just before the send, for a gateway that went quiet
            reach._append("text_refused", "inbox-A47")
    await fleet.run(TEXT_AFTER_S if end == "texted" else 60)
    fleet.start()
    await fleet.run(TEXT_AFTER_S + 60)
    assert [what for kind, what in fleet.sent if kind == "text"] == sent
    await fleet.run(3600)
    assert len(_calls(fleet)) == (end == "held back")


@pytest.mark.asyncio
async def test_switched_off_nothing_is_read(fleet):
    await _listening(fleet, inbox=False)
    fleet.file("A47")
    await fleet.run(3600)
    assert fleet.reads == [] and fleet.sent == []


@pytest.mark.asyncio
async def test_one_call_covers_every_open_blocking_ask(fleet):
    """A47 and A48 are due together; A49 is texted while they wait; A50 only after the call."""
    await _listening(fleet)
    fleet.file("A47")
    fleet.file("A48", "Which plan?")
    await fleet.run(600)
    fleet.file("A49", "Which day?")
    await fleet.run(900)
    fleet.file("A50", "Which room?")
    await fleet.run(3 * 3600)
    assert sorted(what for kind, what in fleet.sent if kind == "text") == ["A47", "A48", "A49", "A50"]
    assert [what for kind, what in fleet.sent if kind == "call"] == [
        "A47: Which disk? A48: Which plan? A49: Which day? A50: Which room?"]


@pytest.mark.asyncio
async def test_an_ask_filed_after_the_call_gets_its_own(fleet):
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(3600)
    fleet.asks["A47"]["state"] = "answered"
    fleet.file("A48")
    await fleet.run(3600)
    assert [kind for kind, _ in fleet.sent] == ["text", "call"] * 2


def _calls(fleet):
    return [what for kind, what in fleet.sent if kind == "call"]


@pytest.mark.asyncio
async def test_a_call_does_not_read_out_an_ask_that_his_message_cancelled(fleet):
    reach = await _listening(fleet)
    fleet.file("A47")
    await fleet.run(60)
    reach.saw("discord", "message")
    await fleet.run(60)
    fleet.file("A48", "Which plan?")  # A47 is still open in the ledger, so the brief names both
    await fleet.run(3600)
    assert _calls(fleet) == ["A48: Which plan?"]


@pytest.mark.asyncio
async def test_a_brief_too_long_to_read_out_does_not_lose_an_ask(fleet):
    await _listening(fleet)
    fleet.file("A47", "x" * 290)
    fleet.file("A48", "Which plan?")
    await fleet.run(3 * 3600)
    [call] = _calls(fleet)
    assert "A47: xxx" in call and call.endswith("A48: Which plan?") and len(call) <= owner_reach.MAX_CHARS["call"]


@pytest.mark.asyncio
async def test_a_brief_that_counts_the_asks_is_read_out_as_it_is(fleet):
    words = "3 questions stop work. The two oldest: A47: Which disk? A48: Which disk?"
    fleet.brief = lambda: words
    await _listening(fleet)
    for ask_id in ("A47", "A48", "A49"):
        fleet.file(ask_id)
    await fleet.run(3 * 3600)
    assert _calls(fleet) == [words]


@pytest.mark.asyncio
async def test_an_answered_call_wakes_the_session_of_each_ask_it_named_once(fleet):
    fleet.reply["call"] = ANSWERED
    fleet.brief = lambda: "3 questions stop work. The two oldest: A47: Which disk? A48: Which plan?"
    await _listening(fleet)
    for ask_id in ("A47", "A48", "A49"):
        fleet.file(ask_id)
    fleet.asks["A48"]["class"] = "spend"
    await fleet.run(3 * 3600)
    assert len(_calls(fleet)) == 1
    assert [(ask_id, sid) for ask_id, sid, _ in fleet.woken] == [("A47", "DL1f"), ("A48", "DL1f")]
    decision, approval = (body for *_, body in fleet.woken)
    assert "approve.py close --id A47 --via call --source-msg DL1f --reading <A|B>\n" in decision
    assert "--via call" not in approval and "never approves" in approval
    assert all("HE SAID: The new one.\nHE SAID: B." in body for body in (decision, approval))
    assert {ask["state"] for ask in fleet.asks.values()} == {"open"}  # the gateway closed nothing


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [
    NOT_ANSWERED,  # also a voicemail
    (5, "HE SAID: Who is this?\nRESULT: UNCLEAR Echo call DL1f ended_by=callee hangup_by=callee: he spoke"),
    (7, "HE SAID: Later.\nRESULT: DEFERRED Echo call DL1f ended_by=bot: he was reached"),
    (0, "RESULT: ANNOUNCED one-way call in Echo's voice status=completed"),
    (2, "RESULT: REFUSED")])
async def test_a_call_he_did_not_answer_wakes_nobody(fleet, reply):
    fleet.reply["call"] = reply
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(3 * 3600)
    assert _calls(fleet) and fleet.woken == []


@pytest.mark.asyncio
async def test_a_wake_that_fails_stops_neither_the_next_wake_nor_the_timer(fleet):
    fleet.reply["call"], fleet.wake_fails = ANSWERED, ("A47",)
    reach = await _listening(fleet)
    fleet.file("A47")
    fleet.file("A48", "Which plan?")
    await fleet.run(3600)
    assert [ask_id for ask_id, *_ in fleet.woken] == ["A47", "A48"]
    assert [(r["event"], r["id"]) for r in fleet.ledger() if r["event"].startswith("call_wake")] == [
        ("call_wake_failed", "inbox-A47"), ("call_wake", "inbox-A48")]
    assert not reach.questions
    fleet.file("A50", "Which room?")
    await fleet.run(3600)
    assert _calls(fleet)[1:] == ["A50: Which room?"]


@pytest.mark.asyncio
async def test_switched_off_an_answered_call_wakes_nobody(fleet):
    (fleet.root / "config.yaml").write_text("gateway:\n  owner_inbox: {call_wake: false}\n")
    fleet.reply["call"] = ANSWERED
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(3 * 3600)
    assert _calls(fleet) and fleet.woken == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rc", [0, 2])
async def test_the_wake_is_queued_by_the_wake_agent_script(tmp_path, rc):
    script, seen = tmp_path / "scripts/wake-agent", tmp_path / "seen"
    script.parent.mkdir()
    script.write_text("import json, pathlib, sys\nargs = sys.argv[1:]\n"
                      "args[args.index('--body-file') + 1] = pathlib.Path(args[args.index('--body-file') + 1]).read_text()\n"
                      f"pathlib.Path({str(seen)!r}).write_text(json.dumps(args))\nsys.exit({rc})\n")
    reach = owner_reach.OwnerReach(tmp_path, tmp_path, {}, inbox=True)
    ask = {"id": "A47", "profile": "aegis", "origin": {"platform": "discord", "chat_id": "7", "message_id": "8"}}
    with pytest.raises(RuntimeError, match="exit 2") if rc else contextlib.nullcontext():
        await reach._wake_agent(ask, "DL1f", "his words")
    title = "A47: the owner answered the phone call, read it"
    assert json.loads(seen.read_text()) == [
        "--origin", "discord:7", "--title", title, "--summary", title, "--body-file", "his words",
        "--idempotency-key", "owner-inbox-A47-call-DL1f", "--wake-name", "owner-inbox", "--human-owner",
        "--home", str(tmp_path), "--transport", "socket", "--profile", "aegis"]


@pytest.mark.asyncio
async def test_a_call_put_off_by_a_starting_gateway_keeps_its_words(fleet):
    reach = await _listening(fleet)
    fleet.brief = lambda: "A47: " + "x" * 300  # our own words are used
    fleet.file("A47")
    survey, seen = reach._survey, []

    def starting_once(q):
        why, heard_until = survey(q)
        if q.texted and heard_until >= q.due:
            seen.append(q)
            if len(seen) == 2:  # the look just before the send
                return why, 0.0
        return why, heard_until

    reach._survey = starting_once
    await fleet.run(3 * 3600)
    assert _calls(fleet) == ["A47: Which disk?"] and "call_refused" in [r["event"] for r in fleet.ledger()]


@pytest.mark.asyncio
async def test_an_ask_found_while_the_call_runs_gets_its_own_call(fleet):
    reach = await _listening(fleet)
    fleet.file("A47")
    door = reach._door

    async def slow_door(kind, q, text, send):
        if kind == "call" and "A48" not in fleet.asks:
            fleet.file("A48", "Which plan?")
            assert await reach._read_inbox()
        return await door(kind, q, text, send)

    reach._door = slow_door
    await fleet.run(3 * 3600)
    assert _calls(fleet) == ["A47: Which disk?", "A48: Which plan?"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dialled", [False, True])
async def test_a_call_that_fails_covers_the_others_only_once_it_was_dialled(fleet, dialled):
    reach = await _listening(fleet)
    fleet.file("A47")
    fleet.file("A48", "Which plan?")
    name, step = ("_door", reach._door) if dialled else ("_reserve", reach._reserve)
    failed = []

    def fails_once(kind, *args):
        if kind == "call" and not failed:
            failed.append(kind)
            raise OSError("disk full")
        return step(kind, *args)

    setattr(reach, name, fails_once)
    await fleet.run(3 * 3600)
    assert failed and _calls(fleet) == ([] if dialled else ["A48: Which plan?"])


@pytest.mark.asyncio
@pytest.mark.parametrize("call,calls", [
    ("placed", ["A47: Which disk? A48: Which plan?"]),
    ("died in the call", ["A47: Which disk? A48: Which plan?"]),
    ("refused", ["A47: Which disk? A48: Which plan?", "A48: Which plan?"]),
    ("Echo was busy", ["A47: Which disk? A48: Which plan?", "A48: Which plan?"])])
async def test_after_a_restart_an_ask_that_a_call_read_out_gets_its_text_but_no_second_call(fleet, call, calls):
    reach = await _listening(fleet)
    fleet.file("A47")
    await fleet.run(TEXT_AFTER_S + 300)
    fleet.file("A48", "Which plan?")  # not texted yet when the call about A47 reads it out
    if call == "refused":
        fleet.reply["call"] = (2, "")
    elif call == "Echo was busy":
        fleet.reply["call"] = ECHO_BUSY
    elif call == "died in the call":
        append = reach._append
        reach._append = lambda event, *args, **kw: None if event == "called" else append(event, *args, **kw)
    await fleet.run(CALL_AFTER_TEXT_S - 240)
    assert _calls(fleet) == calls[:1] and ("text", "A48") not in fleet.sent
    fleet.reply["call"] = NOT_ANSWERED
    fleet.start()
    await fleet.run(3 * 3600)
    assert [what for kind, what in fleet.sent if kind == "text"] == ["A47", "A48"]
    assert _calls(fleet) == calls


async def _until_the_first_call(fleet):
    while not _calls(fleet):
        await fleet.run(TICK_S)
    return fleet.clock()


@pytest.mark.asyncio
@pytest.mark.parametrize("asks", [1, 2])
async def test_a_call_that_found_echo_busy_is_tried_again(fleet, asks):
    """Two asks due together are one call, also when it is tried again."""
    fleet.reply["call"] = ECHO_BUSY
    await _listening(fleet)
    for ask_id in ("A47", "A48")[:asks]:
        fleet.file(ask_id)
    busy_at = await _until_the_first_call(fleet)
    fleet.reply["call"] = ANSWERED
    await fleet.run(RETRY_S - TICK_S)
    assert len(_calls(fleet)) == 1
    await fleet.run(3600)
    assert len(_calls(fleet)) == 2 and len(set(_calls(fleet))) == 1
    rows = [(r["event"], r.get("rc")) for r in fleet.ledger() if r["event"] in ("would_call", "call_refused", "called")]
    assert rows == [("would_call", None), ("call_refused", 8), ("would_call", None), ("called", 0)]
    [called] = [r for r in fleet.ledger() if r["event"] == "called"]
    assert called["at"] - busy_at <= RETRY_S + 3 * TICK_S
    assert [ask_id for ask_id, *_ in fleet.woken] == ["A47", "A48"][:asks]


@pytest.mark.asyncio
async def test_an_echo_that_stays_busy_past_the_hold_drops_the_ask(fleet):
    fleet.reply["call"] = ECHO_BUSY
    reach = await _listening(fleet)
    fleet.file("A47")
    first = await _until_the_first_call(fleet)
    await fleet.run(3 * 3600)
    rows = [r for r in fleet.ledger() if r["event"] in ("call_refused", "called", "cancelled")]
    assert not reach.questions and len(_calls(fleet)) > 2
    assert [r["event"] for r in rows] == ["call_refused"] * len(_calls(fleet)) + ["cancelled"]
    assert rows[-1]["why"] == "Echo was busy until the hold ended" and rows[-1]["at"] <= first + HOLD_S


@pytest.mark.asyncio
async def test_his_message_between_two_tries_cancels_the_call(fleet):
    fleet.reply["call"] = ECHO_BUSY
    reach = await _listening(fleet)
    fleet.file("A47")
    await _until_the_first_call(fleet)
    reach.saw("discord", "message")
    await fleet.run(3600)
    assert len(_calls(fleet)) == 1 and fleet.why() == ["owner event: discord message on default"]


@pytest.mark.asyncio
async def test_a_call_that_may_have_rung_is_not_tried_again(fleet):
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(3 * 3600)
    assert _calls(fleet) == ["A47: Which disk?"]
    assert [r["rc"] for r in fleet.ledger() if r["event"] == "called"] == [6]


@pytest.mark.asyncio
async def test_a_ledger_that_does_not_answer_means_no_reach_until_it_does(fleet):
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(60)
    fleet.broken = True
    await fleet.run(3600)
    assert fleet.sent == []
    fleet.broken = False
    await fleet.run(60)
    assert fleet.sent == [("text", "A47")]


@pytest.mark.asyncio
async def test_each_fault_of_the_ledger_logs_its_start_and_its_end_once(fleet, caplog):
    caplog.set_level("INFO", logger="gateway.owner_reach")

    def lines():
        return [r.getMessage().split(";")[0] for r in caplog.records if "the filed asks" in r.getMessage()]

    await _listening(fleet)
    assert lines() == []
    down, up = "owner reach: the filed asks could not be read", "owner reach: the filed asks can be read again, {} s after the first failed read"
    fleet.broken = True
    await fleet.run(4 * TICK_S)
    assert lines() == [down]
    fleet.broken = False
    await fleet.run(4 * TICK_S)
    assert lines() == [down, up.format(4 * TICK_S)]
    fleet.broken = True
    await fleet.run(TICK_S)
    fleet.broken = False
    await fleet.run(4 * TICK_S)
    assert lines() == [down, up.format(4 * TICK_S), down, up.format(TICK_S)]


@pytest.mark.asyncio
@pytest.mark.parametrize("rc,event", [(1, "text_refused"), (2, "text_refused"), (3, "texted"), (13, "text_refused")])
async def test_a_text_that_was_not_delivered_places_no_call(fleet, rc, event):
    fleet.reply["text"] = (rc, "")
    await _listening(fleet)
    fleet.file("A47")
    await fleet.run(3600)
    assert fleet.sent == [("text", "A47")]
    assert event in [r["event"] for r in fleet.ledger()]


@pytest.mark.asyncio
async def test_the_daily_text_cap_holds_for_filed_asks(fleet):
    fleet.clock.now -= fleet.clock.now % 86400
    await _listening(fleet)
    for n in range(owner_reach.TEXTS_A_DAY + 2):
        fleet.file(f"A{n}")
    await fleet.run(3600)
    assert [kind for kind, _ in fleet.sent].count("text") == owner_reach.TEXTS_A_DAY


@pytest.mark.asyncio
async def test_only_the_default_profiles_gateway_reads_the_asks(tmp_path):
    ids = {"discord": frozenset({OWNER})}
    assert owner_reach.OwnerReach(tmp_path, tmp_path, ids, inbox=True).inbox
    assert not owner_reach.OwnerReach(tmp_path, tmp_path / "profiles" / "aegis", ids, inbox=True).inbox


@pytest.mark.asyncio
async def test_a_slow_ledger_is_cut_off(tmp_path, monkeypatch):
    monkeypatch.setattr(owner_reach, "INBOX_READ_CAP_S", 0.2)
    script = tmp_path / "scripts/approvals/approve.py"
    script.parent.mkdir(parents=True)
    script.write_text("import signal; signal.pause()\n")
    reach = owner_reach.OwnerReach(tmp_path, tmp_path, {}, inbox=True)
    async with asyncio.timeout(30):
        assert await reach._read_inbox() is False


APPROVE = """import json, pathlib, sys
here = pathlib.Path(__file__).parent
with (here / "calls").open("a") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
ask = here / "ask"
if ask.exists():
    print({"list": "   A47  open        decision    Which disk?", "show": ask.read_text(),
           "text": "approve: A47 text delivered", "blocking-brief": "A47: Which disk? I recommend A."}[sys.argv[1]])
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["", "  owner_inbox: {reach: false}\n", "  owner_inbox: {reach: true}\n"])
async def test_the_real_watcher_from_config_to_both_commands(tmp_path, monkeypatch, switch):
    """Root config -> ``watch()`` -> the two commands, run as real child processes."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text(f"gateway:\n  owner_reach: {{owner_ids: {{discord: '{OWNER}'}}}}\n{switch}")
    approve = tmp_path / "scripts/approvals/approve.py"
    door = tmp_path / "skills-shared/communication/get-ace-attention/scripts/get_attention.py"
    for script in (approve, door):
        script.parent.mkdir(parents=True)
    approve.write_text(APPROVE)
    door.write_text(f"import sys\nopen({str(tmp_path / 'door')!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                    "print('RESULT: NOT-ANSWERED')\n")
    for name, value in (("TICK_S", 0.02), ("TEXT_AFTER_S", 0.1), ("CALL_AFTER_TEXT_S", 0.1), ("_active", None),
                        ("INBOX_READ_CAP_S", 60)):  # a busy test machine may need seconds to start Python
        monkeypatch.setattr(owner_reach, name, value)
    runner = SimpleNamespace(
        _running=True, adapters={Platform.DISCORD: SimpleNamespace(intake_age=0.0)}, _profile_adapters={},
        _profile_failed_platforms={}, _primary_profile_name="default", _served_profile_homes=None,
        _primary_platform_states=lambda: {"discord": "connected"})
    task = asyncio.create_task(owner_reach.watch(runner))
    on = "true" in switch
    calls, door_log = approve.parent / "calls", tmp_path / "door"
    try:
        async with asyncio.timeout(60):
            while owner_reach._active is None or not owner_reach._active._read_until:
                await asyncio.sleep(0)
            ask = {"id": "A47", "blocking": True, "problem": "Which disk?", "surfaces": {},
                   "at": owner_reach._active.clock()}
            pending = approve.parent / "ask.new"
            pending.write_text(json.dumps(ask))
            pending.rename(approve.parent / "ask")
            reach, beats = owner_reach._active, owner_reach._active._beats
            while not door_log.exists() if on else reach._beats < beats + 20:
                await asyncio.sleep(0)
            while reach._tasks:
                await asyncio.sleep(0)
    finally:
        runner._running = False
        await task
    if not on:
        assert not calls.exists() and not door_log.exists()
        return
    assert [c for c in calls.read_text().splitlines() if c != "list"] == ["show --id A47", "text --id A47", "blocking-brief"]
    assert door_log.read_text().splitlines() == ["call --question A47: Which disk? I recommend A."]
