"""Who may talk to a bot behind a Discord holder: this gateway's settings say, on both computers.

The holder admits what Discord sends, and had only its own home's copy of the lists to go by: a person approved here
(``hermes pairing approve``) was dropped there with no word, and one removed here could go on commanding the bot, since
the gateway trusts what comes over the link. Now the gateway gives the holder its lists in an ``access`` frame, at each
link and within ``CHECK_S`` of a change, and the holder goes by them (it keeps them for its next start). And the
gateway checks each event itself as it comes (:func:`refuses`), so a removal counts at once, also for a message that
waited at the holder.

The rules are the Discord adapter's own (``_is_allowed_user``): a paired person; else the lists; with no list at all,
everyone when the settings say so, or a channel the settings name. What only the holder can see, the person's roles,
the account name a list entry names and the channel's name, comes with the event (``admitted_by``), and counts only
while the lists here still have it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

logger = logging.getLogger("gateway.relay")

#: How often the lists are looked at for a change the holder has not been told of.
CHECK_S = 2.0
_NOTE_HOLDER_S = 5.0  # and how often the holder is asked for a sign of life, and that one is written down
_TRUE = frozenset({"true", "1", "yes"})
#: ``<@123>``, ``<@!123>`` and ``user:123`` in a list are that id, as for the adapter.
_PASTED = re.compile(r"^(?:<@!?|user:)([^>]*)>?$", re.IGNORECASE)


@dataclass(frozen=True)
class Access:
    users: tuple[str, ...] = ()  # the allow list's entries: user ids, account names, "*"
    roles: tuple[str, ...] = ()
    paired: tuple[str, ...] = ()
    everyone: bool = False  # counts only when neither list has an entry, as in the adapter
    channels: tuple[str, ...] = ()  # the allowed channels, by id or name; the same
    bots: bool = False

    def frame(self) -> dict[str, Any]:
        return {"type": "access", **{name: value for name, value in asdict(self).items() if name in _TOLD}}

    def admits(self, source: Any, by: Mapping[str, Any]) -> bool:
        """Whether the sender of *source* may talk. *by* is the holder's ``admitted_by`` of the event."""
        if by.get("bot") is True:
            return self.bots
        user_id = str(source.user_id or "")
        if not user_id:
            return False
        if user_id in self.paired:
            return True
        if self.users or self.roles:
            names = {user_id, *_words(by.get("names"))}
            return bool("*" in self.users or names & set(self.users) or set(_words(by.get("roles"))) & set(self.roles))
        here = {source.chat_id, source.thread_id, source.parent_chat_id, *_words(by.get("channels"))}
        return self.everyone or (source.chat_type != "dm" and ("*" in self.channels or bool(here & set(self.channels))))


_TOLD = ("users", "roles", "paired", "everyone")  # the rest is asked of the event here


def _words(value: Any) -> list[str]:
    return [str(one) for one in value] if isinstance(value, (list, tuple)) else []


class AccessNotRead(RuntimeError):
    """The settings cannot be read, and never were: nobody can say who may talk."""


