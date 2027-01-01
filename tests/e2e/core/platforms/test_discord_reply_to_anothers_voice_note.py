"""``hermes sessions message-id`` never finds the owner's Discord message by words another person spoke (t_ae5e5e2d).

A reply's turn also holds the files of the message it replies to, so its row has the transcript of that person's voice
note. REAL gateway + adapter + discord.py against the Discord stand-in, with a command as the speech-to-text provider;
the lookup is the real command on the gateway's own state.db.
"""

from __future__ import annotations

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
    pytest.mark.slow_test(240, reason="boots a real gateway and runs five real lookup commands: 48 s on a loaded ci-box"),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group gateway harness"),
]


def _rows(gw: GatewayUnderTest) -> dict[str, tuple[str, str]]:
    """Platform message id -> (session id, content) of each stored user message."""
    conn = sqlite3.connect(f"file:{gw.db_path}?mode=ro", uri=True, timeout=30)
    try:
        return {mid: (sid, content) for mid, sid, content in conn.execute(
            "SELECT platform_message_id, session_id, content FROM messages WHERE role = 'user' AND platform_message_id IS NOT NULL")}
    finally:
        conn.close()


def test_the_words_of_a_voice_note_he_replied_to_are_not_the_owners(tmp_path):
    drv = DiscordDriver()
    drv.start()
    director = Director()
    llm = FakeLLMServer(director)
    llm.start()
    owner, bob, st = drv.user_id, drv.stream_users[0], drv.standin
    cfg = merge(drv.gateway_config(), {
        "streaming": {"enabled": False}, "gateway": {"owner_reach": {"owner_ids": {"discord": [owner]}}},
        "stt": {"enabled": True, "provider": "fake", "providers": {  # the clip's bytes after its magic are its words
            "fake": {"type": "command", "command": "tail -c +5 {input_path}"}}}})
    gw = GatewayUnderTest(tmp_path / "rig", llm_base_url=llm.base_url, config=cfg, env=drv.gateway_env(),
                          ready=drv.connected)

    def voice(words: str) -> dict:
        return {**st.attachment("voice-message.ogg", b"OggS" + words.encode(), "audio/ogg"), "duration_secs": 2.0, "waveform": "AAAA"}

    def post(text: str, *files: dict, to: dict | None = None) -> str:
        message = st.inbound_message(drv.group_chat_id, owner, f"<@{drv.bot_id}> {text}", mentions=[drv.bot_id],
                                     attachments=list(files), dispatch=False)
        if to:
            message.update(type=19, referenced_message=to, message_reference={
                "message_id": to["id"], "channel_id": to["channel_id"], "guild_id": message.get("guild_id")})
        st.dispatch("MESSAGE_CREATE", message)
        wait_until(lambda: message["id"] in _rows(gw), f"the row of {text!r}", timeout=90,
                   on_timeout=lambda: f"{drv.describe()}\n{gw.tail(4000)}")
        gw.wait_idle()
        return message["id"]

    def find(words: str, message_id: str) -> tuple[int, str]:
        gw._env["HERMES_SESSION_ID"] = _rows(gw)[message_id][0]
        done = gw.run_cli("sessions", "message-id", words)
        return done.returncode, done.stdout.strip()

    try:
        gw.start()
        bobs = st.inbound_message(drv.group_chat_id, bob, "", attachments=[voice("purple launch plan")], dispatch=False)
        typed = post("say that again please", to=bobs)
        assert find("purple launch plan", typed) == (1, "")   # before a second row holds them: two matches give no id either
        spoken = post("", voice("green rollout notes"), to=bobs)
        captioned = post("my caption here", voice("orange budget talk"))
        assert all("purple launch plan" in _rows(gw)[mid][1] for mid in (typed, spoken)), "the model still gets Bob's words"
        for words, message_id in (("say that again", typed), ("green rollout", spoken), ("my caption", captioned),
                                  ("orange budget", captioned)):
            assert find(words, message_id) == (0, message_id), words
    finally:
        gw.stop()
        llm.stop()
        drv.stop()
