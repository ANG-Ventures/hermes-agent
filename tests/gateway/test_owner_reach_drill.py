"""The owner reach drill: one text, then one call, on short timers, beside a gateway that it leaves alone."""

import pytest

from gateway.owner_reach import TEXT_AFTER_S, TEXTS_A_DAY, TICK_S
from scripts import owner_reach_drill
from tests.gateway.test_owner_reach import Fleet


@pytest.fixture
def fleet(tmp_path):
    return Fleet(tmp_path)


def _drill(fleet):
    """A drill whose door is the fleet's stand-in. It never joins ``fleet.gateways``: it is no gateway."""
    drill = owner_reach_drill.Drill(fleet.root, clock=fleet.clock, monotonic=fleet.clock.monotonic)
    drill.sent = []

    async def door(kind, q, text, send):
        drill.sent.append((kind, text, fleet.clock.now))
        fleet.door_row(kind, text, send_id=send)
        return fleet.reply[kind]

    drill._door = door
    return drill


async def _run(fleet, drill, *, each=None):
    async def sleep(seconds):
        for task in list(drill._tasks):
            await task
        fleet.clock.now += seconds
        if each:
            await each()

    return await owner_reach_drill.run(drill, 60, 120, sleep)


def test_without_the_flag_nothing_is_sent(monkeypatch, capsys):
    monkeypatch.setattr(owner_reach_drill, "Drill", None)  # not even built
    assert owner_reach_drill.main([]) == 0
    out = capsys.readouterr().out
    assert out.count("DRILL, not a real question") == 2 and "Nothing sent" in out


@pytest.mark.parametrize("times", [["--text-min", "3"], ["--text-min", "-1"], ["--call-min", "nan"]])
def test_times_out_of_order_are_refused(monkeypatch, times):
    monkeypatch.setattr(owner_reach_drill, "Drill", None)
    with pytest.raises(SystemExit):
        owner_reach_drill.main(["--send-real", *times])


@pytest.mark.asyncio
@pytest.mark.parametrize("rc", [0, 6])
async def test_one_text_then_one_call(fleet, rc):
    start, drill = fleet.clock.now, _drill(fleet)
    fleet.reply["call"] = (rc, "RESULT: x")
    assert await _run(fleet, drill) is (rc == 0)
    assert [(kind, at - start) for kind, _, at in drill.sent] == [("text", 60), ("call", 120)]
    assert all(text.startswith("DRILL") for _, text, _ in drill.sent)
    assert [r["event"] for r in fleet.ledger()] == [
        "drill_asked", "drill_would_text", "drill_texted", "drill_would_call", "drill_called"]
    assert all(r["drill"] is True for r in fleet.ledger())
    assert not (drill.dir / "gateways").exists()  # the running gateway's beat is not touched


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [0, 1])
async def test_the_off_file_stops_it_before_each_send(fleet, after):
    drill = _drill(fleet)

    async def off():
        if len(drill.sent) == after:
            (drill.dir / "OFF").touch()

    assert not await _run(fleet, drill, each=off)
    assert [kind for kind, *_ in drill.sent] == ["text"][:after]
    assert fleet.ledger()[-1]["why"] == "off switch"


@pytest.mark.asyncio
async def test_no_call_without_a_text_that_was_received(fleet):
    drill = _drill(fleet)
    fleet.reply["text"] = (5, "RESULT: SENT-UNPROVEN")
    assert not await _run(fleet, drill)
    assert [kind for kind, *_ in drill.sent] == ["text"]


@pytest.mark.asyncio
async def test_a_normal_question_is_untouched(fleet):
    """More drills than texts are allowed in a day, all while a real question is open."""
    gateway = fleet.start()
    await fleet.run(60)
    await fleet.ask()
    asked = fleet.clock.now
    for _ in range(TEXTS_A_DAY + 1):
        await _run(fleet, _drill(fleet), each=lambda: gateway.tick(""))
    while not fleet.sent:
        assert gateway.questions and fleet.clock.now < asked + TEXT_AFTER_S + 60 * 60, fleet.ledger()
        await fleet.run(TICK_S)
    assert [(kind, text) for kind, text, _ in fleet.sent] == [("text", "Ship it?")] and fleet.why() == []
