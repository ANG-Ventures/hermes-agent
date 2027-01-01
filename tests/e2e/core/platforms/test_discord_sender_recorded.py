"""The transcript row of a turn a Discord message opened names its sender by id (t_dd6ceb09).

REAL gateway + adapter + discord.py against the Discord stand-in; the row is read from the gateway's own state.db, and
what the model got from the request it was sent.
"""

from __future__ import annotations

import json
import sqlite3
import sys

import pytest

from tests.e2e.core.platforms._contract import merge
from tests.e2e.core.platforms._drv_discord import DiscordDriver
from tests.e2e.core.platforms._helpers import Director, GatewayUnderTest
from tests.fakes.fake_llm_provider import FakeLLMServer
from tests.fakes.platforms._standin import wait_until

pytestmark = [  # as test_discord_contract.py: the general suite (it has discord.py), not the OS-only jobs
    pytest.mark.spawns_gateway_lookalike,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group gateway harness"),
]


def _stored_records(gw: GatewayUnderTest) -> dict[str, dict]:
    conn = sqlite3.connect(f"file:{gw.db_path}?mode=ro", uri=True, timeout=30)
    try:
        return {mid: json.loads(meta or "{}").get("inbound_record") or {} for mid, meta in conn.execute(
            "SELECT platform_message_id, display_metadata FROM messages WHERE role = 'user' AND platform_message_id IS NOT NULL")}
    finally:
        conn.close()


def test_a_stored_turn_names_the_sender_of_the_message_that_opened_it(tmp_path):
    drv = DiscordDriver()
    drv.start()
    director = Director()
    llm = FakeLLMServer(director)
    llm.start()
    cfg = merge(drv.gateway_config(), {"streaming": {"enabled": False}})
    gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=llm.base_url, config=cfg, env=drv.gateway_env(),
                          ready=drv.connected)
    try:
        gw.start()
        sent = {"d": drv.dm("ship the docs [in:d]"), "g": drv.group("land it [in:g]", mention=True)}
        for token, message in sent.items():
            wait_until(lambda: director.requests.get(token), f"the model turn of {token}", timeout=90,
                       on_timeout=lambda: f"{drv.describe()}\n{gw.tail(4000)}")
            wait_until(lambda: message.message_id in _stored_records(gw), f"the row of {token}", timeout=30, on_timeout=gw.tail)
        records = _stored_records(gw)
        for message, text in ((sent["d"], "ship the docs [in:d]"), (sent["g"], "land it [in:g]")):
            record = records[message.message_id]
            assert (record.get("from_id"), record.get("chat_id"), record.get("message_id"), record.get("text")) == (
                drv.user_id, message.chat_id, message.message_id, text)
        assert not any("inbound_record" in json.dumps(body) or "from_id" in json.dumps(body["messages"])
                       for bodies in director.requests.values() for body in bodies)
    finally:
        gw.stop()
        llm.stop()
        drv.stop()
