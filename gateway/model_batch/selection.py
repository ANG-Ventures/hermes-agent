"""Which chats a request names, where each would go, and why one of them may not be moved."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from gateway.channel_pin import pick_refusal
from gateway.config import Platform
from gateway.model_batch.records import Row
from gateway.model_batch.request import BatchRefused, BatchRequest, active_seconds

#: A local window (CLI, TUI, Desktop) or an API client is not a chat this gateway can post in.
_NOT_CHATS = frozenset({Platform.LOCAL, Platform.API_SERVER, Platform.WEBHOOK})
_CHECKS_AT_ONCE = 8  # each may ask the chat platform and the lane


@dataclass(frozen=True)
class Actor:
    """The owner, who asked. ``ids``: their user ids per platform; only their own chats are moved."""

    name: str
    ids: Mapping[str, frozenset[str]]


def same_route(a: Optional[Mapping[str, Any]], b: Optional[Mapping[str, Any]]) -> bool:
    """Whether two choices run the same model on the same lane; a slot name equals the id it stands for."""
    from hermes_cli.model_registry import slot_resolve

    if not a or not b:
        return not a and not b
    return (a.get("provider") or "") == (b.get("provider") or "") and slot_resolve(a.get("model"))[0] == slot_resolve(b.get("model"))[0]


def saved_choice(runner: Any, session_key: str) -> Optional[dict[str, Any]]:
    """The chat's own /model choice without endpoint or key; None when it follows the configuration. A model
    picked for one turn (``--once``) is not the chat's choice."""
    from gateway.session import sanitize_model_override_identity

    pin = runner.session_store.get_model_override(session_key)
    if pin is None:
        state = runner._peek_session_state(session_key)
        if state is not None and state.conversation.one_turn_restore is None:
            pin = state.conversation.model_override
    return sanitize_model_override_identity(pin)


def profile_of(session_key: str) -> str:
    name = session_key.split(":")[1]
    return "default" if name == "main" else name


def acting_source(runner: Any, entry: Any, actor: Actor) -> tuple[Any, str]:
    """``(source, "")`` to run commands in *entry*'s chat as the actor, else ``(None, why not)``."""
    if entry.origin is None:
        return None, "it has no chat to post in"
    platform = entry.origin.platform.value
    ids = actor.ids.get(platform)
    if not ids:
        return None, f"no owner id is known for {platform} (gateway.owner_reach.owner_ids)"
    for user_id in sorted(ids):
        if (source := runner._source_as_user(entry, user_id)) is not None:
            return source, ""
    return None, "it is another person's chat"


def route_line(model: str, provider: str) -> str:
    return "/".join(part for part in (provider, model) if part) or "the configured default"


def _on_fallback(agent: Any) -> bool:
    """Whether the chat's live agent left the chat's own lane, or was built off it. The lane names alone do not
    tell: an agent can spell its own lane in another way. A voice turn's own route sets the flag too, and keeps
    the chat's in its state until the turn ends."""
    voice = getattr(agent, "_voice_route_state", None) or {}
    activated = voice.get("_fallback_activated", getattr(agent, "_fallback_activated", False))
    return activated is True or getattr(agent, "_pre_agent_fallback", False) is True


@dataclass(frozen=True)
class _Verdict:
    """What a chat's PROFILE makes of a target: the route its ``/model`` lands on, or why it refuses."""

    model: str = ""
    provider: str = ""
    refusal: str = ""
    warnings: tuple[str, ...] = ()


