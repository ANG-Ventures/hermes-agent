"""A background fork batch cut by a gateway restart runs again as forks of the same conversation (t_dd69a5c6).

On 2027-01-02 eight forks were cut by a planned restart, relaunched, and refused within three seconds because the
parent rebuilt from the record knew no seat; the chat had been told that no action was required. REAL gateway and
adapter; the model is a stand-in relay lane that names its seat. The restart lands inside a fork's tool call, after
that call already made a live write.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_telegram import TelegramDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall
from tests.fakes.platforms._standin import wait_until

pytestmark = [pytest.mark.spawns_gateway_lookalike,
              pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group gateway harness"),
              pytest.mark.slow_test(300, reason="boots a real gateway twice")]

SEAT = "sub-vps-16"
LANE = "claude-alr"


class _Director(Director):
    """A fork's frame is its own conversation: its first run writes and then sits in the same tool call."""

    def __init__(self, written) -> None:
        super().__init__()
        self.written = written
        self.forks: list[dict] = []   # every fork's first request

    def __call__(self, record):
        messages = record["body"]["messages"]
        frame = next((t for m in reversed(messages) if m["role"] == "user"
                      and "[BOOMERANG FORK" in (t := self._text(m))), None)
        if frame is None:
            return super().__call__(record)
        if messages[-1]["role"] == "user":
            self.forks.append({"frame": frame, "messages": messages})
            if "THIS IS ATTEMPT" not in frame:
                return ToolCall("terminal", {"command": f"echo live >> {self.written}; sleep 120"})
        return Text("FORK-DONE")


@pytest.fixture
def rig(tmp_path):
    drv, director = TelegramDriver(), _Director(tmp_path / "live-write.txt")
    drv.start()
    llm = FakeLLMServer(director)
    llm.answer_headers = {"x-pool-served-by": SEAT}
    llm.start()
    config = merge(drv.gateway_config(), {
        "model": {"provider": LANE, "base_url": llm.base_url},
        "providers": {LANE: {"base_url": llm.base_url, "api_key": "sk-fake-e2e", "api_mode": "chat_completions"}},
        "prompt_caching": {"cache_ttl": "1h"},
        "agent": {"restart_drain_timeout": 1}, "streaming": {"enabled": False}, "approvals": {"mode": "off"}})
    gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=llm.base_url, config=config,
                          env={"HERMES_ALLOW_SHADOW_CWD": "1", **drv.gateway_env()}, ready=drv.connected)
    try:
        gw.start()
        yield drv, director, gw
    finally:
        gw.stop()
        llm.stop()
        drv.stop()


def _registry(gw) -> dict:
    return json.loads((gw.hermes_home / "state" / "async-delegations.json").read_text(encoding="utf-8"))["records"]


def test_a_fork_batch_cut_inside_a_tool_call_is_forked_again_and_told_so(rig):
    drv, director, gw = rig
    drv.dm("remember the kestrel [in:first]")
    wait_until(lambda: director.turns.get("first"), "the first turn", timeout=60, on_timeout=gw.tail)
    gw.wait_idle()
    director.script("fan", ToolCall("delegate_task", {"tasks": [
        {"goal": "Do the first half of the work", "inherit_mode": "fork"},
        {"goal": "Do the second half of the work", "inherit_mode": "fork"}]}), Text("both forks are out"))
    drv.dm("fan out [in:fan]")
    wait_until(lambda: director.written.exists() and director.written.read_text() == "live\n" * 2,
               "both forks are inside their tool call", timeout=60, on_timeout=gw.tail)
    gw.wait_idle()

    gw.stop()
    gw.start()

    def record() -> dict:
        return next(iter(_registry(gw).values()))

    wait_until(lambda: record().get("terminal"), "the unit ended", timeout=90,
               on_timeout=lambda: f"{json.dumps(record(), indent=1)[:4000]}\n{gw.tail(9000)}")
    again = director.forks[2:]
    parent = [body for bodies in director.requests.values() for body in bodies]
    told = [director._text(m) for body in parent for m in body["messages"]
            if m["role"] == "user" and "ASYNC DELEGATION RESTARTED" in director._text(m)]
    assert (record()["state"], record()["attempt"]["redispatch_count"]) == ("done", 1), record()["terminal"]
    assert len(again) == 2, [f["frame"][:200] for f in again]
    for fork in again:
        sent = fork["messages"][:-2]   # before the parent's last answer and the frame: a request the parent made
        assert any("remember the kestrel" in str(m) for m in sent)
        assert any(body["messages"][:len(sent)] == sent for body in parent), sent
        assert "THIS IS ATTEMPT 2 OF THIS TASK" in fork["frame"]
        log = Path(fork["frame"].split("Its transcript is ")[1].split(",")[0])
        assert "echo live" in log.read_text(encoding="utf-8")          # names what the cut attempt was doing
    assert [r["status"] for r in record()["terminal"]["result"]["results"]] == ["completed", "completed"]
    # The notice comes alone: no "outcome unknown" result of the unit that is about to run again.
    assert told and "BATCH COMPLETE" not in told[0]
    assert "No action is required" not in told[0] and "Do not dispatch this work again now" in told[0]
