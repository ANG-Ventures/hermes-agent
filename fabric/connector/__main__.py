"""``HERMES_HOME=DIR python -m fabric.connector``: hold the Discord connection of the profile in DIR.

Exits 0 at once when DIR's config.yaml does not say ``platforms.discord.connection: holder``, or has Discord off. See
``fabric.connector.holder`` for what DIR holds, and ``gateway.relay.holder_switch`` for the settings.

Exit: 0 switched off or stopped by a signal | 1 the connection failed: start it again | 2 a bad config.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys

from gateway.config import Platform, load_gateway_config
from gateway.relay import relay_connection_auth
from gateway.relay.holder_switch import NOWHERE, discord_holder, keep_secret_private
from hermes_cli.env_loader import load_hermes_dotenv
from hermes_constants import get_hermes_home

from .holder import DiscordHolder, HolderFailed, adapter_config, open_buffer

logger = logging.getLogger("fabric.connector")


async def hold() -> int:
    from gateway.platform_registry import platform_registry

    config = load_gateway_config()
    holder, discord = discord_holder(), config.platforms.get(Platform.DISCORD)
    if holder is None or discord is None:
        if discord is not None and (discord.extra.get(NOWHERE) or (
                discord.enabled and discord.extra.get("connection", "local") != "local")):
            return 2  # load_gateway_config logged the reason
        print("platforms.discord.connection is not holder, or Discord is off: nothing to do")
        return 0
    discord.extra.setdefault("group_sessions_per_user", config.group_sessions_per_user)
    discord.extra.setdefault("thread_sessions_per_user", config.thread_sessions_per_user)
    buffer = open_buffer(get_hermes_home(), holder.bot_id)
    # The commands Discord lists are the gateway's, with its skills and plugins; this home has neither.
    os.environ["DISCORD_COMMAND_SYNC_POLICY"] = "off"
    adapter = platform_registry.create_adapter("discord", adapter_config(discord))
    if adapter is None:
        logger.error("no Discord adapter: see the lines above")
        return 2
    keep_secret_private()
    secret = relay_connection_auth()[1] or ""  # discord_holder has seen that there is one
    running = asyncio.ensure_future(DiscordHolder(adapter, holder, secret, buffer).run())
    for number in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(number, running.cancel)
    try:
        await running
    except HolderFailed as failed:
        logger.error("holder: %s", failed)
        return 1
    except asyncio.CancelledError:
        logger.info("holder: stopped")
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    with contextlib.suppress(OSError):
        load_hermes_dotenv()
    return asyncio.run(hold())


if __name__ == "__main__":
    sys.exit(main())
