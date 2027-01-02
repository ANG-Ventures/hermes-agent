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
        this person, and the listed roles they have."""
        source, adapter = event.source, self._adapter
        if getattr(source, "is_bot", False):
            return {"bot": True}
        by: dict[str, Any] = {}
        names = [name for name, user_id in (getattr(adapter, "_username_to_id", None) or {}).items()
                 if user_id == str(source.user_id)]
        if names:
            by["names"] = names
        if source.role_authorized:
            raw = event.raw_message
            person = getattr(raw, "author", None) or getattr(raw, "user", None)
            listed = {str(one) for one in adapter._allowed_role_ids}
            theirs = {str(getattr(role, "id", "")) for role in getattr(person, "roles", None) or ()} & listed
            by["roles"] = sorted(theirs or listed)  # a DM names no roles: the adapter found one of them in the guild
        return by
