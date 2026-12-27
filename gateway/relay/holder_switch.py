"""``platforms.discord.connection``: who holds this bot's Discord connection.

``local`` (the default): this gateway, as ever. ``holder``: a holder process on another computer
(``python -m fabric.connector``); this gateway dials it over the relay and opens no Discord connection of its own::

    platforms:
      discord:
        connection: holder
        holder:
          url: http://127.0.0.1:18840   # this gateway's end of an ssh forward to the holder, which speaks no TLS
          bot_id: "1234"                # the bot's Discord user id
          gateway_id: aegis             # this gateway's name at the holder

The secret both sides share is ``GATEWAY_RELAY_SECRET`` in ``.env``. The ``holder`` block and the secret do nothing
while ``connection`` is not ``holder``. A switch that cannot work (a value missing, another relay in use) is logged
as an error and the connection stays local: a mistyped key must not leave the bot deaf.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, replace
from typing import Any, Mapping, Optional

from hermes_cli.urllib_security import require_tls_or_loopback

logger = logging.getLogger("gateway.relay")

#: Set by the loader in Discord's ``extra`` when a holder is in effect.
THROUGH_HOLDER = "_through_holder"
#: Per home: what :func:`discord_holder` answered, the reason it gave when the switch has no effect (``[]`` once
#: logged), and what that was read from. One send asks several times, and an answer costs three reads of config.yaml.
_answers: dict[str, tuple[Any, Optional["Holder"], list[str]]] = {}


@dataclass(frozen=True)
class Holder:
    url: str
    bot_id: str
    gateway_id: str


def parse_holder(discord: Mapping[str, Any]) -> Optional[Holder]:
    """The holder *discord* (the platform's settings) names; None for ``local``. ValueError says what is wrong."""
    connection = discord.get("connection", "local")
    if connection == "local":
        return None
    if connection != "holder":
        raise ValueError(f"connection must be local or holder, not {connection!r}")
    block = discord.get("holder")
    block = block if isinstance(block, dict) else {}
    missing = [name for name in ("url", "bot_id", "gateway_id") if not str(block.get(name) or "").strip()]
    if missing:
        raise ValueError("holder: " + ", ".join(missing) + " not set")
    if not re.fullmatch("[0-9]+", str(block["bot_id"]).strip()):
        raise ValueError(f"holder.bot_id must be the bot's Discord user id, a number, not {block['bot_id']!r}")
    require_tls_or_loopback(str(block["url"]))
    return Holder(str(block["url"]).strip().rstrip("/"), str(block["bot_id"]).strip(), str(block["gateway_id"]).strip())


def platform_blocks(home: Any, name: str) -> tuple[dict, dict]:
    """``(config, block)``: *home*'s YAML (user or managed) and the merged settings of platform *name* in it, by the
    gateway loader's own steps minus its env and plugin side effects."""
    from gateway.config import Platform
    from gateway.config_loader import bridge_platform_shared_keys, merge_platform_sections, read_yaml_layers

    cfg = read_yaml_layers(home)
    if not isinstance(cfg, dict):
        return {}, {}
    gateway: Any = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
    platforms = merge_platform_sections(cfg, gateway, {})
    bridge_platform_shared_keys(cfg, gateway.get("platforms"), {}, platforms, [Platform(name)])
    block = platforms.get(name)
    return cfg, block if isinstance(block, dict) else {}


def discord_holder(*, log: bool = False) -> Optional[Holder]:
    """The holder this gateway's Discord goes through, or None for a connection of its own. *log* says why a switch
    that is on has no effect, once for each state of the settings.

    The answer is read again when what it is read from changes: the home, its config.yaml or the managed one, the
    process environment (the relay variables, and any ``${VAR}`` the YAML names), the secret scope in force (inside
    one a ``${VAR}`` takes the scope's value), or whether a routed profile asks."""
    from agent.secret_scope import current_secret_scope, override_names_routed_home
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    scope = current_secret_scope()
    read_from = (_yaml_version(home), frozenset(os.environ.items()),
                 frozenset(scope.items()) if scope is not None else None, override_names_routed_home())
    known = _answers.get(str(home))
    if known is None or known[0] != read_from:
        known = _answers[str(home)] = (read_from, *_read_holder(home))
    if log and known[2]:
        logger.error("platforms.discord.connection has no effect, this gateway connects to Discord itself: %s",
                     known[2].pop())
    return known[1]


def _yaml_version(home: Any) -> tuple:
    """Change signature of the YAML ``read_yaml_layers(home)`` reads. ``gate_config_version`` is the same thing, in a
    package that costs a script half a second to import."""
    from hermes_cli.config_backend import config_cache_version_or_none, config_version_or_none, get_config_backend
    from hermes_cli.managed_scope import get_managed_dir

    managed = get_managed_dir() if get_config_backend().honors_managed_config() else None
    return (config_cache_version_or_none(home / "config.yaml"),
            config_version_or_none(managed / "config.yaml") if managed is not None else None)


def _read_holder(home: Any) -> tuple[Optional[Holder], list[str]]:
    """``(holder, why not)`` from *home*'s settings as they are now."""
    from gateway.config import PlatformConfig
    from gateway.config_loader import with_yaml_fallback
    from gateway.relay import relay_explicitly_disabled

    def read() -> tuple[dict, PlatformConfig]:
        cfg, block = platform_blocks(home, "discord")
        return cfg, PlatformConfig.from_dict(block)

    cfg, config = with_yaml_fallback(home, read, lambda: ({}, PlatformConfig()))
    if "connection" not in config.extra or (config.extra.get("_enabled_explicit") and not config.enabled):
        return None, []
    try:
        holder = parse_holder(config.extra)
        if holder is None:
            return None, []
        gateway: Any = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
        relay = PlatformConfig.from_dict(platform_blocks(home, "relay")[1])
        if os.environ.get("GATEWAY_RELAY_URL", "").strip() or gateway.get("relay_url") or relay.extra.get("relay_url"):
            raise ValueError("a relay URL is set, and a gateway has one relay link")
        if relay_explicitly_disabled():
            raise ValueError("platforms.relay.enabled is false")
        if not (os.environ.get("GATEWAY_RELAY_SECRET", "").strip() or gateway.get("relay_secret")):
            raise ValueError("GATEWAY_RELAY_SECRET is not set")
        from agent.secret_scope import override_names_routed_home
        if override_names_routed_home():
            raise ValueError("only the profile the gateway was started for can use a holder")
        return holder, []
    except ValueError as exc:
        return None, [str(exc)]


def connects_elsewhere(config: Any) -> bool:
    """Whether *config* (Discord's ``PlatformConfig``) is off only because a holder has the connection. The setting
    alone does not say so: a holder that was refused leaves Discord to the relay in use."""
    return getattr(config, "disabled_by_relay", False) and config.extra.get(THROUGH_HOLDER) is True


def send_only(config: Any) -> Any:
    """*config*, enabled, for a send that needs the bot's token and no connection (a script, a cron job, the
    ``send_message`` tool); None unless a holder has the connection and the token is here."""
    return replace(config, enabled=True) if connects_elsewhere(config) and config.token else None
