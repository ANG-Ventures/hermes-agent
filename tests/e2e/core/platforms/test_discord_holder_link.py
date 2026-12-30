"""The link between the gateway's computer and the Discord holder's, cut for 10 to 120 s: nothing typed before
or in the cut is lost or answered twice. REAL gateway, holder, adapter and discord.py against the Discord
stand-in, with a TCP forward between the two in the ssh forward's place.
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

@pytest.mark.slow_test(420, reason="a link cut for up to 120 s, and a turn of 20 s")
@pytest.mark.parametrize("how", ["refused", "stalled"])
@pytest.mark.parametrize("cut_s", [10, 40, 120])
def test_a_link_between_two_computers_cut_for_any_time_loses_and_repeats_nothing(tmp_path, cut_s, how):
    """The gateway on one computer, the holder on another, a forward between them (the sheet's ssh forward: here
    a TCP forward on loopback that can be cut both ways an ssh forward fails). The link is cut for 10, 40 and 120 s
    with a turn running whose answer comes due in the cut, a message handed over and not yet run, and one typed
    in the cut. Each is answered once, by one model turn, in the order typed."""
    director = Held()
    director.hold["running"] = threading.Event()
    with running(tmp_path, director=director, forward=True, config={"display": {"busy_input_mode": "queue"}}) as r:
        drv = r.drv
        chat = drv.dm("hello [in:first]").chat_id
        r.wait_answer(chat, "first")
        drv.dm("a long one [in:running]")
        wait_until(lambda: director.turns.get("running"), "the long turn runs", timeout=60, on_timeout=r.tail)
        drv.dm("behind it [in:due]")
        wait_until(lambda: r.log_path.read_text(errors="replace").count("Flushing text batch") >= 3,
                   "the third at the holder", timeout=30, on_timeout=r.tail)
        wait_until(lambda: r.status().get("held") == 0, "and handed over", timeout=30, on_timeout=r.tail)
        r.forward.cut(how)
        cut_at = time.monotonic()
        drv.dm("in the cut [in:gap]")
        director.hold["running"].set()                         # its answer is due, and the next turn: no link
        wait_until(lambda: time.monotonic() - cut_at >= cut_s, f"{cut_s} s without the link", timeout=cut_s + 30)
        assert r.status().get("discord_ready"), "the holder lost Discord while its link to the gateway was cut\n" + r.tail()
        r.forward.restore()
        for token in ("running", "due", "gap"):
            r.wait_answer(chat, token)
        drv.dm("after [in:after]")
        r.wait_answer(chat, "after")
        r.gw.wait_idle()
        tokens = ("first", "running", "due", "gap", "after")
        assert {token: r.answers(chat, token) for token in tokens} == dict.fromkeys(tokens, 1), r.tail()
        assert director.turns == dict.fromkeys(tokens, 1), r.tail()
        shown = [one.text for one in drv.visible(chat)]
        order = [next(i for i, text in enumerate(shown) if f"reply to {token}" in text) for token in tokens]
        assert order == sorted(order), shown
        assert not [text for text in shown if "formatting failed" in text], shown
        assert drv.standin.sessions() == 1, "the gateway connected to Discord too"
