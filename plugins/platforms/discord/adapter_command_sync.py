"""Discord slash-command registry diff: canonical payloads, the safe per-command sync, and the
install types/contexts every command is registered with."""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional


def app_command_scopes(app_info: Any) -> Optional[tuple[Any, Any]]:
    """Tree-wide install types and contexts allowed by the app's Installation settings.

    Discord rejects a command install type the app does not enable, and ``private_channel``
    needs user install. Returns None when the settings are unavailable; the tree then keeps
    its current scopes.
    """
    guild = getattr(app_info, "guild_integration_config", None) is not None
    user = getattr(app_info, "user_integration_config", None) is not None
    if not (guild or user):
        return None
    from discord import app_commands  # optional dependency; only reached once connected

    return (
        app_commands.AppInstallationType(guild=guild, user=user),
        app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=user),
    )


class DiscordCommandSyncMixin:
    """Mutates only the global commands that differ from Discord's raw stored registry."""

    _client: Any
    _sleep_between_command_sync_mutations: Callable[[], Awaitable[None]]
    _slash_scope_mode: Callable[[], str]

    def _canonicalize_app_command_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Reduce command payloads to the semantic fields Hermes manages."""
        contexts = payload.get("contexts")
        integration_types = payload.get("integration_types")
        return {
            "type": int(payload.get("type", 1) or 1),
            "name": str(payload.get("name", "") or ""),
            "description": str(payload.get("description", "") or ""),
            "default_member_permissions": self._normalize_permissions(
                payload.get("default_member_permissions")
            ),
            "dm_permission": bool(payload.get("dm_permission", True)),
            "nsfw": bool(payload.get("nsfw", False)),
            "contexts": sorted(int(c) for c in contexts) if contexts else None,
            "integration_types": (
                sorted(int(i) for i in integration_types) if integration_types else None
            ),
            "options": [
                self._canonicalize_app_command_option(item)
                for item in payload.get("options", []) or []
                if isinstance(item, dict)
            ],
        }

    @staticmethod
    def _normalize_permissions(value: Any) -> Optional[str]:
        """Normalize default_member_permissions to str-or-None (Discord returns str, discord.py sets int)."""
        if value is None:
            return None
        return str(value)

    def _canonicalize_app_command_option(self, payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "type": int(payload.get("type", 0) or 0),
            "name": str(payload.get("name", "") or ""),
            "description": str(payload.get("description", "") or ""),
            "required": bool(payload.get("required", False)),
            "autocomplete": bool(payload.get("autocomplete", False)),
            "choices": [
                {
                    "name": str(choice.get("name", "") or ""), "value": choice.get("value"),
                }
                for choice in payload.get("choices", []) or []
                if isinstance(choice, dict)
            ],
            "channel_types": list(payload.get("channel_types", []) or []),
            "min_value": payload.get("min_value"),
            "max_value": payload.get("max_value"),
            "min_length": payload.get("min_length"),
            "max_length": payload.get("max_length"),
            "options": [
                self._canonicalize_app_command_option(item)
                for item in payload.get("options", []) or []
                if isinstance(item, dict)
            ],
        }

    @staticmethod
    def _without_unmanaged_install_fields(current: dict[str, Any], desired: dict[str, Any]) -> dict[str, Any]:
        return {
            **current,
            **{field: None for field in ("contexts", "integration_types") if desired.get(field) is None},
        }

    def _patchable_app_command_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Fields supported by discord.py's edit_global_command route."""
        canonical = self._canonicalize_app_command_payload(payload)
        return {
            "name": canonical["name"], "description": canonical["description"],
            "options": canonical["options"],
        }

    async def _safe_sync_slash_commands(self) -> dict[str, int]:
        """Diff existing global commands and only mutate the commands that changed."""
        from plugins.platforms.discord.adapter import _DISCORD_MAX_APP_COMMANDS, _SLASH_SCOPE_ALL
        summary = {"total": 0, "unchanged": 0, "updated": 0, "recreated": 0, "created": 0, "deleted": 0}
        if not self._client:
            return summary
        tree = self._client.tree
        app_id = getattr(self._client, "application_id", None) or getattr(getattr(self._client, "user", None), "id", None)
        if not app_id:
            raise RuntimeError("Discord application ID is unavailable for slash command sync")
        desired_payloads = [command.to_dict(tree) for command in tree.get_commands()]
        desired_by_key = {
            (int(payload.get("type", 1) or 1), str(payload.get("name", "") or "").lower()): payload
            for payload in desired_payloads
        }
        http = self._client.http
        existing_by_key = {
            (int(command.get("type", 1) or 1), str(command.get("name", "") or "").lower()): command
            for command in await http.get_global_commands(app_id)
        }
        mutation_count = 0

        async def mutate(call, *args):
            nonlocal mutation_count
            if mutation_count:
                await self._sleep_between_command_sync_mutations()
            result = await call(*args)
            mutation_count += 1
            return result

        # Classify the diff BEFORE mutating anything.
        obsolete_keys = set(existing_by_key.keys()) - set(desired_by_key.keys())
        to_create: list[dict[str, Any]] = []
        to_recreate: list[dict[str, Any]] = []
        to_edit: list[tuple] = []
        for key, desired in desired_by_key.items():
            current = existing_by_key.get(key)
            if current is None:
                to_create.append(desired)
                continue
            desired_payload = self._canonicalize_app_command_payload(desired)
            current_payload = self._without_unmanaged_install_fields(
                self._canonicalize_app_command_payload(current), desired_payload
            )
            if current_payload == desired_payload:
                summary["unchanged"] += 1
                continue
            patched = {**current_payload, **self._patchable_app_command_payload(desired)}
            if patched != desired_payload:
                # A PATCH carries only name/description/options, so any other difference
                # (install types, contexts, permissions) needs the full upsert. Never delete
                # first: a 429 between the delete and the upsert removes the command from
                # Discord with nothing left to restore it, which is the inferred mechanism
                # behind the 2026-09-20 loss of /stop and /restart.
                to_recreate.append(desired)
                continue
            to_edit.append((current["id"], desired))

        # A single atomic PUT bulk-overwrite (tree.sync()) replaces the whole
        # registry in ONE request: it can never leave a command deleted, it
        # costs one bucket token instead of N, and a 429 leaves Discord
        # untouched. Use it whenever the sync needs at least one create or
        # recreate and the desired set fits under Discord's hard cap. Pure
        # description/option patches stay on per-command edits (cheaper, and
        # they carry no vacate risk).
        # A restricted scope (discord.slash_commands: none | list) typically
        # drops dozens of commands at once; one PUT does that in a single
        # request instead of N rate-limited per-command deletes.
        restricted_prune = bool(obsolete_keys) and self._slash_scope_mode() != _SLASH_SCOPE_ALL
        if (to_create or to_recreate or restricted_prune) and len(desired_payloads) <= _DISCORD_MAX_APP_COMMANDS:
            bulk_sync = getattr(tree, "sync", None)
            if bulk_sync is not None:
                await bulk_sync()
                summary.update(
                    total=len(desired_payloads), updated=len(to_edit), recreated=len(to_recreate),
                    created=len(to_create), deleted=len(obsolete_keys), bulk=True,
                )
                return summary

        # Fallback (bulk unavailable, or the desired set exceeds the cap): ordered per-command
        # mutations. Delete obsolete commands FIRST: an upsert pushing the live total over 100 fails
        # with 30032 (breaks ALL slash commands), so an app at the cap must shrink before creating.
        for key in obsolete_keys:
            await mutate(http.delete_global_command, app_id, existing_by_key[key]["id"])
            summary["deleted"] += 1
        for desired in to_create:
            await mutate(http.upsert_global_command, app_id, desired)
            summary["created"] += 1
        for desired in to_recreate:
            # Discord's create endpoint overwrites the same-name command, so it is continuously present.
            await mutate(http.upsert_global_command, app_id, desired)
            summary["recreated"] += 1
        for command_id, desired in to_edit:
            await mutate(http.edit_global_command, app_id, command_id, desired)
            summary["updated"] += 1
        summary["total"] = len(desired_payloads)
        return summary
