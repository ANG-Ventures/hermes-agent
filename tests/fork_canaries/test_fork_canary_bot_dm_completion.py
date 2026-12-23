"""Fork canary, registry row 149: a bot DM starts its runner, and the reply comes back to the bot that sent it.

``tools/bot_mode_dm.py`` launches the delivery with ``_completion_required=True``: the teammate's reply exists only
in the runner's completion turn, and ``display.background_process_agent_notify`` (fork default ``off``) drops every
completion turn that is not required. The flag crosses ``terminal_tool`` into
``terminal_tool_background.spawn_background_process``. The parity merge of 2026-10-03 (2d966948b0) kept it at the
call and lost it in the callee: the TypeError came back as "Delivery to X failed to start", and no DM that had to
start a runner was sent for eleven weeks.

The DM goes to a teammate on a peer machine: since upstream v0.23.0 that is the DM whose runner starts a CLI (a local
teammate is reached through its running gateway only, and the runner then waits for the answer; same spawn call).
Everything between ``message_agent`` and the sender's chat is real, the runner process included. Stand-ins: the
``hermes peer dm`` CLI (a script that keeps what it was given and answers), the model call and the platform wire
(``GatewayBoot``), and the watcher's 5 s poll interval.
"""

import asyncio
import json
import sys
import tempfile
from types import SimpleNamespace

import pytest

from gateway.session_context import clear_session_vars, set_session_vars
from tests.fixtures.storage_seed import seed_session
from tests.fork_canaries._gateway_turn_rig import CHAT, GatewayBoot

_KEY = f"agent:main:telegram:dm:{CHAT}"


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a shebang script")
@pytest.mark.asyncio
async def test_a_bot_dm_is_sent_and_its_reply_reaches_the_sender(monkeypatch, tmp_path):
    """RED-PROVABLE: drop ``completion_required`` from ``spawn_background_process`` (the DM is not sent), or the line
    that puts it on the process session (sent, but the reply never arrives)."""
    from tools import terminal_tool as tt
    from tools.message_agent_tool import message_agent_tool
    from bots import roster_probe as bot_mode_probe
    from bots import relay as bot_relay
    from terminal_backends import process_registry as pr

    home = tmp_path / ".hermes"
    local = home / "profiles" / "writer"  # a bot roster makes the install Bot-Mode-managed
    local.mkdir(parents=True)
    (home / "config.yaml").write_text("bot_peers:\n  spark:\n    url: http://spark.lan:8377\n", encoding="utf-8")
    (local / "profile.yaml").write_text("description: teammate\nui_meta:\n  hermes-bots:\n    shape: cloud\n",
                                           encoding="utf-8")
    inbox = tmp_path / "inbox.txt"
    cli = tmp_path / "hermes"
    cli.write_text(f"#!{sys.executable}\nimport pathlib, sys\n"
                   "assert sys.argv[-3:] == ['peer', 'dm', 'spark/researcher'], sys.argv\n"
                   f"pathlib.Path({str(inbox)!r}).write_bytes(sys.stdin.buffer.read())\n"
                   "print('REPLY_7A91')\n", encoding="utf-8")
    cli.chmod(0o755)

    boot = GatewayBoot(monkeypatch, home)
    assert boot.runner._load_background_agent_notify_mode() == "off", "the mode that drops an unmarked completion"
    monkeypatch.setenv("TERMINAL_ENV", "local")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(bot_relay, "_hermes_cli", lambda: str(cli))
    monkeypatch.setattr(tt, "_active_environments", {})
    registry = pr.ProcessRegistry()
    monkeypatch.setattr(pr, "process_registry", registry)
    monkeypatch.setattr(pr, "CHECKPOINT_PATH", tmp_path / "processes.json")
    boot.runner._gateway_loop = asyncio.get_running_loop()
    watch = boot.runner._run_process_watcher
    watched = []

    async def watch_fast(watcher):
        try:
            await watch({**watcher, "check_interval": 0.05})
        finally:
            watched.append(watcher["session_id"])

    monkeypatch.setattr(boot.runner, "_run_process_watcher", watch_fast)
    store = boot.runner.persistence
    seed_session(store, "sess-1", "telegram", title="Bot Chat")
    agent = SimpleNamespace(session_id="sess-1", persistence=store, _session_db=store)

    bot_mode_probe._reset_cache_for_tests()
    tokens = set_session_vars(platform="telegram", chat_id=CHAT, user_id="u1", session_key=_KEY)
    try:
        ack = json.loads(await asyncio.to_thread(
            message_agent_tool, target="spark/researcher", message="status please", agent=agent))
        assert ack.get("status") == "queued", f"the DM was not sent: {ack}"
        assert ack["reply_delivery"] == "notification"
        async with asyncio.timeout(60):
            while not watched:
                await asyncio.sleep(0.05)
        assert "status please" in inbox.read_text(encoding="utf-8"), "the runner never handed the message over"
        async with asyncio.timeout(10):
            while pending := [t for t in boot.adapter._session_tasks.values() if not t.done()]:
                await asyncio.gather(*pending, return_exceptions=True)
        assert len(boot.turns) == 1 and "REPLY_7A91" in boot.turns[0], \
            f"the teammate's reply never came back to the sender: {boot.turns}"
    finally:
        clear_session_vars(tokens)
        registry.kill_all(source="test")
        bot_mode_probe._reset_cache_for_tests()