class Selection:
    """One request's view of the gateway's chats."""

    def __init__(self, runner: Any, request: BatchRequest, actor: Actor):
        self._runner, self._request, self._actor = runner, request, actor
        self._target: tuple[str, str] = ("", "")
        self._verdicts: dict[tuple[str, str, str], asyncio.Future[_Verdict]] = {}  # (profile, model, provider) -> ...
        self.warnings: list[str] = []

    async def rows(self) -> list[Row]:
        self._target = await asyncio.to_thread(self._checked_target)
        entries = self._entries()
        gate = asyncio.Semaphore(_CHECKS_AT_ONCE)

        async def one(entry: Any) -> Optional[Row]:
            async with gate:
                return await self._row(entry)

        rows = [row for row in await asyncio.gather(*map(one, entries)) if row is not None]
        self._skip_shared_choices(rows)
        return rows

    # -- the target -------------------------------------------------------------------------------

    def _checked_target(self) -> tuple[str, str]:
        """``(model, provider)`` with aliases resolved, past the same checks a card's set-model passes. Blocking."""
        from hermes_cli.model_policy import canonical_model_pair, firepower_guard_error, pinned_sub_provider_error
        from hermes_cli.model_registry import UnknownModel, require
        from hermes_cli.model_switch import _load_direct_aliases

        request = self._request
        alias = _load_direct_aliases()[0].get(request.model.strip().lower())
        if alias is not None and alias.base_url and not request.provider:
            raise BatchRefused(f"{request.model} names an endpoint of its own, which a batch does not carry over; "
                               "add --provider, or use /model in each chat")
        model, provider = canonical_model_pair(request.model, request.provider or None)
        model, provider = model or "", provider or ""
        if not provider:
            raise BatchRefused(f"no lane is known for model {model!r}; add --provider")
        for error in (firepower_guard_error(model, request.allow_flagship, reason_field="--allow-flagship"),
                      pinned_sub_provider_error(model or None, provider, pin_sub_reason=request.pin_sub)):
            if error:
                raise BatchRefused(error)
        if model:
            try:
                require(provider, model)
            except UnknownModel as exc:
                raise BatchRefused(f"unknown model {exc.model!r} on {provider}; it serves: {', '.join(exc.valid_ids)}") from None
        return model, provider

    # -- the chats --------------------------------------------------------------------------------

    def _entries(self) -> list[Any]:
        entries = self._runner.session_store.snapshot_entries()
        wanted = self._request.session_ids
        if wanted:
            named = {name: entry for entry in entries for name in (entry.session_id, entry.session_key)}
            if missing := [name for name in wanted if name not in named]:
                raise BatchRefused(f"this gateway has no live session {', '.join(missing)}; nothing was changed")
            return list({named[name].session_key: named[name] for name in wanted}.values())
        oldest = time.time() - active_seconds(self._request)
        platforms = {p.lower() for p in self._request.filter("platform")}
        profiles = {p.lower() for p in self._request.filter("profile")}
        chosen = [entry for entry in entries
                  if entry.updated_at.timestamp() >= oldest
                  and entry.origin is not None and entry.origin.platform not in _NOT_CHATS
                  and (not platforms or entry.origin.platform.value in platforms)
                  and (not profiles or profile_of(entry.session_key) in profiles)]
        return sorted(chosen, key=lambda entry: entry.updated_at.timestamp(), reverse=True)

    async def _row(self, entry: Any) -> Optional[Row]:
        """The chat's row, or None when a filter on its title or its current model leaves it out."""
        runner, key = self._runner, entry.session_key
        platform = entry.origin.platform.value if entry.origin is not None else ""
        row = Row(session_key=key, session_id=entry.session_id, title=entry.display_name or "", platform=platform,
                  profile=profile_of(key))
        if entry.origin is None or entry.origin.platform in _NOT_CHATS:
            return self._skipped(row, "it is not a chat; use /model in that window")
        async with runner._async_profile_scope_for_source(runner._restored_source(entry)):
            if runner.persistence is not None:
                row.title = await runner.persistence.aio.sessions.get_title(entry.session_id) or row.title
            now = (await asyncio.to_thread(runner._agent_route_status, key))["model"]
            row.from_model, row.from_provider = now["model"] or "", now["provider"] or ""
            serving = now.get("serving_now") or {}
            if row.from_provider.lower() in ("", "auto"):  # the lane is chosen when the agent starts
                row.from_provider = serving.get("provider") or row.from_provider
            # A chat on its fallback runs on that lane now, and goes back to its own: either name selects it.
            if not self._matches(row.title, {(row.from_model, row.from_provider),
                                             (serving.get("model") or "", serving.get("provider") or "")}):
                return None
            if _on_fallback(runner._resident_agent_for(key)):
                row.serving = route_line(serving.get("model") or "", serving.get("provider") or "")
            row.to_model, row.to_provider = self._target[0] or row.from_model, self._target[1]
            row.command = f"/model {row.to_model} --provider {row.to_provider} --session"
            source, why = acting_source(runner, entry, self._actor)
            if source is not None:
                row.acting_user = str(source.user_id or "")
                why = await self._refusal(row, source)
        return self._skipped(row, why) if why else row

    def _matches(self, title: str, routes: set[tuple[str, str]]) -> bool:
        from hermes_cli.model_registry import slot_resolve

        providers = {p.lower() for p in self._request.filter("provider")}
        models = {slot_resolve(m)[0] for m in self._request.filter("model")}
        titles = self._request.filter("title")
        return (any((not providers or provider.lower() in providers) and (not models or slot_resolve(model)[0] in models)
                    for model, provider in routes)
                and (not titles or any(text.casefold() in title.casefold() for text in titles)))

    async def _refusal(self, row: Row, source: Any) -> str:
        """Why this chat cannot go to its target, else ``""`` with the row's target as ``/model`` will save it.
        Runs in the chat's profile scope."""
        runner = self._runner
        adapter = runner._delivery_adapter_for(source)
        if adapter is not None and not hasattr(adapter, "chat_refusal"):
            return "unsupported adapter (only Discord and Telegram chats can be moved)"
        if pinned := pick_refusal(runner, source):
            return pinned.removeprefix("❌ ")
        if refused := await runner._agent_route_target_refusal(source):
            return refused
        asked = (row.profile, row.to_model, row.to_provider)
        if asked not in self._verdicts:
            self._verdicts[asked] = asyncio.ensure_future(asyncio.to_thread(self._profile_verdict, row))
        verdict = await self._verdicts[asked]
        if verdict.model:
            row.to_model, row.to_provider = verdict.model, verdict.provider
            if same_route({"model": row.from_model, "provider": row.from_provider},
                          {"model": row.to_model, "provider": row.to_provider}):
                if not row.serving:
                    return "it already runs there"
            else:
                row.serving = ""
        if verdict.refusal:
            return verdict.refusal
        self.warnings += [text for text in verdict.warnings if text not in self.warnings]
        return ""

    def _profile_verdict(self, row: Row) -> _Verdict:
        """Blocking. Its config can exclude the lane, by any of its names, and ``/model`` can refuse the model."""
        from gateway.run import _load_gateway_config
        from hermes_cli.model_selection_guards import selection_warnings

        result, error = self._runner._preview_agent_model_switch(row.session_key, row.command.removeprefix("/model "))
        excluded = ((_load_gateway_config() or {}).get("model_catalog") or {}).get("excluded_providers") or []
        lanes = {row.to_provider.lower(), result.target_provider.lower() if result else ""}
        if lanes & {str(p).strip().lower() for p in excluded}:
            return _Verdict(refusal=f"profile {row.profile} excludes provider {row.to_provider} "
                                    "(model_catalog.excluded_providers)")
        if result is None:
            return _Verdict(refusal=(error or "").removeprefix("❌ "))
        if not self._target[0] and (refusal := self._kept_model_refusal(row.to_model, result)):
            return _Verdict(result.new_model, result.target_provider, refusal)
        # The third guard, a large context read again without cache, is what a batch move is.
        warnings = selection_warnings(result.new_model, provider=result.target_provider, base_url=result.base_url,
                                      api_key=result.api_key, model_info=result.model_info,
                                      include_kinds=("cost", "data_policy"))
        return _Verdict(result.new_model, result.target_provider, warnings=tuple(w.message for w in warnings))

    def _kept_model_refusal(self, kept: str, result: Any) -> str:
        """A move of the lane alone: the checks ``_checked_target`` makes of a named model, for the one the chat keeps."""
        from hermes_cli.model_policy import is_firepower_model
        from hermes_cli.model_registry import UnknownModel, require

        if not self._request.allow_flagship.strip() and (is_firepower_model(kept) or is_firepower_model(result.new_model)):
            return f"it keeps the flagship model {kept}; that needs --allow-flagship REASON"
        try:
            require(result.target_provider, result.new_model)
        except UnknownModel as exc:
            return f"{exc.provider} does not serve {exc.model}; name a --model that it serves"
        return ""

    @staticmethod
    def _skipped(row: Row, why: str) -> Row:
        row.state, row.note = "skipped", why
        return row

    def _skip_shared_choices(self, rows: list[Row]) -> None:
        """A chat's participants can have a session each and share ONE model choice: move it once."""
        movers: dict[Any, Row] = {}
        store, listed = self._runner.session_store, {row.session_key for row in rows}
        unlisted = Counter(store._chat_pin_key(entry.session_key, entry) for entry in store.snapshot_entries()
                           if entry.session_key not in listed)
        for row in rows:
            choice = store._chat_pin_key(row.session_key)
            if row.state == "skipped" or choice is None:
                continue
            if first := movers.get(choice):
                self._skipped(row, f"it shares the model choice of {first.session_id}")
            else:
                movers[choice] = row
                row.others = unlisted[choice]
