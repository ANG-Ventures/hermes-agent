"""Who may talk to a bot behind a Discord holder is what the GATEWAY's home says (the third reader's finding 1). REAL
gateway and holder, each with a home of its own, and the real ``hermes pairing`` command.
"""

from __future__ import annotations

import json
import time

import pytest

from tests.e2e.core.platforms._holder_rig import running
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.platforms("posix"),
              pytest.mark.slow_test(240, reason="boots a real gateway and a real holder")]


def test_a_person_approved_on_the_gateway_is_heard_and_one_removed_there_is_not(tmp_path):
    with running(tmp_path) as rig:
        drv, other = rig.drv, rig.drv.other_user_id
        chat = drv.dm("hello [in:owner]").chat_id
        rig.wait_answer(chat, "owner")
        theirs = drv.dm("me too? [in:before]", user_id=other).chat_id

        approved = next(tmp_path.glob("gateway/**/.hermes")) / "platforms" / "pairing" / "discord-approved.json"
        approved.parent.mkdir(parents=True, exist_ok=True)
        approved.write_text(json.dumps({other: {"user_name": "other", "approved_at": time.time()}}))
        wait_until(lambda: "1 paired" in rig.log_path.read_text(errors="replace"), "the holder is told", timeout=30,
                   on_timeout=rig.tail)
        drv.dm("and now? [in:approved]", user_id=other)
        rig.wait_answer(theirs, "approved")

        revoked = rig.gw.run_cli("pairing", "revoke", "discord", other)
        assert revoked.returncode == 0, revoked.stdout + revoked.stderr
        drv.dm("still here [in:revoked]", user_id=other)       # at once: whether or not the holder was told
        drv.dm("after it [in:last]")
        rig.wait_answer(chat, "last")
        rig.gw.wait_idle()
        assert rig.director.turns == dict.fromkeys(("owner", "approved", "last"), 1), rig.tail()
