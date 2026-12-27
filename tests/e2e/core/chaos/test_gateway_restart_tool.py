"""An approved ``gateway_restart`` restarts the gateway once its reply is delivered, and never loses that reply.

Real supervised ``python -m gateway.run`` with the chaos fake platform and the scripted fake provider. No admin list is
set: the direct chat's user is the one owner id of ``gateway.owner_reach.owner_ids``.
"""

from __future__ import annotations

import pytest

from tests.e2e.core.chaos._gateway_fake_platform import PLATFORM_NAME
from tests.e2e.core.chaos._gateway_harness import GatewayProc
from tests.e2e.core.chaos._helpers import new_tag
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall

OWNER = f"gateway:\n  owner_reach:\n    owner_ids:\n      {PLATFORM_NAME}: chaos-user\n"
REPLY, CAP_HIT = "the restart is filed", "SELF restart delivery barrier timed out"


def responder(record):
    messages = record.get("body", record).get("messages") or []
    last_user = max(i for i, m in enumerate(messages) if m["role"] == "user")
    if "please restart" not in str(messages[last_user]["content"]):
        return Text("resumed")
    if not any(m["role"] == "tool" for m in messages[last_user:]):
        return ToolCall("gateway_restart", {"reason": "load the new config"})
    return Text(REPLY)


@pytest.mark.slow_test(240, reason="boots a real gateway twice; the hanging send waits out the real 30 s cap")
@pytest.mark.parametrize("platform_hangs", [False, True])
def test_the_restart_waits_for_the_reply_up_to_its_cap(tmp_path, platform_hangs):
    def sent(gw, text, since=0):
        found = gw.wait_for(lambda e: e.ev == "send" and text in (e.data.get("text") or ""), 90, text, since=since)
        assert found is not None, gw.log_tail()
        return found.data["text"]

    with FakeLLMServer(responder) as srv:
        def boot():
            gw = GatewayProc(tmp_path, srv.base_url, new_tag(), extra_config=OWNER,
                             extra_env={"HERMES_SUPERVISED_CHILD": "1"})
            gw.start()
            return gw

        gw = boot()
        try:
            if platform_hangs:
                gw.send_op("hold_send", match=REPLY)
            gw.send_user("please restart")
            assert "Only the owner of this gateway can approve" in sent(gw, "Restart the gateway: load the new config")
            gw.send_user("/approve")
            assert gw.proc.wait(timeout=120) == 75, gw.log_tail()
            log = (gw.hermes_home / "logs" / "gateway.log").read_text(encoding="utf-8", errors="replace")
            assert (CAP_HIT in log) is platform_hangs
            assert any(REPLY in text for text in gw.sends_since(0)) is not platform_hangs
        finally:
            gw.stop()

        after = boot()
        try:
            sent(after, "resumed")
            recovered = [text for text in after.sends_since(0) if REPLY in text]
            assert len(recovered) == int(platform_hangs), recovered
            assert all("may be a duplicate" in text for text in recovered)
            boot_log = (after.hermes_home / "logs" / "gateway.log").read_text(encoding="utf-8", errors="replace")
            assert "Deferred SELF restart arm failed" not in boot_log
        finally:
            after.stop()
