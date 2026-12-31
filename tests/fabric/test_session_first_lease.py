"""A chat's first lease (card t_ef736044): what the gateway asks a coordinator that has no row of the chat, and
what the chat reads while the coordinator says no."""

import asyncio

import pytest

from gateway import host_pin
from tests.fabric.test_session_host import Rig
from tests.waiting import async_wait_until


def test_a_chat_that_was_never_placed_gets_its_first_lease(tmp_path, monkeypatch):
    """Card t_ef736044: the coordinator that holds the allocator role grants a chat it has no row of only with the
    holder's word that it has heard no computer on it, and the gateway sent a quiet time only of a holder it knew.
    A new chat has none, so its first lease was refused at every ask, for ever. The word is sent once the
    coordinator said that it has no row; an ask the coordinator answers by naming a holder is as before."""
    async def run():
        rig = Rig(tmp_path, monkeypatch)
        rig.computer("host-b")
        assert (await rig.turn("host-b"))["final_response"] == "ok"
        first, again = rig.coord.asked
        assert "holder_quiet_s" not in first and again["holder_quiet_s"] >= 45 and rig.coord.row["epoch"] == 1
    asyncio.run(run())


def test_a_refused_first_lease_is_said_at_once_with_the_coordinators_reason(tmp_path, monkeypatch):
    """Card t_ef736044: the chat read nothing for the whole wait, then that its computer "is not answering"; the
    computer had not been asked. A gateway that started under 45 s ago has no word to give yet: the chat reads
    the coordinator's reason when it is first refused, the turn ends on that reason, and after the 45 s the same
    chat is placed."""
    async def run():
        rig, lines = Rig(tmp_path, monkeypatch), []
        rig.computer("host-b")
        rig.restarted(rig.hosts)                                    # the gateway started just now

        async def show(line):
            lines.append(line)
        with pytest.raises(host_pin.PinnedHostUnavailable) as refused:
            await rig.message("host-b", show=show)
        await async_wait_until(lambda: lines)
        assert rig.coord.asked[-1]["holder_quiet_s"] == 0 and rig.coord.row is None
        for said in (lines[0], str(refused.value)):
            assert "coordinator" in said and "no lease row" in said and "not answering" not in said
        assert len(lines) == 1 and "Nothing ran" in str(refused.value) and not rig.conns["host-b"].sent
        rig.now[0] += 45
        assert (await rig.turn("host-b"))["final_response"] == "ok"
    asyncio.run(run())