class AccessReader:
    """Blocking. Reads :class:`Access` of a gateway's *home* again only when a file it comes from changed."""

    def __init__(self, home: Path) -> None:
        self._home, self._read_from, self._access = home, None, None
        self._in_file: set[str] = set()  # names the .env files have set: gone from there, the process still has them

    def read(self) -> Access:
        """The lists as the files have them now. A read that fails gives the last that worked, and says so."""
        from gateway.pairing import shared_pairing_store
        from gateway.platforms._shared import gate_config_version

        try:
            config = gate_config_version(self._home)
            with contextlib.suppress(FileNotFoundError), open(self._home / ".env", "rb"):
                pass  # one that cannot be opened reads as empty below: as if every list had been taken away
            files = [_signature(self._home / ".env"), _signature(shared_pairing_store()._approved_path("discord"))]
            read_from = (config, *files, _managed_env_signature(), frozenset(os.environ.items()))
            if self._access is None or read_from != self._read_from:
                self._access, self._read_from = self._from_files(), read_from
        except Exception as failed:  # health: allow BLE001 -- whatever cannot be read, the last answer stands
            if self._access is None:
                raise AccessNotRead(f"who may talk to the bot is not known: {failed!r}") from failed
            logger.error("relay: who may talk to the bot could not be read again, the last lists stand: %r", failed)
        return self._access

    def _from_files(self) -> Access:
        from gateway.authz_mixin import _coerce_allow_set
        from gateway.config import Platform, load_gateway_config
        from gateway.pairing import shared_pairing_store
        from hermes_cli.env_loader import resolve_home_dotenv

        discord = load_gateway_config(strict=True).platforms.get(Platform.DISCORD)
        extra: Mapping[str, Any] = discord.extra if discord is not None else {}
        in_file = resolve_home_dotenv(self._home)
        self._in_file |= set(in_file)

        def setting(name: str, key: str = "") -> Any:
            value = in_file.get(name) if name in self._in_file else os.environ.get(name)
            return value.strip() if value and value.strip() else extra.get(key) if key else None

        def entries(value: Any) -> tuple[str, ...]:
            return tuple(sorted(_coerce_allow_set(value)))

        def is_on(name: str, key: str = "") -> bool:
            return str(setting(name, key) or "").strip().lower() in _TRUE
        users = setting("DISCORD_ALLOWED_USERS", "allow_from")
        allowed = {_PASTED.sub(r"\1", one).lower() for one in entries(
            users if users is not None else extra.get("allowed_users"))} - {""}
        roles = tuple(one for one in entries(setting("DISCORD_ALLOWED_ROLES", "allowed_roles")) if one.isdigit())
        everyone = is_on("DISCORD_ALLOW_ALL_USERS", "allow_all_users")
        if not everyone and not allowed and not roles and is_on("GATEWAY_ALLOW_ALL_USERS"):
            # Without a holder the adapter lets everyone in by this, and the gateway's own list then decides.
            allowed = {one.lower() for one in entries(setting("GATEWAY_ALLOWED_USERS"))}
            everyone = not allowed
        return Access(
            users=tuple(sorted(allowed)), roles=roles, everyone=everyone,
            paired=tuple(sorted(str(one["user_id"]) for one in shared_pairing_store().list_approved("discord"))),
            channels=entries(setting("DISCORD_ALLOWED_CHANNELS", "allowed_channels")),
            bots=str(setting("DISCORD_ALLOW_BOTS", "allow_bots") or "none").strip().lower() in {"mentions", "all"})


def _signature(path: Path) -> Optional[tuple]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def _managed_env_signature() -> Optional[tuple]:
    from hermes_cli.managed_scope import get_managed_dir

    managed = get_managed_dir()
    return _signature(managed / ".env") if managed is not None else None


def reader() -> AccessReader:
    """For this gateway process's own home, whichever profile's scope asks."""
    from hermes_constants import get_routing_process_hermes_home

    home = Path(get_routing_process_hermes_home())
    if _reader.get("for") != home:
        _reader.update({"for": home, "reader": AccessReader(home)})
    return _reader["reader"]


_reader: dict[str, Any] = {}


async def keep_told(transport: Any) -> None:
    """Until cancelled: give the holder of *transport* the lists on each link, and when they change."""
    from gateway.relay.holder_peer import note_holder

    told: Optional[tuple] = None
    noted = float("-inf")
    while True:
        if transport.link_proven() and transport.is_platform_ready("discord"):
            try:
                access = await asyncio.to_thread(reader().read)
                link, about = transport._ws, transport.holder_about
                if (link, access) != told:
                    await transport.send_access(access.frame())
                    told = link, access
                if time.monotonic() - noted >= _NOTE_HOLDER_S:
                    # A link that went dark still looks up here, and its holder may have a successor by now: what is
                    # written down is when the holder was last asked and answered.
                    asked = time.time()
                    await asyncio.wait_for(await link.ping(), _NOTE_HOLDER_S)
                    await asyncio.to_thread(note_holder, about, asked)
                    noted = time.monotonic()
            except Exception as failed:  # health: allow BLE001 -- asked again in a moment; each event is checked here
                logger.warning("relay: the holder was not told who may talk, or did not answer: %r", failed)
            await asyncio.sleep(CHECK_S)
        else:
            await transport.wait_platform_ready("discord", CHECK_S)
            if not transport.is_platform_ready("discord"):
                await asyncio.sleep(0.1)  # a transport that will have no link answers at once


def refuses(event: Any) -> bool:
    """Blocking. Whether the sender of *event*, which a holder gave, may not talk to the bot as the settings are now."""
    source = event.source
    if reader().read().admits(source, getattr(event, "_relay_admitted_by", None) or {}):
        return False
    logger.warning("relay: message %s in chat %s is dropped: user %s may not talk to this bot (any more)",
                   event.message_id, source.chat_id, source.user_id)
    return True
