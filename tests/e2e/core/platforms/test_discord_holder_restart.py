"""The Discord holder away for 5 to 60 s: nothing typed before or in the gap is lost or answered twice. REAL
gateway, holder, adapter and discord.py against the Discord stand-in.
"""

from __future__ import annotations

import threading
import time

import pytest

from tests.e2e.core.platforms._holder_rig import Held, running
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.platforms("posix"),
              pytest.mark.slow_test(240, reason="boots a real gateway and a real holder")]

@pytest.mark.parametrize("gap_s", [5, 15, 30, 60])
def test_a_holder_restart_of_any_length_loses_no_message_typed_before_or_in_the_gap(tmp_path, gap_s):
    """The sixth reader's g. The holder is away for *gap_s*. One message was taken by the gateway before it went,
    queued behind a running turn, and its own turn comes due in the gap: with the link down 30 s it ended
    ``terminal / failed`` and nobody gave it again. One is typed in the gap (Discord's history has it). Each is
    answered once, and so is the turn whose reply found no link."""
    director = Held()
    director.hold["running"] = threading.Event()
    with running(tmp_path, config={"display": {"busy_input_mode": "queue"}}, director=director) as rig:
        drv = rig.drv
        chat = drv.dm("hello [in:running]").chat_id
        wait_until(lambda: director.turns.get("running"), "the first turn at the model", timeout=60, on_timeout=rig.tail)
        drv.dm("and this [in:due]")
        wait_until(lambda: rig.log_path.read_text(errors="replace").count("Flushing text batch") >= 2,
                   "the second at the holder", timeout=30, on_timeout=rig.tail)
        wait_until(lambda: rig.status().get("held") == 0, "and taken by the gateway", timeout=30, on_timeout=rig.tail)
        assert rig.stop_holder() == 0, rig.tail()
        down_at = time.monotonic()
        drv.dm("typed in the gap [in:gap]")
        director.hold["running"].set()   # the first turn ends, the second is due: no link
        wait_until(lambda: time.monotonic() - down_at >= gap_s, f"{gap_s} s without a holder", timeout=gap_s + 30)
        rig.start_holder()
        for token in ("running", "due", "gap"):
            rig.wait_answer(chat, token)
        wait_until(lambda: rig.status().get("held") == 0, "everything taken", timeout=60, on_timeout=rig.tail)
        assert director.turns == dict.fromkeys(("running", "due", "gap"), 1), rig.tail()
        assert [rig.answers(chat, token) for token in ("running", "due", "gap")] == [1, 1, 1], rig.tail()
        assert not rig.gw.grep("Admitted turn .* failed"), rig.tail()
