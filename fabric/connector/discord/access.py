"""Who may talk to the bot, as its gateway says (``gateway.relay.holder_access``).

The holder's own home has a copy of the lists, and only its copy counted: a person approved on the gateway was dropped
here with no word. Once the gateway has said who may talk, the adapter goes by that, here and after a restart of the
holder; until it first has, by the copy. Everything else the adapter checks (channels, mentions, bots) stays its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Mapping, Optional

from fabric.connector.buffer import Buffer
from gateway.platforms.event import MessageEvent

logger = logging.getLogger(__name__)

_NOTE = "access"


class GatewayAccess:
    """Puts the gateway's lists in the place of *adapter*'s own."""

    def __init__(self, adapter: Any, buffer: Buffer) -> None:
        self._adapter, self._buffer = adapter, buffer
        self._word: Optional[Mapping[str, Any]] = None
        self._resolving: Optional[asyncio.Future[None]] = None
        self._own = {name: getattr(adapter, name) for name in (
            "_get_allowed_users", "_get_allowed_roles", "_is_pairing_approved_user", "_discord_allow_all_users",
            "_gateway_allow_all_users")}
        adapter._get_allowed_users = self._users
        adapter._get_allowed_roles = self._roles
        adapter._is_pairing_approved_user = self._is_paired
        self._is_allowed, adapter._is_allowed_user = adapter._is_allowed_user, self._is_allowed_user
        adapter._discord_allow_all_users = self._everyone
        adapter._gateway_allow_all_users = lambda: self._own["_gateway_allow_all_users"]() if self._word is None else False
        if (kept := buffer.noted(_NOTE)) is not None:
            self._word = json.loads(kept)

    async def told(self, _link: Any, frame: Mapping[str, Any]) -> None:
        """The gateway's ``access`` frame."""
        word: dict[str, Any] = {name: [str(one) for one in frame[name]] for name in ("users", "roles", "paired")}
        word["everyone"] = frame["everyone"] is True
        if word == self._word:
            return
        self._word = word
        self._buffer.note(_NOTE, json.dumps(word))
        logger.info("holder: the gateway says who may talk: %d in the user list, %d roles, %d paired%s",
                    len(word["users"]), len(word["roles"]), len(word["paired"]), ", everyone" if word["everyone"] else "")
        adapter = self._adapter
        adapter._allowed_user_ids, adapter._allowed_role_ids = self._users(), self._roles()
        if any(not one.isdigit() and one != "*" for one in adapter._allowed_user_ids) and adapter._client is not None:
            # An account name: only Discord knows whose it is. Beside the link, whose reader this runs on.
            self._resolving = asyncio.ensure_future(adapter._resolve_allowed_usernames())

    def _is_allowed_user(self, user_id: str, author: Any = None, **where: Any) -> bool:
        """The adapter's check. A listed account name is matched here with the sender's own: Discord lists a guild's
        members only to a connection begun with that intent, so a name put on the list later was never looked up. The
        account name alone, which is one person's; a bot's is not, nor is a display name."""
        name = str(getattr(author, "name", None) or "").lower()
        if self._word is not None and name in self._word["users"] and not getattr(author, "bot", False):
            self._adapter._username_to_id = {**(getattr(self._adapter, "_username_to_id", None) or {}), name: str(user_id)}
            self._adapter._allowed_user_ids = self._users()
        return self._is_allowed(user_id, author, **where)

    def _users(self) -> set[str]:
        if self._word is None:
            return self._own["_get_allowed_users"]()
        by_name = getattr(self._adapter, "_username_to_id", None) or {}
        return {by_name.get(one, one) for one in self._word["users"]}

    def _roles(self) -> set[int]:
        if self._word is None:
            return self._own["_get_allowed_roles"]()
        return {int(one) for one in self._word["roles"] if one.isdigit()}

    def _is_paired(self, user_id: str) -> bool:
        if self._word is None:
            return self._own["_is_pairing_approved_user"](user_id)
        return str(user_id) in self._word["paired"]

    def _everyone(self) -> bool:
        return self._own["_discord_allow_all_users"]() if self._word is None else self._word["everyone"]

    def admitted_by(self, event: MessageEvent) -> dict[str, Any]:
        """What only this side sees of the sender, for the gateway's own check: the account names of its list that are
        this person, the listed roles they have, and, where nobody is listed, the names of the channel."""
        source, adapter = event.source, self._adapter
        if getattr(source, "is_bot", False):
            return {"bot": True}
        by: dict[str, Any] = {}
        raw = event.raw_message
        names = [name for name, user_id in (getattr(adapter, "_username_to_id", None) or {}).items()
                 if user_id == str(source.user_id)]
        if names:
            by["names"] = names
        if source.role_authorized:
            person = getattr(raw, "author", None) or getattr(raw, "user", None)
            guild = None if source.chat_type == "dm" else getattr(raw, "guild", None)
            by["roles"] = sorted(map(str, adapter.listed_roles_of(source.user_id, person, guild)))
        channel = getattr(raw, "channel", None)
        if source.chat_type != "dm" and channel is not None and not (adapter._allowed_user_ids or adapter._allowed_role_ids):
            by["channels"] = sorted(adapter._discord_channel_keys_from_channel(channel))
        return by
