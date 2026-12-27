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
#: Only an answer the settings gave is kept: one from a read that failed says nothing about them.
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
    from gateway.config_loader import read_yaml_layers

    cfg = read_yaml_layers(home)
    return (cfg, _block(cfg, name)) if isinstance(cfg, dict) else ({}, {})


def _block(cfg: dict, name: str) -> dict:
    from gateway.config import Platform
    from gateway.config_loader import bridge_platform_shared_keys, merge_platform_sections

    gateway: Any = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
    platforms = merge_platform_sections(cfg, gateway, {})
    bridge_platform_shared_keys(cfg, gateway.get("platforms"), {}, platforms, [Platform(name)])
    block = platforms.get(name)
    return block if isinstance(block, dict) else {}


def discord_holder(*, log: bool = False) -> Optional[Holder]:
    """The holder this gateway's Discord goes through, or None for a connection of its own. *log* says why a switch
    that is on has no effect, once for each state of the settings.

    The answer is read again when what it is read from changes: the home, its config.yaml or the managed one, the
    process environment (the relay variables, and any ``${VAR}`` the YAML names), the secret scope in force (inside
    one a ``${VAR}`` takes the scope's value), or whether a routed profile asks.

    A config.yaml that cannot be read just now (too many open files, half a write) changes nothing: the same asker
    keeps the last answer the settings gave, so a gateway behind a holder does not open a second connection for
    the same bot, and the next call reads again. With no such answer yet (the first read of a process) it is None,
    as for a config.yaml the gateway loader itself drops: the loader then enables no relay either, and a bot with
    no connection at all would be deaf."""
    from agent.secret_scope import current_secret_scope, override_names_routed_home
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    scope = current_secret_scope()
    asker = (frozenset(scope.items()) if scope is not None else None, override_names_routed_home())
    try:
        read_from: Optional[tuple] = (_yaml_version(home), frozenset(os.environ.items()), *asker)
    except (KeyError, RuntimeError):
        # Another thread took a variable out while the environment was copied, here or in the config backend's
        # first use: this ask is answered from the settings, without the kept answer.
        read_from = None
    known = _answers.get(str(home))
    if read_from is None or known is None or known[0] != read_from:
        holder, why_not, was_read = _read_holder(home)
        if not was_read:
            return known[1] if known is not None and known[0][2:] == asker else None
        known = (read_from, holder, why_not)
        if read_from is not None:
            _answers[str(home)] = known
    if log and known[2]:
        try:
            why_not = known[2].pop()
        except IndexError:  # another thread logged it between the two lines
            return known[1]
        logger.error("platforms.discord.connection has no effect, this gateway connects to Discord itself: %s",
                     why_not)
    return known[1]


def _yaml_version(home: Any) -> tuple:
    """Change signature of the YAML ``read_yaml_layers(home)`` reads. ``gate_config_version`` is the same thing, in a
    package that costs a script half a second to import."""
    from hermes_cli.config_backend import config_cache_version_or_none, config_version_or_none, get_config_backend
    from hermes_cli.managed_scope import get_managed_dir

    managed = get_managed_dir() if get_config_backend().honors_managed_config() else None
    return (config_cache_version_or_none(home / "config.yaml"),
            config_version_or_none(managed / "config.yaml") if managed is not None else None)


def _read_holder(home: Any) -> tuple[Optional[Holder], list[str], bool]:
    """``(holder, why not, was read)`` from *home*'s settings as they are now; *was read* is False when
    config.yaml could not be read or processed, and the answer is then the one for no config.yaml."""
    from gateway.config import PlatformConfig
    from gateway.config_loader import with_yaml_fallback

    def read() -> tuple[dict, Optional[PlatformConfig]]:
        cfg, block = platform_blocks(home, "discord")
        return cfg, PlatformConfig.from_dict(block)

    def unread() -> tuple[dict, Optional[PlatformConfig]]:
        return {}, None

    cfg, config = with_yaml_fallback(home, read, unread)
    if config is None:
        return None, [], False
    if "connection" not in config.extra or (config.extra.get("_enabled_explicit") and not config.enabled):
        return None, [], True
    try:
        holder = parse_holder(config.extra)
        if holder is None:
            return None, [], True
        gateway: Any = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
        # The relay's settings from the same read as Discord's: a second read that fails (too many open files)
        # reads as "no relay settings", and the holder a ``platforms.relay.enabled: false`` forbids would be kept.
        relay = PlatformConfig.from_dict(_block(cfg, "relay"))
        if os.environ.get("GATEWAY_RELAY_URL", "").strip() or gateway.get("relay_url") or relay.extra.get("relay_url"):
            raise ValueError("a relay URL is set, and a gateway has one relay link")
        if relay.extra.get("_enabled_explicit") and not relay.enabled:
            raise ValueError("platforms.relay.enabled is false")
        if not (os.environ.get("GATEWAY_RELAY_SECRET", "").strip() or gateway.get("relay_secret")):
            raise ValueError("GATEWAY_RELAY_SECRET is not set")
        from agent.secret_scope import override_names_routed_home
        if override_names_routed_home():
            raise ValueError("only the profile the gateway was started for can use a holder")
        return holder, [], True
    except ValueError as exc:
        return None, [str(exc)], True


def connects_elsewhere(config: Any) -> bool:
    """Whether *config* (Discord's ``PlatformConfig``) is off only because a holder has the connection. The setting
    alone does not say so: a holder that was refused leaves Discord to the relay in use."""
    return getattr(config, "disabled_by_relay", False) and config.extra.get(THROUGH_HOLDER) is True


def send_only(config: Any) -> Any:
    """*config*, enabled, for a send that needs the bot's token and no connection (a script, a cron job, the
    ``send_message`` tool); None unless a holder has the connection and the token is here."""
    return replace(config, enabled=True) if connects_elsewhere(config) and config.token else None
