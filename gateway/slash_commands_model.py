"""Gateway slash commands that switch or tune the model route:
/model, /codex-runtime, /reasoning, /fast, /personality.

Split out of ``gateway/slash_commands.py``; bound onto ``GatewayRunner`` through
``GatewaySlashCommandsMixin``. Origin internals are imported lazily inside the bodies to avoid
the import cycle.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import logging
import os
from typing import Any, Optional

from agent.i18n import t
from gateway import model_cmd_timing as _mct
from gateway.platforms.event import MessageEvent
from hermes_cli.config import atomic_config_write
from hermes_cli.runtime_provider_missing_key import switch_probe_key
from utils import base_url_host_matches

_model_selection_owner = contextvars.ContextVar("model_selection_owner", default=None)

logger = logging.getLogger("gateway.run")  # log-record parity with gateway/run.py

# /fast argument -> (service tier, persisted value, i18n label key; None = value.upper()).
_FAST_SELECTIONS = {
    "fast": ("priority", "fast", "gateway.fast.label_fast"),
    "on": ("priority", "fast", "gateway.fast.label_fast"),
    "normal": (None, "normal", "gateway.fast.label_normal"),
    "off": (None, "normal", "gateway.fast.label_normal"),
    "auto": ("auto", "auto", None),
    "cold": ("cold", "cold", None),
    "ultrafast": ("ultrafast", "ultrafast", None),
}

# /reasoning display-toggle arguments -> show_reasoning value.
_REASONING_DISPLAY_TOGGLES = {"show": True, "on": True, "hide": False, "off": False}


def _model_switch_skew_guard() -> Optional[str]:
    """Refuse a model switch when the gateway is running stale code: a first-time lazy import on
    a new code path can crash on a stale cached dependency. Scoped to the highest-risk trigger."""
    from gateway.code_skew import detect_code_skew

    skew = detect_code_skew()
    if not skew:
        return None
    boot_rev, disk_rev = skew
    # Fork: ``model.stale_code_switch_guard: false`` disarms the refusal but detection still runs so
    # a suppressed skew leaves a WARNING breadcrumb (a later stale-import crash otherwise looks
    # causeless). Read through the facade: that is the seam tests and operators patch.
    from gateway.slash_commands import _stale_code_switch_guard_enabled

    if not _stale_code_switch_guard_enabled():
        logger.warning(
            "Model-switch stale-code guard DISABLED by config (model.stale_code_switch_guard=false): "
            "allowing a switch with code skew boot=%s disk=%s — a stale-module ImportError is possible",
            boot_rev, disk_rev,
        )
        return None
    return t(
        "gateway.model.error_prefix",
        error=t("gateway.model.err_skew", boot_rev=boot_rev, disk_rev=disk_rev),
    )


async def _persist_model_switch_to_config(result, config_path) -> None:
    """Write-through a resolved /model switch to the profile config at ``config_path``, off the
    event loop (the route comparison can do cold-start disk I/O)."""
    from hermes_cli.model_switch import persist_model_selection
    await asyncio.to_thread(persist_model_selection, result, config_path)


_SAVE_FAILED = object()  # a /model save step that raised (already logged and reported once)


class _KeyedLocks:
    """asyncio.Lock per key, dropped once no holder or waiter remains (t_2ab07928 item 11: the
    per-session and per-config-destination lock tables must not grow with every session seen)."""

    def __init__(self) -> None:
        self._entries: dict = {}  # key -> [lock, holders + waiters]

    def __contains__(self, key) -> bool:
        return key in self._entries

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, key) -> asyncio.Lock:
        entry = self._entries.get(key)
        if entry is None:
            entry = self._entries[key] = [asyncio.Lock(), 0]
        return entry[0]

    async def acquire(self, key) -> asyncio.Lock:
        lock = self.get(key)
        entry = self._entries[key]
        entry[1] += 1
        try:
            await lock.acquire()
        except BaseException:
            entry[1] -= 1
            self._prune(key, entry)
            raise
        return lock

    def release(self, key, lock: asyncio.Lock) -> None:
        lock.release()
        entry = self._entries.get(key)
        if entry is not None and entry[0] is lock:
            entry[1] -= 1
            self._prune(key, entry)

    def _prune(self, key, entry) -> None:
        if entry[1] <= 0 and not entry[0].locked() and self._entries.get(key) is entry:
            del self._entries[key]


class _HeldSwitch:
    """One /model selection's hold on its session's switch lock, from acquire until the save
    settles. While it is held (or waited for), ordinary messages for the session wait for it in
    ``BasePlatformAdapter._process_message_background`` so no turn reads a half-saved route."""

    def __init__(self, runner, source, key: str) -> None:
        self.runner, self.source, self.key = runner, source, key
        self.lock: Optional[asyncio.Lock] = None
        self.released = self.handed_off = self.started = False
        self.adapter = self.adapter_key = None

    async def acquire(self) -> None:
        with contextlib.suppress(Exception):
            adapter = self.runner._delivery_adapter_for(self.source)
            if adapter is not None and hasattr(adapter, "_source_session_key"):
                self.adapter, self.adapter_key = adapter, adapter._source_session_key(self.source)
        locks = self.runner._model_switch_locks()
        if self.adapter_key is not None:
            self.adapter.__dict__.setdefault("_model_selection_locks", {})[self.adapter_key] = locks.get(self.key)
        try:
            self.lock = await locks.acquire(self.key)
        except BaseException:
            self._drop_adapter_entry(locks)
            raise

    def release(self) -> None:
        """Release unless already released or handed to a still-running write."""
        if not (self.released or self.handed_off):
            self._release_now()

    def _release_now(self) -> None:
        self.released = True
        locks = self.runner._model_switch_locks()
        locks.release(self.key, self.lock)
        self._drop_adapter_entry(locks)

    def _drop_adapter_entry(self, locks) -> None:
        if self.adapter_key is None or self.key in locks:
            return
        table = self.adapter.__dict__.get("_model_selection_locks", {})
        table.pop(self.adapter_key, None)

    def hand_off(self, fut, label: str, landed: list) -> None:
        """The task was cancelled while ``fut`` (a started write) still runs: keep the lock until
        it settles, then release it and post the one follow-up saying what landed."""
        self.handed_off = True

        def _settled(f) -> None:
            ok = not f.cancelled() and f.exception() is None
            self._release_now()
            self.schedule_followup(self.runner._model_switch_interrupted_text(landed + ([label] if ok else [])))

        fut.add_done_callback(_settled)

    def schedule_followup(self, text: str) -> None:
        """Post a follow-up without making the cancelled task wait for the send."""
        try:
            task = asyncio.get_running_loop().create_task(
                self.runner._send_model_switch_followup(self.source, text))
        except RuntimeError:
            logger.warning("model switch follow-up undeliverable (no loop): %s", text)
            return
        pending = self.runner.__dict__.setdefault("_model_switch_followup_tasks", set())
        pending.add(task)
        task.add_done_callback(pending.discard)

    def register_after_delivery(self, save, timing) -> bool:
        """Typed /model inside the adapter's own session task: save as that task's post-delivery
        callback, after the adapter delivered the confirmation. False when not in such a task."""
        adapter = self.adapter
        task = asyncio.current_task()
        key = next((k for k, v in getattr(adapter, "_session_tasks", {}).items() if v is task), None) \
            if adapter is not None else None
        if key is None:
            return False
        ctx = contextvars.copy_context()
        generation = getattr(adapter._active_sessions.get(key), "_hermes_run_generation", None)
        held = self

        async def after_delivery():
            if held.started:
                return
            held.started = True
            try:
                _mct.reply_delivered(timing)
                await asyncio.create_task(
                    held.runner._run_model_selection_save(held, save, timing), context=ctx)
            finally:
                held.release()

        after_delivery.post_delivery_timeout = None
        adapter.register_post_delivery_callback(key, after_delivery, generation=generation)

        def _task_done(_task) -> None:
            # The adapter never ran the callback (stale generation, a replaced slot): the lock must
            # not stay held for the life of the process.
            if not held.started:
                held.started = True
                held.release()
                _mct.save_finished(timing, "not_run")
                _mct.finish(timing, getattr(timing, "delivery_outcome", None) or "ok")

        task.add_done_callback(_task_done)
        return True


@dataclasses.dataclass
class _ModelSwitchContext:
    """Everything a /model switch needs beyond the target: current route + persistence policy."""

    session_key: str
    source: Any
    config_path: Any
    persist_global: bool
    one_turn: bool = False
    reasoning_effort: str = ""  # `--reasoning <level>` riding with the pick (typed path only)
    restore_snapshot: Optional[dict] = None
    current_model: str = ""
    current_provider: str = "openrouter"
    # The provider actually configured/overridden (None = unset): ``current_provider`` defaults to
    # openrouter for switch_model, which must not label the configured model in metrics.
    route_provider: Optional[str] = None
    current_base_url: str = ""
    current_api_key: str = ""
    user_provs: Any = None
    custom_provs: Any = None
    excluded_provs: list = dataclasses.field(default_factory=list)

    def read_config(self) -> None:
        """Fill the current route from ``config_path``; fail-open to the defaults."""
        from gateway.run import _load_gateway_config
        try:
            cfg = _load_gateway_config(config_path=self.config_path)
            if not cfg:
                return
            model_cfg = cfg.get("model", {})
            if isinstance(model_cfg, dict):
                self.current_model = model_cfg.get("default", "")
                self.current_provider = model_cfg.get("provider", self.current_provider)
                self.route_provider = model_cfg.get("provider")
                self.current_base_url = model_cfg.get("base_url", "")
            elif isinstance(model_cfg, str):  # flat ``model: <id>``, as the typed /model reads it
                self.current_model = model_cfg
            self.user_provs = cfg.get("providers")
            try:
                from hermes_cli.config import get_compatible_custom_providers
                self.custom_provs = get_compatible_custom_providers(cfg)
            except Exception:
                self.custom_provs = cfg.get("custom_providers")
            excl = cfg.get("model_catalog", {}).get("excluded_providers")
            if isinstance(excl, list):
                self.excluded_provs = excl
        except Exception:
            pass

    def apply_override(self, override: dict) -> None:
        """A session /model override supersedes the configured route."""
        if override:
            self.current_model = override.get("model", self.current_model)
            self.current_provider = override.get("provider", self.current_provider)
            self.route_provider = override.get("provider", self.route_provider)
            self.current_base_url = override.get("base_url", self.current_base_url)
            self.current_api_key = override.get("api_key", self.current_api_key)



_TEXT_LISTING_MODELS = 5


def _model_provider_listing_lines(providers) -> list[str]:
    """Text-list body for ``/model`` with no args on platforms without a picker."""
    lines: list[str] = []
    for p in providers:
        tag = t("gateway.model.current_tag") if p["is_current"] else ""
        lines.append(f"**{p['name']}** `--provider {p['slug']}`{tag}:")
        if p["models"]:
            shown = p["models"][:_TEXT_LISTING_MODELS]  # uncapped rows arrive full; this is a preview
            model_strs = ", ".join(f"`{m}`" for m in shown)
            hidden = p["total_models"] - len(shown)
            extra = t("gateway.model.more_models_suffix", count=hidden) if hidden > 0 else ""
            lines.append(f"  {model_strs}{extra}")
        elif p.get("api_url"):
            lines.append(f"  `{p['api_url']}`")
        lines.append("")
    return lines


class GatewayModelCommandsMixin:
    """Model-route slash commands (/model, /codex-runtime, /reasoning, /fast, /personality)."""

    # ----------------------------------------------------------------- /model

    async def _perform_model_switch(
        self, ctx: _ModelSwitchContext, raw_input: str, explicit_provider, source, *, exact: bool = False
    ):
        """Resolve a /model switch off-loop. Returns ``(result, None)`` or ``(None, error_text)``."""
        from gateway.run import _load_gateway_config
        from hermes_cli.model_switch import canonicalise_switch_result, switch_model

        skew_error = _model_switch_skew_guard()
        if skew_error:
            return None, skew_error
        # Off-loop: switch_model() can hit a synchronous models.dev fetch (15s) on a cold cache.
        result = await asyncio.to_thread(
            switch_model, raw_input=raw_input, current_provider=ctx.current_provider,
            current_model=ctx.current_model, current_base_url=ctx.current_base_url,
            current_api_key=ctx.current_api_key, is_global=ctx.persist_global,
            explicit_provider=explicit_provider, user_providers=ctx.user_provs,
            custom_providers=ctx.custom_provs,
        )
        if not result.success:
            return None, t("gateway.model.error_prefix", error=result.error_message)
        # A pick of a slot's current id is stored as the slot (t_efde9d1a); off-loop: it may read
        # the lane's model list.
        await asyncio.to_thread(canonicalise_switch_result, result, exact=exact)
        try:
            from hermes_cli.context_switch_guard import enrich_model_switch_warnings_for_gateway
            # Off-loop: merge_preflight_compression_warning() runs the sync provider probe ladder.
            await asyncio.to_thread(
                enrich_model_switch_warnings_for_gateway, result, self, session_key=ctx.session_key,
                source=source, custom_providers=ctx.custom_provs,
                load_gateway_config=_load_gateway_config,
            )
        except Exception as exc:
            logger.debug("preflight-compression switch warning failed: %s", exc)
        return result, None

    def _switch_cached_agent_model(self, result, ctx: _ModelSwitchContext, picker: bool) -> Optional[str]:
        """In-place swap on the cached agent; returns the error reply when it failed.

        The agent rolls back to the OLD model/client and re-raises; the commit (DB, override,
        eviction, config) is aborted so the next message doesn't rebuild a broken agent.
        """
        cached_agent = self._cached_agent_for(ctx.session_key)
        if cached_agent is None:
            return None
        try:
            cached_agent.switch_model(
                new_model=result.new_model, new_provider=result.target_provider,
                api_key=result.api_key, base_url=result.base_url, api_mode=result.api_mode,
                capabilities=getattr(result, "runtime_capabilities", None),
            )
        except Exception as exc:
            logger.warning(
                "%s model switch failed for cached agent: %s", "Picker" if picker else "In-place", exc
            )
            return t(
                "gateway.model.error_prefix",
                error=t("gateway.model.err_switch_failed", model=result.new_model, error=exc, current=ctx.current_model),
            )
        return None

    async def _record_model_switch(
        self, result, ctx: _ModelSwitchContext, *, source, one_turn: bool, picker: bool
    ) -> Optional[str]:
        """Persist a committed switch: session DB, next-turn note, config write-through, override map.

        Returns the warning for a ``--global`` switch whose ``config.yaml`` write or stale-override
        cleanup failed (the switch then stays a session override), else ``None``.
        """
        # Persist the new model to the session DB so the dashboard shows the updated model (#34850).
        _store = getattr(self, "persistence", None)
        if _store is not None:  # so the dashboard shows the updated model
            try:
                _sess_entry = await self.async_session_store.get_or_create_session(source)
                # Typed path: consume the auto-reset flag so the next message's cleanup does not
                # wipe the override stored below.
                if not picker and getattr(_sess_entry, "was_auto_reset", False):
                    # See #48031.
                    _sess_entry.was_auto_reset = False
                await _store.aio.sessions.update_model(
                    _sess_entry.session_id, result.new_model, provider=result.target_provider,
                    base_url=result.base_url, api_mode=result.api_mode,
                )
            except Exception as exc:
                logger.debug("Failed to persist model switch to DB: %s", exc)
        # No model-facing note: the switch changes ``intended`` only; the per-call route note
        # (agent/route_identity.py) tells the model what actually serves.
        self._session_model_overrides[ctx.session_key] = {
            "model": result.new_model, "provider": result.target_provider, "api_key": result.api_key,
            "base_url": result.base_url, "api_mode": result.api_mode,
            # Catalog alias names carry no credential authority; only a direct alias endpoint does.
            "owns_credentials": result.alias_endpoint_applied,
            "request_overrides": dict(result.request_overrides or {}),
            "capabilities": dict(result.runtime_capabilities or {}),
        }
        if one_turn:
            # A repeated --once before the turn runs must keep the EARLIEST snapshot: the later
            # command's snapshot is the first temporary model, not the user's standing override.
            self._claim_one_turn_restore(ctx.session_key, ctx.restore_snapshot)
        elif not picker and (_otr_state := self._peek_session_state(ctx.session_key)) is not None:
            _otr_state.conversation.one_turn_restore = None
        # A --global switch has ONE durable authority: config.yaml. Write it first; on success drop
        # the session override (memory + store) — a redundant copy would shadow every later global
        # change after a restart (#100314: a stale override resumed `gpt-5.6-sol-900k` as the base
        # 272K model). On failure keep the override so the switch truthfully survives as session-only.
        global_error: Optional[str] = None
        if ctx.persist_global:
            try:
                await self._persist_ordered_model_config(result, ctx.config_path)
            except Exception as e:
                logger.warning("Failed to persist model switch: %s", e)
                global_error = t("gateway.model.err_config_not_updated", error=str(e) or type(e).__name__)
        # Precedence is session > channel_overrides > config.yaml: in a chat with a channel_overrides
        # model/provider the session override must stay, or the next turn runs the channel model.
        if ctx.persist_global and global_error is None and self._channel_override_for(source) is None:
            try:
                await self.async_session_store.set_model_override(ctx.session_key, None)
            except Exception as e:
                # Store still holds the stale copy: keep memory in agreement and report it (#100314).
                logger.warning("Failed to clear persisted session model override: %s", e)
                global_error = t("gateway.model.err_stale_override", error=e)
            else:
                self._session_model_overrides.pop(ctx.session_key, None)
        # Non-secret write-through so the override survives a restart (api_key/api_mode are
        # re-resolved on rehydration); a --once override must NOT outlive a restart.
        # Write-through the non-secret parts (model/provider/base_url) to the session store so the override
        # survives a gateway restart. api_key/api_mode are never persisted — they are re-resolved via
        # runtime provider resolution on rehydration. /model --once is intentionally EXCLUDED from the
        # write-through: a one-turn override must never survive a restart. The persisted value stays at the
        # pre-once state (the prior session override, or nothing), which is exactly what the finally-restore
        # reverts the in-memory dict to. (#29923 review defect: the original implementation wrote through,
        # so a crash before the restore rehydrated the once-model permanently.)
        elif not one_turn:
            try:
                await self.async_session_store.set_model_override(
                    ctx.session_key, self._session_model_overrides[ctx.session_key]
                )
            except Exception:
                logger.debug("Failed to persist session model override", exc_info=True)
        self._evict_cached_agent(ctx.session_key)  # next turn builds fresh from the override
        return global_error

    async def _model_switch_confirmation(
        self, result, ctx: _ModelSwitchContext, *, one_turn: bool, picker: bool,
        global_error: Optional[str] = None,
    ) -> str:
        """Confirmation text with full metadata (display form shortens opaque Palantir IDs)."""
        from gateway.run import _load_gateway_config
        from hermes_cli.model_switch import (
            effective_context_pin, format_switch_target, resolve_display_context_length_async)

        lines = [
            t("gateway.model.switched", model=format_switch_target(result.new_model)),
            t("gateway.model.provider_label", provider=result.provider_label or result.target_provider),
        ]
        # Provider-aware chain: Codex OAuth, Nous and profile live-catalog caps win over the raw models.dev entry.
        mi = result.model_info
        model_cfg: dict = {}
        config_ctx = None
        with contextlib.suppress(Exception):  # fail-open on config read errors
            model_cfg = _load_gateway_config().get("model", {})
            if isinstance(model_cfg, dict) and model_cfg.get("context_length") is not None:
                config_ctx = int(model_cfg["context_length"])
        if not isinstance(model_cfg, dict):
            model_cfg = {}
        base_url = result.base_url or ctx.current_base_url or ""
        # The pin applies only while the route matches the config; the number and its label use the same answer.
        config_ctx = effective_context_pin(
            config_ctx, result.new_model, result.target_provider, base_url,
            model_cfg.get("default") or model_cfg.get("model"), model_cfg.get("provider"), model_cfg.get("base_url"))
        ctx_len = await resolve_display_context_length_async(
            result.new_model, result.target_provider, base_url=base_url,
            api_key=switch_probe_key(result, ctx.current_api_key, ctx.current_base_url), model_info=mi,
            custom_providers=ctx.custom_provs, config_context_length=config_ctx,
        )
        if ctx_len:
            from agent.context_pin import context_window_suffix
            lines.append(t("gateway.model.context_label", tokens=f"{ctx_len:,}") + context_window_suffix(
                ctx_len, config_ctx, model=result.new_model, provider=result.target_provider, base_url=base_url))
        if mi and mi.max_output:
            lines.append(t("gateway.model.max_output_label", tokens=f"{mi.max_output:,}"))
        if mi:
            lines.append(t("gateway.model.capabilities_label", capabilities=mi.format_capabilities()))
        openrouter_claude = (
            base_url_host_matches(result.base_url or "", "openrouter.ai") and "claude" in result.new_model.lower()
        )
        if not picker and (openrouter_claude or result.api_mode == "anthropic_messages"):
            lines.append(t("gateway.model.prompt_caching_enabled"))
        if result.warning_message:
            lines.append(t("gateway.model.warning_prefix", warning=result.warning_message))
        if ctx.persist_global and global_error is not None:
            # Never claim a clean global commit the disk did not take (#100314).
            lines.append(t("gateway.model.warning_prefix", warning=global_error))
            lines.append(t("gateway.model.session_only_hint"))
        elif ctx.persist_global:
            lines.append(t("gateway.model.saved_global"))
        elif one_turn:
            lines.append(t("gateway.model.next_turn_only"))
        else:
            lines.append(t("gateway.model.session_only_hint"))
        return "\n".join(lines)

    async def _commit_model_switch(
        self, result, ctx: _ModelSwitchContext, *, source, picker: bool = False
    ) -> str:
        """Apply a resolved switch (cached agent, session, config) and build the confirmation; shared
        by the typed path and the picker callback (``picker=True`` never carries --once).

        Entry for the picker / cost-confirm callbacks, which fire outside ``_handle_model_command``
        and take the switch lock themselves; the typed path already holds it."""
        async with self._model_switch_lock(self._model_switch_lock_key(ctx.source)):
            return await self._commit_model_switch_locked(result, ctx, source=source, picker=picker)

    def _channel_override_for(self, source):
        """This chat's ``channel_overrides`` entry (model/provider), or None."""
        from gateway.run import _get_channel_override
        cfg = self._serving_channel_config(source) if source is not None else None
        if not cfg:
            return None
        return _get_channel_override(
            cfg, source.platform, str(source.chat_id) if source.chat_id else "",
            thread_id=str(source.thread_id) if getattr(source, "thread_id", None) else None,
            parent_id=str(source.parent_chat_id) if getattr(source, "parent_chat_id", None) else None,
        )

    def _model_switch_locks(self) -> _KeyedLocks:
        locks = self.__dict__.get("_model_switch_lock_table")
        if not isinstance(locks, _KeyedLocks):
            locks = self.__dict__["_model_switch_lock_table"] = _KeyedLocks()
        return locks

    def _model_switch_lock(self, session_key: str = "") -> asyncio.Lock:
        """Per-session lock over a /model command's read-resolve-commit-save (t_2ab07928; was
        runner-wide, which made one session's slow commit stall every other session's /model).
        Slash commands bypass the busy guard while no agent runs, so a second /model on the same
        session otherwise interleaves with the first's store awaits and a ``--global`` cleanup wiped
        a session pick issued after it (#100314). The cross-session half of #100314 (two
        ``--global`` picks racing on config.yaml) is held by the per-destination config lock.
        Entries are dropped once no holder or waiter remains. Lazy: the runner is built without
        __init__ in tests."""
        return self._model_switch_locks().get(session_key)

    async def _persist_ordered_model_config(self, result, config_path) -> bool:
        """Completion order per canonical destination; unrelated profiles never supersede each other."""
        destination = await asyncio.to_thread(os.path.realpath, str(config_path))
        locks = self.__dict__.get("_model_config_write_locks")
        if not isinstance(locks, _KeyedLocks):
            locks = self.__dict__["_model_config_write_locks"] = _KeyedLocks()
        lock = await locks.acquire(destination)
        try:
            await self._settle_model_write(_persist_model_switch_to_config(result, config_path))
        finally:
            locks.release(destination, lock)
        return True

    @staticmethod
    async def _settle_model_write(awaitable):
        """A cancelled executor await does not stop its thread. Join it before releasing ownership."""
        task = asyncio.ensure_future(awaitable)
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            # Retrieve worker exceptions, but interruption remains the caller's terminal outcome.
            with contextlib.suppress(Exception):
                task.result()
            raise asyncio.CancelledError()
        return task.result()

    async def _owned_model_selection(self, source, operation, *, render=None, after_reply=None):
        """Run one /model selection under this session's switch lock: compute it, deliver the
        confirmation, then save, and release the lock when the save settles (t_2ab07928).

        Four shapes, one rule (no save outlives the task that started it, and nothing here sends
        the confirmation itself):

        * typed /model in the adapter's own session task: the reply is returned for the adapter to
          send; the save runs as that task's post-delivery callback;
        * typed /model on a busy session, dispatched inline by the adapter (``after_reply``, the
          list ``_dispatch_inline_reply`` runs after its send, in the same task; t_2bf22375): the
          save is appended there;
        * a picker or confirm callback that passed a ``render`` hook: the adapter renders the
          confirmation (edits the picker in place, as before), then the save runs in the same
          callback task;
        * any other caller: the save runs before the reply is returned.

        A callback never becomes the session's owner task and never waits for a running agent
        turn; it waits on the switch lock only, which is held for at most one save.
        """
        lock_key = self._model_switch_lock_key(source)
        held = _HeldSwitch(self, source, lock_key)
        await held.acquire()
        owner = {"save": None}
        token = _model_selection_owner.set(owner)
        try:
            reply = await operation()
        except BaseException:
            held.release()
            raise
        finally:
            _model_selection_owner.reset(token)
        save = owner["save"]
        if save is None:
            held.release()
            return reply
        timing = _mct.current()
        if render is None and held.register_after_delivery(save, timing):
            _mct.mark_save_pending(timing)
            return reply
        if render is None and after_reply is not None:
            # The adapter runs this after the handler returned, outside the runner's profile scope
            # wrappers: run the save under the handler's context, as register_after_delivery does.
            ctx = contextvars.copy_context()

            async def _save_after_inline_reply():
                try:
                    _mct.reply_delivered(timing)
                    await asyncio.create_task(
                        self._run_model_selection_save(held, save, timing), context=ctx)
                finally:
                    held.release()

            _mct.mark_save_pending(timing)
            after_reply.append(_save_after_inline_reply)
            return reply
        try:
            if render is not None:
                try:
                    await render(reply)
                except Exception:
                    logger.warning("model switch confirmation render failed; saving anyway", exc_info=True)
                _mct.reply_delivered(timing)
            await self._run_model_selection_save(held, save, timing)
            _mct.phase("confirm")  # an undelivered reply: its delivery is still confirm time
        finally:
            held.release()
        return reply

    async def _run_model_selection_save(self, held, save, timing) -> None:
        """Run the save's writes in order, each timed under its PHASE=model_cmd stage. Every write is
        attempted (as before the reply-first change); a failed one returns ``_SAVE_FAILED`` to the
        save and the first failure is posted as one follow-up. On cancellation (/stop, shutdown) a
        write already running in a worker thread keeps the switch lock until it settles, and the
        follow-up says what landed; the cancelled task itself returns at once."""
        _mct.bind(timing)
        landed, failed = [], []

        async def step(phase, label, awaitable, span=None):
            _mct.phase(phase)
            fut = asyncio.ensure_future(awaitable)
            try:
                with _mct.span(span) if span else contextlib.nullcontext():
                    result = await asyncio.shield(fut)
            except asyncio.CancelledError:
                if fut.done():
                    if not fut.cancelled() and fut.exception() is None:
                        landed.append(label)
                else:
                    held.hand_off(fut, label, landed)
                raise
            except Exception as exc:
                logger.warning("model switch save step %s failed: %s", label, exc)
                failed.append(exc)
                return _SAVE_FAILED
            landed.append(label)
            return result

        outcome = "ok"
        try:
            try:
                await save(step)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the save's own code, outside any step
                logger.warning("model switch save failed: %s", exc)
                failed.append(exc)
            if failed:
                outcome = "failed"
                await self._send_model_switch_followup(
                    held.source, t("gateway.model.save_failed", error=type(failed[0]).__name__))
        except asyncio.CancelledError:
            outcome = "interrupted"
            if not held.handed_off:
                held.schedule_followup(self._model_switch_interrupted_text(landed))
            raise
        finally:
            _mct.save_finished(timing, outcome)

    @staticmethod
    def _model_switch_interrupted_text(landed) -> str:
        return t("gateway.model.save_interrupted", saved=", ".join(landed) or "-")

    def _model_switch_lock_key(self, source) -> str:
        """Lock key for a /model from ``source``. Sync (no await before the lock is taken, so
        same-session commands commit in issue order). A Telegram DM's session key is only known
        after the off-loop topic recovery, so every command in that DM shares one chat-level key:
        a lobby-shaped and a threaded command that normalize to the same session must share a lock
        (Prism da07a87006ed). Elsewhere the raw source already is the session."""
        try:
            platform = getattr(getattr(source, "platform", None), "value", getattr(source, "platform", ""))
            if str(platform) == "telegram" and getattr(source, "chat_type", "") == "dm":
                return f"telegram-dm:{source.chat_id}"
            return self._session_key_for_source(source) or ""
        except Exception:
            return ""

    async def _send_model_switch_followup(self, source, text: str) -> None:
        try:
            adapter = self._delivery_adapter_for(source)
            if adapter is None or not getattr(source, "chat_id", None):
                logger.warning("model switch follow-up undeliverable (no adapter/chat): %s", text)
                return
            meta = None
            with contextlib.suppress(Exception):
                meta = self._thread_metadata_for_source(source)
            await adapter.send(str(source.chat_id), text, metadata=meta)
        except Exception:
            logger.warning("model switch follow-up send failed: %s", text, exc_info=True)

    def _record_switch_metrics(self, result, ctx: _ModelSwitchContext, source) -> None:
        """Slash dispatch does not install the routed profile's scope, so a multiplexed runner binds
        the owning home for the switch row and its switch_away friction."""
        from hermes_cli.observability.shared_metrics_events import record_model_switch
        from hermes_constants import reset_hermes_home_override, set_hermes_home_override

        home = None
        if getattr(getattr(self, "config", None), "multiplex_profiles", False):
            with contextlib.suppress(Exception):
                home = self._resolve_profile_home_for_source(source)
        session_id = None
        with contextlib.suppress(Exception):
            session_id = getattr(self._cached_agent_for(ctx.session_key), "session_id", None)
        token = set_hermes_home_override(str(home)) if home else None
        try:
            record_model_switch(
                from_provider=ctx.route_provider, to_provider=result.target_provider, surface="gateway",
                from_model=ctx.current_model, session_id=session_id)
        finally:
            if token is not None:
                reset_hermes_home_override(token)

    async def _commit_model_switch_locked(self, result, ctx: _ModelSwitchContext, *, source, picker: bool) -> str:
        one_turn = False if picker else ctx.one_turn
        from gateway.session_setting_commands import defer_local_model_pick, local_authority_live
        authority, live = local_authority_live(self, source)
        level = ""
        if live is not None:
            # A local session runs its frozen policy: the owner's canonical model mutation is the
            # only commit, landing at the next turn boundary (this command is the running turn).
            if one_turn:
                return t("gateway.model.error_prefix", error=t("gateway.model.err_once_local"))
            from hermes_constants import parse_reasoning_effort
            effort = (ctx.reasoning_effort or "").strip().lower()
            level = effort if parse_reasoning_effort(effort) is not None else ""
            from hermes_cli.reasoning_persistent import persistent_rejection
            if level and persistent_rejection(level, result.target_provider, result.new_model,
                                              result.base_url, result.api_mode) is not None:
                level = ""  # GPT-6.3 Astra's Persistent does not ride onto another route
            await asyncio.to_thread(defer_local_model_pick, authority, live, result, level)
            self._record_switch_metrics(result, ctx, source)
            global_error = None
            if ctx.persist_global:
                try:
                    await self._persist_ordered_model_config(result, ctx.config_path)
                except Exception as e:
                    logger.warning("Failed to persist model switch", exc_info=True)
                    global_error = t("gateway.model.err_config_not_updated", error=str(e) or type(e).__name__)
        else:
            error = self._switch_cached_agent_model(result, ctx, picker)
            if error is not None:
                return error
            self._record_switch_metrics(result, ctx, source)
            global_error = await self._record_model_switch(
                result, ctx, source=source, one_turn=one_turn, picker=picker)
        reply = await self._model_switch_confirmation(
            result, ctx, one_turn=one_turn, picker=picker, global_error=global_error,
        )
        if level:
            # Committed with the local pick: only the config write-through and the reply remain.
            saved = (ctx.persist_global and global_error is None
                     and self._save_gateway_config_key("agent.reasoning_effort", level))
            reply += "\n" + t("gateway.reasoning.set_global" if saved else "gateway.reasoning.set_session",
                              effort=level)
        elif ctx.reasoning_effort and not one_turn:
            # `/model X --reasoning <level>`: same applier as /reasoning, same scope as the pick.
            # The record step already evicted the cached agent, so the pin lands on the rebuild.
            from gateway.run import _platform_config_key
            reply += "\n" + self._apply_reasoning_selection(
                ctx.session_key, _platform_config_key(source.platform), ctx.reasoning_effort,
                persist_global=ctx.persist_global and global_error is None)
        return reply + ("\n" + t("gateway.model.local_next_turn") if live is not None else "")

    async def _send_model_picker(self, event: MessageEvent, source, adapter, session_key: str, listing_kwargs: dict, on_model_selected) -> bool:
        """Send the interactive /model picker; False when nothing was sent (text fallback). *source*
        is session-key-normalized so the picker's thread metadata lands where the next turn reads."""
        from hermes_cli.model_switch_providers import list_picker_providers
        # Uncapped: each adapter bounds its own rendering (Telegram pages, Discord 75, Slack 100) and
        # shows "N more" past it; a shared cap below those hid every model past #50 (#129260).
        try:  # off-loop: listing still reads config/disk cache synchronously (#41289)
            providers = await asyncio.to_thread(list_picker_providers, include_moa=True, **listing_kwargs)
        except Exception:
            providers = []
        if not providers:
            return False
        from gateway.approval_actor import opener_authority
        on_model_selected.prompt_authority = opener_authority(event)  # only its opener (or an admin) taps it
        result = await adapter.send_model_picker(
            chat_id=source.chat_id, providers=providers,
            current_model=listing_kwargs["current_model"],
            current_provider=listing_kwargs["current_provider"], session_key=session_key,
            on_model_selected=on_model_selected,
            metadata=self._thread_metadata_for_source(source, self._reply_anchor_for_event(event)),
        )
        return bool(result.success)

    async def _resolve_display_provider(self, profile_home) -> str:
        """Provider the ``/model`` listing should mark current when config.yaml has no ``model.provider``.

        The runtime resolver's auto-detect answer (env keys can out-rank a logged-in OAuth provider,
        #29285), never a placeholder: a funded OAuth login next to a dry API key must not display
        as the current route while the gateway bills the dry key (#136801). Off-loop — the detect
        reads config/env/auth store; under multiplex it runs inside the profile's scope so the
        env-key tier sees that profile's credentials."""
        from hermes_cli.auth import resolve_provider
        from hermes_cli.runtime_provider import resolve_requested_provider

        def _detect() -> str:
            # The turn's own request order (config, then HERMES_INFERENCE_PROVIDER, else auto),
            # resolved read-only: an env-pinned provider must be named, not auto-detect's pick.
            if profile_home is None:
                return resolve_provider(resolve_requested_provider())
            from gateway.run import _profile_runtime_scope
            with _profile_runtime_scope(profile_home):
                return resolve_provider(resolve_requested_provider())

        with contextlib.suppress(Exception):
            return await asyncio.to_thread(_detect)
        return ""

    async def _model_listing_reply(
        self, event: MessageEvent, ctx: _ModelSwitchContext, profile_home
    ) -> Optional[str]:
        """``/model`` with no args: interactive picker where supported, else the text list."""
        from hermes_cli.model_switch import list_authenticated_providers
        from hermes_cli.providers import get_label

        # Unset, empty or ``auto`` ``model.provider``: ``ctx.current_provider`` holds a placeholder
        # (``openrouter``, ``auto``, ``""``) — display the provider the resolver routes through instead.
        display_provider = ctx.current_provider
        if str(ctx.route_provider or "").strip().lower() in ("", "auto"):
            display_provider = await self._resolve_display_provider(profile_home) or display_provider
        listing_kwargs: dict[str, Any] = dict(
            current_provider=display_provider, current_base_url=ctx.current_base_url,
            current_model=ctx.current_model, user_providers=ctx.user_provs,
            custom_providers=ctx.custom_provs, excluded_providers=ctx.excluded_provs,
            # Chat `/model` is a read path: catalogs come from the disk cache and stale ones warm
            # in the background, and only the selected custom endpoint is probed live, so one
            # degraded provider can't stall the reply (#74003). Mirrors the GUI read path.
            non_blocking_catalogs=True, probe_custom_providers=False, probe_current_custom_provider=True,
        )
        adapter = self._delivery_adapter_for(ctx.source)
        if adapter is not None and getattr(type(adapter), "send_model_picker", None) is not None:
            async def _picker_switch(model_id: str, provider_slug: str) -> str:
                # The picker callback binds the raw event source (pre-normalization).
                result, error = await self._perform_model_switch(ctx, model_id, provider_slug, event.source)
                if error is not None:
                    return error
                return await self._commit_model_switch(result, ctx, source=event.source, picker=True)

            async def _on_model_selected(_chat_id: str, model_id: str, provider_slug: str) -> str:
                if profile_home is None:
                    return await _picker_switch(model_id, provider_slug)
                from gateway.run import _profile_runtime_scope
                with _profile_runtime_scope(profile_home):
                    return await _picker_switch(model_id, provider_slug)

            if await self._send_model_picker(event, ctx.source, adapter, ctx.session_key, listing_kwargs, _on_model_selected):
                return None  # Picker sent — adapter handles the response

        lines = [t("gateway.model.current_label", model=ctx.current_model or t("gateway.shared.unknown_value"),
                   provider=get_label(display_provider)), ""]
        try:  # off-loop: listing still reads config/disk cache synchronously (#41289)
            providers = await asyncio.to_thread(list_authenticated_providers, max_models=_TEXT_LISTING_MODELS, **listing_kwargs)
            lines.extend(_model_provider_listing_lines(providers))
        except Exception:
            pass
        lines.append(t("gateway.model.usage_switch_model"))
        lines.append(t("gateway.model.usage_switch_provider"))
        lines.append(t("gateway.model.usage_persist"))
        lines.append(t("gateway.model.usage_reset"))
        return "\n".join(lines)

    async def _model_selection_guard_reply(
        self, event: MessageEvent, ctx: _ModelSwitchContext, result
    ) -> tuple[bool, Optional[str]]:
        """Selection-guard confirmation for the typed path (pickers confirm via their own UI).

        The unified registry (cost + data-policy guards) runs off-loop — pricing lookups may hit
        models.dev on a cache miss. Returns ``(fired, reply)``; the reply is None when the platform
        rendered confirm buttons itself.
        """
        try:
            from hermes_cli.model_selection_guards import (
                combined_selection_warning, selection_context_for_agent)
            warning = await asyncio.to_thread(
                combined_selection_warning, result.new_model, provider=result.target_provider,
                base_url=result.base_url or ctx.current_base_url or "",
                api_key=switch_probe_key(result, ctx.current_api_key, ctx.current_base_url), model_info=result.model_info,
                selection_context=selection_context_for_agent(self._cached_agent_for(ctx.session_key)),
            )
        except Exception:
            warning = None
        if warning is None:
            return False, None

        async def _on_cost_confirm(choice: str) -> str:
            if choice == "cancel":
                return t("gateway.model.switch_cancelled", model=ctx.current_model or t("gateway.shared.unknown_value"))
            # "once" and "always" both proceed — selection guards have no persistent opt-out.
            return await self._commit_model_switch(result, ctx, source=ctx.source)

        _p = self._typed_command_prefix_for(event.source.platform)
        message = t("gateway.model.guard_confirm", title=warning.title, message=warning.message, prefix=_p)
        return True, await self._request_slash_confirm(
            event=event, command="model", title=warning.title, message=message, handler=_on_cost_confirm,
        )

    async def _handle_model_command(self, event: MessageEvent) -> Optional[str]:
        """Handle /model command — switch model. Taken under the switch lock BEFORE the first await so
        concurrent commands commit in issue order (see ``_model_switch_lock``).

        Logs one ``PHASE=model_cmd`` line per command; the first phase is the wait for this lock
        (gateway/model_cmd_timing.py, t_7fe48f0b)."""
        from hermes_cli.codex_runtime_switch import runtime_flag_args
        if (runtime_args := runtime_flag_args(event.get_command_args())) is not None:
            # The access gate admitted /model; the runtime write is its own ``model-runtime`` permission.
            if event.source is not None and (denied := self._check_slash_access(event.source, "model-runtime")):
                return denied
            return await self._handle_codex_runtime_command(event, args=runtime_args)
        timing = _mct.begin()  # phase lock_wait: a /model on any other session queues here
        exc: Optional[BaseException] = None
        render = getattr(event, "_model_selection_render", None)
        after_reply = getattr(event, "_inline_after_reply", None)
        _mct.annotate(path="callback" if render is not None
                      else "background" if getattr(event, "_model_cmd_delivery", None)
                      else "inline_bypass" if isinstance(after_reply, list) else "direct")
        try:
            async def operation():
                _mct.phase("config")
                return await self._handle_model_command_locked(event)
            return await self._owned_model_selection(
                event.source, operation, render=render,
                after_reply=after_reply if isinstance(after_reply, list) else None)
        except BaseException as e:
            exc = e
            raise
        finally:
            _mct.handler_finished(event, timing, exc)

    # _handle_model_command_locked lives in gateway/slash_commands.py (GatewaySlashCommandsMixin), which
    # precedes this mixin in GatewayRunner's MRO; the copy that sat here never ran (t_fabc3108).

    # ------------------------------------- agent-requested route change (session_model tool)

    def _agent_route_source(self, session_key: str):
        """The routing origin (SessionSource) of ``session_key``, or None: a COPY with the receiving
        bot's identity pinned (``_restored_source`` + ``replace_source``), so slash access and
        delivery follow the transport profile, never the runtime profile's heuristics."""
        from gateway.session_identity import replace_source

        store = getattr(self, "session_store", None)
        entry = None
        with contextlib.suppress(Exception):
            entry = store.entry_for(session_key) if store is not None else None
        if entry is None or getattr(entry, "origin", None) is None:
            return None
        return replace_source(self._restored_source(entry))

    def _preview_agent_model_switch(self, session_key: str, model_args: str):
        """Resolve ``/model <model_args>`` for ``session_key`` WITHOUT committing anything: the
        same parser, route inputs and resolver (``hermes_cli.model_switch.switch_model``) the
        typed handler uses. Returns ``(result, None)`` or ``(None, refusal_text)``, the refusal
        being the exact line ``/model`` replies with. Sync: call it off the event loop."""
        from gateway.run import _hermes_home
        from hermes_cli.model_switch import parse_model_switch_args, switch_model

        request = parse_model_switch_args(model_args)
        if request.errors:
            return None, f"❌ {request.error_messages()[0]}"
        source = self._agent_route_source(session_key)
        profile_home = None
        if source is not None and getattr(getattr(self, "config", None), "multiplex_profiles", False):
            profile_home = self._resolve_profile_home_for_source(source)
        ctx = _ModelSwitchContext(session_key=session_key, source=source,
                                  config_path=(profile_home or _hermes_home) / "config.yaml",
                                  persist_global=False)
        ctx.read_config()
        # The channel's full route, exactly as the typed handler reads it (endpoint and key included).
        from gateway.session_info_route import channel_override_route
        with contextlib.suppress(Exception):
            ch_model, ch_route, ch_forced = channel_override_route(
                self._serving_channel_config(source) if source is not None else None, source)
            ctx.current_model = ch_model or ctx.current_model
            if ch_route:
                ctx.current_provider = ch_route["provider"]
                ctx.current_base_url, ctx.current_api_key = ch_route.get("base_url") or "", ch_route.get("api_key") or ""
            elif ch_forced and ch_forced != ctx.current_provider:
                ctx.current_provider, ctx.current_base_url = ch_forced, ""
        ctx.apply_override(self._session_model_overrides.get(session_key, {}))
        live = None
        with contextlib.suppress(Exception):
            live = self._resident_agent_for(session_key)
        if live is not None:  # the live agent is the ground truth for what we switch FROM
            ctx.current_model = getattr(live, "model", None) or ctx.current_model
            ctx.current_provider = getattr(live, "provider", None) or ctx.current_provider
        skew_error = _model_switch_skew_guard()
        if skew_error:
            return None, skew_error
        result = switch_model(
            raw_input=request.target, current_provider=ctx.current_provider,
            current_model=ctx.current_model, current_base_url=ctx.current_base_url,
            current_api_key=ctx.current_api_key, is_global=False,
            explicit_provider=request.explicit_provider, user_providers=ctx.user_provs,
            custom_providers=ctx.custom_provs,
        )
        if not result.success:
            return None, t("gateway.model.error_prefix", error=result.error_message)
        return result, None

    async def _preview_agent_speed_switch(self, session_key: str, value: str, model_result=None) -> Optional[str]:
        """Gate ``/fast <value>`` for ``session_key`` WITHOUT committing anything: the refusal line
        the typed handler would reply with, or None. With ``model_result`` (a ``/model`` preview
        queued ahead of it) the verdict is the TARGET route's, so a model+speed request that the
        new route cannot serve is refused whole instead of landing the model alone."""
        selection = _FAST_SELECTIONS.get(value)
        if selection is None:
            return t("gateway.fast.unknown_arg", arg=value)
        tier = selection[0]
        if tier is None:
            return None  # normal: no tier is sent, nothing to gate
        if model_result is not None:
            from hermes_cli.models import fast_gate_base_url, resolve_fast_mode_capability

            verdict = resolve_fast_mode_capability(
                model=model_result.new_model, provider=model_result.target_provider,
                api_mode=model_result.api_mode, tier="ultrafast" if tier == "ultrafast" else None,
                base_url=fast_gate_base_url(model_result.target_provider, model_result.base_url))
            return None if verdict.supported else t("gateway.fast.route_unavailable", reason=verdict.reason)
        source = self._agent_route_source(session_key)
        if source is None:
            return "this session has no routing origin; ask the user to type /fast instead"
        ctx = await self._fast_route_context(source, session_key)
        if ctx is None:
            return t("gateway.fast.preference_unavailable", route="<unreadable>")
        return self._fast_selection_refusal(tier, False, ctx)

    def _queue_agent_route_request(self, session_key: str, commands: list, *, user_id: str = "",
                                   source=None) -> Optional[str]:
        """Run ``commands`` (``/model ... --session``, ``/reasoning <level>``, ``/fast <tier>``) through the typed
        handlers at this session's next turn boundary: as the adapter's post-delivery callback,
        after the running turn's reply is sent and before the next message is taken. The running
        turn keeps its model. Returns None when queued, else the refusal line. Call ON the loop.

        ``user_id`` is the user whose message opened this turn: the commands run as that user, under
        the same slash-command access policy as if they had typed them. ``source`` is given instead when
        another chat orders it (``_switch_agent_route_target``).

        One pending request per session: a later call in the same turn replaces the commands."""
        source = source or self._agent_route_source(session_key)
        if source is None:
            return "this session has no routing origin; ask the user to type /model instead"
        if user_id and str(getattr(source, "user_id", "") or "") != str(user_id):
            from gateway.session_identity import replace_source
            source = replace_source(source, user_id=str(user_id))  # keeps the pinned transport identity
        for text in commands:
            denied = self._check_slash_access(source, text.split()[0].lstrip("/"))
            if denied:
                return denied
        adapter = None
        with contextlib.suppress(Exception):
            adapter = self._delivery_adapter_for(source)
        if adapter is None or not hasattr(adapter, "register_post_delivery_callback"):
            return "this chat surface has no turn-boundary hook; ask the user to type /model instead"
        key = session_key
        with contextlib.suppress(Exception):
            key = adapter._source_session_key(source) or session_key
        active = getattr(adapter, "_active_sessions", {}).get(key)
        if active is None:
            return "no running turn for this session; ask the user to type /model instead"
        generation = getattr(active, "_hermes_run_generation", None)
        pending = self.__dict__.setdefault("_agent_route_requests", {})
        prior = pending.get(session_key)
        pending[session_key] = {"commands": list(commands), "generation": generation, "source": source}
        if prior is not None and prior.get("generation") == generation:
            return None  # the callback registered earlier this turn reads the new commands
        ctx = contextvars.copy_context()

        async def _apply() -> None:
            request = pending.pop(session_key, None)
            if not request:
                return
            await self._run_agent_route_commands(session_key, request["source"], list(request["commands"]))

        async def _after_delivery() -> None:
            # A fresh task: never the adapter's session task, so /model saves before it returns
            # instead of registering a second post-delivery callback that would never fire.
            await asyncio.create_task(_apply(), context=ctx)

        _after_delivery.post_delivery_timeout = 120.0  # a cold models.dev fetch can take 15 s
        adapter.register_post_delivery_callback(key, _after_delivery, generation=generation)
        return None

    async def _run_agent_route_commands(self, session_key: str, source, commands: list) -> dict:
        """Run typed ``/model``, ``/reasoning``, ``/fast`` texts through their handlers in order, posting each
        reply to ``source``'s chat. Returns ``{"replies", "landed"}``: ``landed`` names each ``/model`` and
        ``/reasoning`` whose handler wrote its setting (not one that only reads the same already)."""
        from gateway.platforms.event import MessageEvent, MessageType

        replies, landed = [], []

        def _stored(command: str):
            """The override ``command`` replaces: every commit writes a fresh dict."""
            if command == "/model":
                return self._session_model_overrides.get(session_key)
            return getattr(getattr(self._peek_session_state(session_key), "conversation", None),
                           "reasoning_override", None)

        async def _post(text) -> None:
            replies.append(str(text))
            await self._send_model_switch_followup(source, text)

        for i, text in enumerate(commands):
            event = MessageEvent(text=text, message_type=MessageType.COMMAND, source=source)
            command = text.split()[0]
            before = _stored(command)
            handler = (self._handle_model_command if command == "/model"
                       else self._handle_fast_command if command == "/fast"
                       else self._handle_reasoning_command)
            try:
                reply = await handler(event)
                if _stored(command) is not before:
                    landed.append(command)
            except Exception as exc:
                logger.warning("agent-requested %s failed: %s", command, exc, exc_info=True)
                reply = f"❌ {command} failed: {type(exc).__name__}"
            if reply:
                await _post(reply)
            rest = commands[i + 1:]
            # The switch did not land (a cost/guard confirmation is pending, or it failed): /reasoning
            # and /fast would then change the OLD route and outlive a cancel, so they do not run.
            if command == "/model" and rest and _stored(command) is before:
                await _post(f"⏸ Not applied: {', '.join(c.split()[0] for c in rest)} (the model switch has not "
                            "landed; ask again once it has).")
                break
        return {"replies": replies, "landed": landed}

    # ------------------------------------- the same change, ordered from another chat (t_7f192f9d)

    def _agent_route_target(self, caller_key: str, target: str, *, platform: str, user_id: str):
        """``(session_key, source, None)`` of the chat ``target`` names (a session key, or
        ``<platform>:<chat id>``) with the caller's sender as its user, or ``(None, None, refusal)``.

        Admins only: the sender must be LISTED as a slash-command admin of the target's scope
        (``allow_admin_from`` / ``group_allow_admin_from``) on the same platform (ids do not carry across).
        No list means nobody, unlike for a typed command. Whether the chat is served at all is
        ``_agent_route_target_refusal``."""
        from gateway.config import Platform
        from gateway.session_identity import replace_source
        from gateway.slash_access import policy_for_runner_source

        def refuse(why: str):
            return None, None, f"target '{target}' refused: {why}"

        def address(origin):
            """The id the short form names: a Discord thread is a channel of its own; a topic id elsewhere
            (Telegram) only means something inside its chat, so that session is named by its key."""
            if origin.platform == Platform.DISCORD:
                return str(origin.thread_id or origin.chat_id)
            return None if origin.thread_id else str(origin.chat_id)

        is_key = target.startswith("agent:")
        if is_key and target.split(":")[1:2] != caller_key.split(":")[1:2]:
            return refuse("it belongs to another profile's gateway; ask in a chat of that gateway.")
        name, _, chat_id = target.partition(":")
        if not is_key and not (name and chat_id):
            return refuse("name it as <platform>:<chat id> (discord:123...) or by its session key.")
        namespace = caller_key.split(":")[:2]
        entries = [e for e in self.session_store.snapshot_entries()
                   if getattr(e, "origin", None) is not None and e.session_key.split(":")[:2] == namespace
                   and (e.session_key == target if is_key else (
                       e.origin.platform.value == name.lower() and address(e.origin) == chat_id))]
        if not entries:
            return refuse("this gateway has no session for it (name a Telegram topic by its session key).")
        if not user_id:
            return refuse("this turn has no single sender to act for.")
        if entries[0].origin.platform.value != platform:
            return refuse(f"it is on {entries[0].origin.platform.value} and the request came from {platform}; "
                          "ask in a chat on the same platform.")
        for entry in entries:
            policy = policy_for_runner_source(self, self._restored_source(entry))
            if not (policy.enabled and policy.is_admin(user_id)):
                return refuse(f"only an admin listed in {platform} {policy.admin_key} may read or change another chat.")
        reachable = []
        for entry in entries:
            source = replace_source(self._restored_source(entry))
            if str(source.user_id or "") != user_id:
                if source.chat_type == "dm":
                    continue  # someone else's direct chat
                # The stored sender's own grants never pass to another user.
                source = replace_source(source, user_id=user_id, user_id_alt=None, user_name=None, is_bot=False,
                                        role_authorized=False, delivered_via_upstream_relay=False)
            if self._session_key_for_source(source) == entry.session_key:  # else /model would pin another session
                reachable.append((entry.session_key, source))
        if not reachable:
            return refuse("it is another user's session.")
        if len(reachable) > 1:
            return refuse("it has several sessions, name one: " + ", ".join(k for k, _s in reachable[:5]))
        return (*reachable[0], None)

    async def _agent_route_target_refusal(self, source) -> Optional[str]:
        """Why the adapter does not serve ``source``'s chat now (ignored or excluded: ``chat_refusal``), or None.
        Asked before a target is read or changed; an adapter that cannot answer refuses."""
        check = getattr(self._delivery_adapter_for(source), "chat_refusal", None)
        if check is None:
            return "that chat's platform is not connected here or cannot be switched from another chat."
        return await check(source)

    async def _switch_agent_route_target(self, session_key: str, source, commands: list) -> dict:
        """Run ``commands`` as one batch in another chat of this gateway: now when it is idle, holding its
        session guard as a typed command does, else at the end of its running turn
        (``_queue_agent_route_request``). ``{"refused"}``, ``{"queued"}`` or the batch's result."""
        from gateway.session_context import reset_session_vars

        reset_session_vars()  # this task's context is a copy of the CALLING chat's
        adapter = self._delivery_adapter_for(source)
        key = adapter._source_session_key(source)
        adapter._heal_stale_session_lock(key)
        active = adapter._active_sessions.get(key)
        if active is not None and getattr(active, "_hermes_run_generation", None) is not None:
            refused = self._queue_agent_route_request(session_key, commands, source=source)
            return {"refused": refused} if refused else {"queued": True}
        if active is not None or self._is_session_running(session_key):  # no turn end to hang the batch on
            return {"refused": "that chat is busy and not in a turn that can take this; nothing changed, ask again."}
        if adapter._session_task_is_stale(key):  # a finished owner would get the guard below healed away
            adapter._session_tasks.pop(key, None)
        guard = adapter._active_sessions[key] = asyncio.Event()
        try:
            return await self._run_agent_route_commands(session_key, source, commands)
        finally:
            if adapter._active_sessions.get(key) is guard:  # else a /stop or /new there took the session over
                # A held message starts its turn here: in a clean context, as from the adapter, never the caller's.
                await asyncio.create_task(adapter._drain_pending_after_session_command(key, guard),
                                          context=contextvars.Context())

    def _agent_route_status(self, session_key: str) -> dict:
        """What ``session_key`` runs and where each part comes from (session override, channel
        override, config default), plus any request queued for the next turn boundary."""
        from gateway.run import _load_gateway_config

        cfg: dict = {}
        with contextlib.suppress(Exception):
            cfg = _load_gateway_config() or {}
        model_cfg = cfg.get("model", {}) if isinstance(cfg, dict) else {}
        if isinstance(model_cfg, str):
            model_cfg = {"default": model_cfg}
        override = self._session_model_overrides.get(session_key) or {}
        channel = None
        with contextlib.suppress(Exception):
            channel = self._channel_override_for(self._agent_route_source(session_key))
        if override:
            model = {"model": override.get("model"), "provider": override.get("provider"),
                     "source": "session override (/model)"}
        elif channel is not None and (channel.model or channel.provider):
            model = {"model": channel.model or model_cfg.get("default"),
                     "provider": channel.provider or model_cfg.get("provider"),
                     "source": "channel_overrides"}
        else:
            model = {"model": model_cfg.get("default") or model_cfg.get("model"),
                     "provider": model_cfg.get("provider"), "source": "config default (model.default)"}
        live = None
        with contextlib.suppress(Exception):
            live = self._resident_agent_for(session_key)
        if live is not None:
            model["serving_now"] = {"model": getattr(live, "model", None), "provider": getattr(live, "provider", None)}
        state = None
        with contextlib.suppress(Exception):
            state = self._peek_session_state(session_key)
        rc = getattr(getattr(state, "conversation", None), "reasoning_override", None)
        effort_source = "session override (/reasoning)"
        if rc is None:
            effort_source = "config (agent.reasoning_effort / agent.reasoning_overrides)"
            with contextlib.suppress(Exception):
                rc = self._load_reasoning_config(model.get("model") or "")
        if rc is None:
            effort = {"effort": "medium", "source": "built-in default"}
        elif rc.get("enabled") is False:
            effort = {"effort": "none", "source": effort_source}
        else:
            effort = {"effort": rc.get("effort", "medium"), "source": effort_source}
        live_rc = getattr(live, "reasoning_config", None) if live is not None else None
        if isinstance(live_rc, dict):  # what the live agent object sends now
            effort["serving_now"] = "none" if live_rc.get("enabled") is False else live_rc.get("effort", "medium")
        status = {"model": model, "effort": effort, "speed": self._agent_speed_status(session_key, live)}
        pending = (self.__dict__.get("_agent_route_requests") or {}).get(session_key)
        if pending:
            status["queued_for_next_turn"] = list(pending["commands"])
        return status

    def _agent_speed_status(self, session_key: str, live=None) -> dict:
        """The session's /fast tier as the next turn resolves it, where it comes from, and what the
        resident agent sends now (its tier and the fast-mode request keys actually on the wire)."""
        from agent.fast_mode import effective_request_overrides, service_tier_word
        from gateway.session_state import SERVICE_TIER_UNSET

        tier, source = None, "config (agent.service_tier)"
        with contextlib.suppress(Exception):
            tier = self._resolve_session_service_tier(session_key=session_key)
            state = self._peek_session_state(session_key)
            override = getattr(getattr(state, "conversation", None), "service_tier_override", SERVICE_TIER_UNSET)
            if override is not SERVICE_TIER_UNSET or session_key in self._persisted_session_service_tiers():
                source = "session override (/fast)"
        speed = {"speed": service_tier_word(tier), "source": source}
        if live is not None:
            # The request builder's view: an open Auto window adds the tier per request.
            sent = {k: v for k, v in effective_request_overrides(live).items()
                    if k in ("service_tier", "speed")}
            speed["serving_now"] = {"speed": service_tier_word(getattr(live, "service_tier", None)),
                                    "request_overrides": sent}
        return speed

    def _channel_default_route(self, source, config_path) -> tuple[str, str]:
        """``(model, provider)`` this chat runs with no session override: channel_overrides, else the
        owning profile's config.yaml (read from *config_path*: slash dispatch runs outside the routed
        profile's scope on a multiplexed runner)."""
        from gateway.run import _load_gateway_config, _resolve_gateway_model
        cfg = _load_gateway_config(config_path=config_path) or {}
        model_cfg = cfg.get("model")
        provider = str(model_cfg.get("provider") or "") if isinstance(model_cfg, dict) else ""
        channel = self._channel_override_for(source)
        if channel is not None and channel.model:
            return channel.model, channel.provider or ""
        return _resolve_gateway_model(cfg), "" if provider.lower() == "auto" else provider

    async def _handle_model_reset(self, event: MessageEvent, ctx: _ModelSwitchContext) -> Optional[str]:
        """``/model reset``: drop this session's /model override (memory, store and any armed
        ``--once`` restore) so the next turn resolves channel_overrides > config.yaml again. The
        transcript is kept; before this the only way off a persisted override was ``/new``."""
        source, session_key = ctx.source, ctx.session_key
        default_model, default_provider = await asyncio.to_thread(
            self._channel_default_route, source, ctx.config_path)
        from gateway.session_setting_commands import local_authority_live
        if local_authority_live(self, source)[1] is not None:
            # A local session runs a frozen policy with no override tier: reset is a session-scoped
            # pick of the configured default, committed by the owner like any typed /model.
            ctx.persist_global = False
            result, error = await self._perform_model_switch(ctx, default_model, default_provider, source)
            if error is not None:
                return error
            return await self._commit_model_switch_locked(result, ctx, source=source, picker=False)
        # A restart leaves the persisted override unloaded until first use: load it, or the reply
        # says "none active" while the store resurrects it on the next message.
        await asyncio.to_thread(self._rehydrate_session_model_override, session_key)
        previous = self._session_model_overrides.pop(session_key, None)
        if (_otr_state := self._peek_session_state(session_key)) is not None:
            _otr_state.conversation.one_turn_restore = None
        try:
            await self.async_session_store.set_model_override(session_key, None)
        except Exception:
            logger.warning("Failed to clear persisted session model override", exc_info=True)
        shown = default_model or t("gateway.shared.unknown_value")
        if previous is None:
            return t("gateway.model.reset_none", model=shown)
        from hermes_cli.model_switch import format_model_for_display
        _store = getattr(self, "persistence", None)
        if _store is not None:  # the dashboard's session-model column (#34850)
            try:
                entry = await self.async_session_store.get_or_create_session(source)
                await _store.aio.sessions.update_model(entry.session_id, default_model, provider=default_provider or None)
            except Exception:
                logger.debug("Failed to persist model reset to DB", exc_info=True)
        # No model-facing note (fork): the per-call route note (agent/route_identity.py) tells the
        # model what actually serves.
        self._evict_cached_agent(session_key)  # next turn builds from the default route
        return t("gateway.model.reset_done", model=format_model_for_display(shown))

    # -------------------------------------------------- usage-window limit: one-tap switch

    def _schedule_usage_limit_offer(self, event: MessageEvent, limit: dict, *, session_key: str = "",
                                    generation: Optional[int] = None) -> None:
        """After a usage-window refusal's reply: offer the plan's recommended model as a button where the
        platform already has quick-choice buttons, else one line of text.

        Runs as the adapter's post-delivery callback, so the offer always lands under the reply (the reply
        is sent after this turn returns). The tap switches this session only (never the default) and
        re-sends the refused message, like /retry. No credits button in a chat: anyone in the room could
        spend the owner's credits, so the Portal is named instead. Hermes never switches on its own."""
        try:
            adapter = self._delivery_adapter_for(event.source) if event.source is not None else None
            register = getattr(adapter, "register_post_delivery_callback", None)
            if session_key and callable(register):
                register(session_key, lambda: self._offer_usage_limit_switch(event, limit, generation),
                         generation=generation)
                return
            self._track_background_task(self._offer_usage_limit_switch(event, limit, generation))
        except Exception:
            logger.debug("usage-limit offer scheduling failed", exc_info=True)

    async def _offer_usage_limit_switch(self, event: MessageEvent, limit: dict,
                                        generation: Optional[int] = None) -> None:
        from agent.plan_limits import limit_next_steps_from_payload
        try:
            suggestions = [s for s in (limit.get("suggestions") or []) if isinstance(s, dict) and s.get("model")]
            source = event.source
            if source is None:
                return
            prefix = self._typed_command_prefix_for(source.platform)
            adapter = self._delivery_adapter_for(source)
            session_key = self._session_key_for_source(source)
            if suggestions and adapter is not None and getattr(type(adapter), "send_choice_picker", None) is not None:
                async def _on_choice(_chat_id: str, value: str) -> str:
                    if generation is not None and self._usage_limit_offer_is_stale(session_key, generation):
                        # A newer turn ran since the refusal: /retry would re-run that one, not the refused one.
                        return t("platform.discord.picker.choice_expired")
                    return await self._accept_usage_limit_switch(
                        event, value, offer=None if generation is None else (session_key, generation))

                choices = [{"value": str(s["model"]),
                            "label": t("gateway.usage_limit.switch_choice", model=str(s.get("label") or s["model"]),
                                       note=str(s.get("note") or "")),
                            "is_current": False} for s in suggestions]
                if await self._try_send_choice_picker(
                        event, session_key, title=t("gateway.usage_limit.picker_title"), choices=choices,
                        on_choice_selected=_on_choice):
                    return
            text = limit_next_steps_from_payload(limit, model_command=f"{prefix}model", topup_command=None, portal=True)
            if adapter is not None and text:
                await adapter.send(source.chat_id, text, metadata=self._reply_metadata(event))
        except Exception:
            logger.debug("usage-limit offer failed", exc_info=True)

    def _usage_limit_offer_is_stale(self, session_key: str, generation: int) -> bool:
        """True once the session has started a newer run than the refused one. Fails open (not stale)."""
        try:
            return int(self._session_state(session_key).persistent.run_generation) != int(generation)
        except (AttributeError, KeyError, TypeError, ValueError):
            return False

    async def _accept_usage_limit_switch(self, event: MessageEvent, model_id: str, *,
                                         offer: Optional[tuple[str, int]] = None) -> str:
        """The tap: switch this session to *model_id* on Nous, then re-send the refused message.
        ``offer`` is the refused turn's ``(session_key, run_generation)``."""
        from gateway.run import _hermes_home
        source = await asyncio.to_thread(self._normalize_source_for_session_key, event.source)
        session_key = self._session_key_for_source(source)
        profile_home = None
        if getattr(getattr(self, "config", None), "multiplex_profiles", False):
            profile_home = self._resolve_profile_home_for_source(event.source)
        ctx = _ModelSwitchContext(session_key=session_key, source=source,
                                  config_path=(profile_home or _hermes_home) / "config.yaml", persist_global=False)

        async def _switch() -> str:
            ctx.read_config()
            ctx.apply_override(self._session_model_overrides.get(session_key, {}))
            result, error = await self._perform_model_switch(ctx, model_id, "nous", event.source)
            if error is not None:
                return error
            return await self._commit_model_switch(result, ctx, source=event.source, picker=True)

        before = self._session_model_overrides.get(session_key)
        if profile_home is None:
            reply = await _switch()
        else:
            from gateway.run import _profile_runtime_scope
            with _profile_runtime_scope(profile_home):
                reply = await _switch()
        after = self._session_model_overrides.get(session_key)
        switched = after is not None and after is not before and after.get("provider") == "nous"
        if switched:
            # Only after the switch landed (an error reply leaves the override unchanged). Exactly a typed /retry from the same sender (rewinds the refused turn, runs the message
            # again, and the adapter delivers the reply). Called directly, the re-run's reply would be
            # returned to nobody.
            self._track_background_task(self._dispatch_usage_limit_retry(event, offer))
        return reply

    async def _dispatch_usage_limit_retry(self, event: MessageEvent, offer: Optional[tuple[str, int]] = None) -> None:
        from gateway.platforms.event import MessageType
        adapter = self._delivery_adapter_for(event.source)
        # Re-checked here, with no await before the /retry: the switch awaited model resolution, and a
        # turn that ran meanwhile is what /retry would rewind. The switch itself stands.
        if adapter is None or (offer is not None and self._usage_limit_offer_is_stale(*offer)):
            return
        try:
            await adapter.handle_message(MessageEvent(
                text="/retry", message_type=MessageType.TEXT, source=event.source,
                raw_message=event.raw_message, channel_prompt=event.channel_prompt))
        except Exception:
            logger.debug("usage-limit retry dispatch failed", exc_info=True)

    # -------------------------------------------------- /codex-runtime, /personality

    async def _handle_codex_runtime_command(self, event: MessageEvent, args: Optional[str] = None) -> str:
        """Handle /codex-runtime and ``/model --runtime`` (``args`` = what follows the flag); a real change
        evicts the cached agent so the new api_mode applies on the next message (avoids prompt-cache
        invalidation mid-session)."""
        from hermes_cli import codex_runtime_switch as crs

        if args is None:
            args = event.get_command_args() if event else ""
        new_value, errors = crs.parse_args(args.strip())
        if errors:
            return "❌ " + "\n❌ ".join(errors)
        try:
            from hermes_cli.config import load_config, save_config
        except Exception as exc:
            return t("gateway.codex_runtime.config_load_failed", error=exc)
        result = crs.apply(
            load_config(), new_value, persist_callback=(save_config if new_value is not None else None),
        )
        if result.success and new_value is not None and result.requires_new_session:
            try:
                self._evict_cached_agent(self._session_key_for_source(event.source))
            except Exception:
                logger.debug("could not evict cached agent after codex-runtime change", exc_info=True)
        return f"{'✓' if result.success else '✗'} {result.message}"

    async def _handle_personality_command(self, event: MessageEvent) -> str:
        """Handle /personality — list or set a personality (hermes_cli.personality owns the state)."""
        from gateway.run import _load_gateway_config
        from hermes_cli.personality import (
            active_personality_name,
            available_personalities,
            describe_personality,
            persist_personality,
            resolve_personality,
        )

        args = event.get_command_args().strip()
        try:
            config = _load_gateway_config()
        except Exception:
            config = {}
        personalities = available_personalities(config)
        if not args:
            current = active_personality_name(config)
            lines = [t("gateway.personality.header"), t("gateway.personality.none_option")]
            for name, prompt in personalities.items():
                marker = " ✓" if name == current else ""
                lines.append(
                    t("gateway.personality.item", name=f"{name}{marker}", preview=describe_personality(prompt))
                )
            lines.append(t("gateway.personality.usage"))
            return "\n".join(lines)
        try:
            name, _new_prompt = resolve_personality(args, config)
        except ValueError:
            available = "`none`, " + ", ".join(f"`{n}`" for n in personalities)
            return t("gateway.personality.unknown", name=args.lower(), available=available)
        # Persists the selection only (never agent.system_prompt, a user-owned overlay) into the
        # routed profile's config.yaml; the next turn re-resolves the prompt — no process-global state.
        if not persist_personality(name):
            return t("gateway.personality.save_failed", error=t("gateway.personality.err_config_write"))
        if not name:
            return t("gateway.personality.cleared")
        return t("gateway.personality.set_to", name=name)

    # ----------------------------------------------------------- /reasoning, /fast

    def _save_gateway_config_key(self, key_path: str, value) -> bool:
        """Save a dot-separated key to config.yaml (shared by /reasoning, /fast and their pickers)."""
        from gateway.slash_commands import _nested_dict
        from gateway.run import _gateway_config_home
        from hermes_cli.config import read_user_config_raw
        config_path = _gateway_config_home() / "config.yaml"
        try:
            user_config = read_user_config_raw(config_path)  # raw: never persist merged defaults
            *parents, leaf = key_path.split(".")
            _nested_dict(user_config, *parents)[leaf] = value
            atomic_config_write(config_path, user_config)
            return True
        except Exception as e:
            logger.error("Failed to save config key %s: %s", key_path, e)
            return False

    def _set_reasoning_override(self, session_key: str, value) -> None:
        """Store (or clear with None) the session reasoning override and drop the cached agent."""
        self._set_session_reasoning_override(session_key, value)
        self._evict_cached_agent(session_key)

    def _reasoning_route(self, session_key: str) -> tuple:
        """``(provider, model, api_mode, base_url)`` this session's /reasoning applies to: the session
        /model override over config.yaml's model block (fail-open on config read errors)."""
        from gateway.run import _load_gateway_config
        from hermes_cli.codex_runtime_switch import get_current_runtime
        _session_route = ((getattr(self, "_session_model_overrides", {}) or {}).get(session_key) or {})
        _model_cfg = {}
        with contextlib.suppress(Exception):
            _model_cfg = _load_gateway_config(config_path=getattr(self, "config_path", None)).get("model", {}) or {}
        if not isinstance(_model_cfg, dict):
            _model_cfg = {}
        return (
            _session_route.get("provider") or _model_cfg.get("provider"),
            _session_route.get("model") or _model_cfg.get("default") or _model_cfg.get("model"),
            _session_route.get("api_mode") or get_current_runtime({"model": _model_cfg}),
            _session_route.get("base_url") if _session_route else _model_cfg.get("base_url"),
        )

    def _apply_reasoning_selection(
        self, session_key: str, platform_key: str, value: str, persist_global: bool = False, source=None,
        route=None, *, resolved_route=None,
    ) -> str:
        """Apply a /reasoning argument (typed or picked) and return the reply. ``persistent`` goes through the
        fork's own gate (session only, ``source``'s right and ``route``; t_470c9456), which an app pick's
        ``resolved_route`` alone never satisfies."""
        from hermes_constants import canonical_reasoning_word, parse_reasoning_effort

        value = canonical_reasoning_word((value or "").strip().lower())
        from gateway.session_setting_commands import local_live_for_route
        live = local_live_for_route(self, session_key)
        show = _REASONING_DISPLAY_TOGGLES.get(value)
        if show is not None:  # per-platform display toggle
            self._show_reasoning = show
            if live is not None:
                live.show_reasoning = show  # what this local session's viewers stream (config.get show_reasoning)
            self._save_gateway_config_key(f"display.platforms.{platform_key}.show_reasoning", show)
            key = "gateway.reasoning.display_set_on" if show else "gateway.reasoning.display_set_off"
            return t(key, platform=platform_key)
        if value == "reset":
            if persist_global:
                return t("gateway.reasoning.reset_global_unsupported")
            self._set_session_reasoning_override(session_key, None)
            self._reasoning_config = self._load_reasoning_config()
            self._evict_cached_agent(session_key)
            return t("gateway.reasoning.reset_done")

        if value == "persistent":
            return self._apply_persistent_selection(session_key, persist_global, source=source, route=route)
        parsed = parse_reasoning_effort(value)
        if parsed is None:
            return t("gateway.reasoning.unknown_arg", arg=value)
        self._reasoning_config = parsed
        if persist_global:
            if self._save_gateway_config_key("agent.reasoning_effort", value):
                # A local session runs its frozen level, not config.yaml's: it takes the level too.
                self._set_reasoning_override(session_key, parsed if live is not None else None)
                return t("gateway.reasoning.set_global", effort=value)
            self._set_reasoning_override(session_key, parsed)
            return t("gateway.reasoning.set_global_save_failed", effort=value)
        self._set_reasoning_override(session_key, parsed)
        return t("gateway.reasoning.set_session", effort=value)

    async def _resolve_persistent_route(self, source, session_key: str):
        """``(model, runtime)`` the session's next turn resolves (``_resolve_session_agent_runtime``, the turn
        runner's own call), or the exception it raised. Off the event loop: resolution can refresh credentials
        over the network."""
        try:
            return await asyncio.to_thread(self._resolve_session_agent_runtime, source=source,
                                           session_key=session_key, background=True, refuse_fallback=True)
        except Exception as exc:
            logger.info("persistent reasoning: route resolution refused for %s: %s", session_key, type(exc).__name__)
            return exc

    def _apply_persistent_selection(self, session_key: str, persist_global: bool, source=None, route=None) -> str:
        """``/reasoning persistent``: a session override on a proven route only (t_470c9456). ``route`` is what
        :meth:`_resolve_persistent_route` resolved for the session's next turn; it is checked with the mode's
        session App Server switch applied. Refusals leave the session unchanged; ``--global`` is always refused
        so no config, cron, worker or default carries it."""
        from agent import persistent_reasoning as pr

        if persist_global:
            return ("⚠️ `/reasoning persistent` is session only: `--global` is refused, so no config, cron, "
                    "worker or default can carry it. Session reasoning unchanged.")
        # The mode runs turns on the native Codex App Server: it needs the same right as `/codex-runtime`.
        if source is None or self._check_slash_access(source, "codex-runtime") is not None:
            return ("⚠️ Persistent reasoning refused: it runs this session on the Codex App Server, which needs "
                    "permission for `/codex-runtime` (type `/reasoning persistent` as a user allowed it). "
                    "Session reasoning unchanged.")
        if not isinstance(route, tuple):
            # Fixed text: the resolver's exception can carry a URL or credential detail (Prism 7c887bfdc925).
            return ("⚠️ Persistent reasoning refused: this session's primary route could not be resolved without a "
                    "fallback. Session reasoning unchanged.")
        model, runtime = route
        provider = runtime.get("provider")
        verdict = pr.selection_verdict(provider, model, api_mode=runtime.get("api_mode"), base_url=runtime.get("base_url"))
        if not verdict.supported:
            return f"⚠️ Persistent reasoning refused: {verdict.reason}. Session reasoning unchanged."
        self._set_reasoning_override(session_key, pr.persistent_config())
        return (f"🧠 ✓ Reasoning set to `{pr.display_label()}` on `{provider}/{model}` ({verdict.reason}).\n"
                "_(takes effect on next message; `/reasoning medium` turns it off)_")

    async def _try_send_choice_picker(
        self, event: MessageEvent, session_key: str, title: str, choices: list, on_choice_selected,
    ) -> bool:
        """Send an interactive choice picker when the adapter *type* supports it (the /model gate);
        a failed send returns False (text fallback) instead of erroring."""
        adapter = self._delivery_adapter_for(event.source)
        if adapter is None or getattr(type(adapter), "send_choice_picker", None) is None:
            return False
        from gateway.approval_actor import opener_authority
        on_choice_selected.prompt_authority = opener_authority(event)  # only its opener (or an admin) taps it
        try:
            result = await adapter.send_choice_picker(
                chat_id=event.source.chat_id, title=title, choices=choices, session_key=session_key,
                on_choice_selected=on_choice_selected, metadata=self._reply_metadata(event),
            )
            return bool(getattr(result, "success", False))
        except Exception as e:
            logger.warning("send_choice_picker failed, falling back to text: %s", e)
            return False

    async def _handle_reasoning_command(self, event: MessageEvent) -> Optional[str]:
        """Handle /reasoning command — manage reasoning effort and display toggle."""
        from gateway.run import _platform_config_key

        raw_args = event.get_command_args().strip()
        args, persist_global = self._parse_reasoning_command_args(raw_args)
        profile_home = None
        if getattr(getattr(self, "config", None), "multiplex_profiles", False):
            profile_home = self._resolve_profile_home_for_source(event.source)
        # Normalize (Telegram DM topic recovery) so the override key matches the next turn's.
        # See #30479.
        _reasoning_source = await asyncio.to_thread(self._normalize_source_for_session_key, event.source)
        session_key = self._session_key_for_source(_reasoning_source)
        self._show_reasoning = self._load_show_reasoning()
        from gateway.session_setting_commands import local_live
        if (_live := local_live(self, event.source)) is not None:
            self._show_reasoning = getattr(_live, "show_reasoning", None) is True
        # Effective model (session /model override wins) so per-model reasoning_overrides display.
        _session_model = str(
            ((getattr(self, "_session_model_overrides", {}) or {}).get(session_key) or {}).get("model") or ""
        )
        self._reasoning_config = self._resolve_session_reasoning_config(
            source=event.source, session_key=session_key, model=_session_model,
        )
        platform_key = _platform_config_key(event.source.platform)

        # Deliberate /reasoning switches post ONE channel-visible announce line (P2 reasoning-only
        # change announce, gateway/run.py::_announce_switch): capture the resolved label before and
        # after the applier so a no-op (same label) stays silent.
        async def _apply_and_announce(value: str) -> str:
            _old_effort = self._resolved_effort_label(source=event.source, session_key=session_key)
            route = None
            if (value or "").strip().lower() == "persistent" and not persist_global:
                route = await self._resolve_persistent_route(_reasoning_source, session_key)  # off the loop
            reply = self._apply_reasoning_selection(session_key, platform_key, value, persist_global=persist_global,
                                                    source=_reasoning_source, route=route)
            _new_effort = self._resolved_effort_label(source=event.source, session_key=session_key)
            await self._announce_switch(event.source, "Reasoning", _old_effort, _new_effort)
            return reply

        if args:  # typed path — same applier the picker uses
            return await _apply_and_announce(args)
        rc = self._reasoning_config
        # Labels tell the truth about the route: a Hermes-internal step (``ultra``) that the wire
        # clamps is shown as "ultra (sends max on this route)" instead of a distinct level (#61634).
        from agent.reasoning_effort import effort_display_label, offered_effort_levels
        _route = self._reasoning_route(session_key)
        if rc is None:
            level, current_effort = t("gateway.reasoning.level_default"), "medium"
        elif rc.get("enabled") is False:
            level, current_effort = t("gateway.reasoning.level_disabled"), "none"
        elif rc.get("persistent") is True:
            from agent.persistent_reasoning import PERSISTENT, display_label
            level, current_effort = display_label(), PERSISTENT
        else:
            current_effort = rc.get("effort", "medium")
            level = effort_display_label(current_effort, *_route)
        _levels = offered_effort_levels(_route[0], _route[1], _route[3], _route[2])
        display_state = t("gateway.reasoning.display_on") if self._show_reasoning else t("gateway.reasoning.display_off")
        _rs_state = self._peek_session_state(session_key)
        has_session_override = _rs_state is not None and _rs_state.conversation.reasoning_override is not None
        scope = t("gateway.reasoning.scope_session") if has_session_override else t("gateway.reasoning.scope_global")

        async def _on_reasoning_choice(_chat_id: str, value: str) -> str:
            if profile_home is None:
                return await _apply_and_announce(value)
            # Picker taps arrive after the command's profile scope has exited.
            from gateway.run import _profile_runtime_scope
            with _profile_runtime_scope(profile_home):
                return await _apply_and_announce(value)

        picker_sent = await self._try_send_choice_picker(
            event,
            session_key,
            title=t("gateway.reasoning.picker_title", level=level, scope=scope, display=display_state),
            choices=[
                {"value": "none", "label": t("gateway.reasoning.choice_none"), "is_current": current_effort == "none"},
                *({"value": lv, "label": effort_display_label(lv, *_route), "is_current": lv == current_effort}
                  for lv in _levels[1:]),
                *({"value": v, "label": t(f"gateway.reasoning.choice_{v}"), "is_current": False}
                  # `reset` clears the session override, which --global refuses as unsupported.
                  for v in (("show", "hide") if persist_global else ("reset", "show", "hide"))),
            ],
            on_choice_selected=_on_reasoning_choice,
        )
        if picker_sent:
            return None  # Picker sent — adapter handles the response
        return t("gateway.reasoning.status", level=level, scope=scope, display=display_state,
                 levels="|".join(_levels))

    def _apply_fast_selection(self, session_key: str, value: str, persist: bool, ctx: dict) -> str:
        """Apply a /fast argument (typed or picked) and return the reply.

        Session-scoped by default and durably persisted (gateway_session_tiers.yaml); ``persist``
        (``--global``) writes agent.service_tier. ``ctx`` is ``_fast_route_context``: the reply names
        the resolved Fast family. Typed arguments and picker taps share the same route gate.
        """
        selection = _FAST_SELECTIONS.get(value)
        if selection is None:
            return t("gateway.fast.unknown_arg", arg=value)
        tier, saved_value, label_key = selection
        if tier is not None:
            refusal = self._fast_selection_refusal(tier, persist, ctx)
            if refusal:
                return refusal
        label = t(label_key) if label_key else value.upper()
        family_label = t(f"gateway.fast.family_{self._fast_verdict(tier, persist, ctx).family}")
        self._service_tier = tier
        from gateway.session_setting_commands import local_live_for_route
        if persist:
            if self._save_gateway_config_key("agent.service_tier", saved_value):
                # Global wins: drop this session's override, in memory and on disk. A failed disk clear
                # would let the old session tier win again after a restart, so it is not "saved".
                if self._persist_session_service_tier(session_key, None, clear=True):
                    if local_live_for_route(self, session_key) is not None:
                        # A local session runs its frozen tier, not config.yaml's: it takes the tier too.
                        self._set_session_service_tier_override(session_key, tier)
                    else:
                        self._set_session_service_tier_override(session_key, None, clear=True)
                    self._evict_cached_agent(session_key)
                    return t("gateway.fast.route_saved", family=family_label, label=label)
            # Config write (or the session-tier clear) failed: fall back to the session override (an existing one would otherwise
            # win on the next resolve), in memory only. ``self._service_tier`` is runner state, so the
            # change is honestly gateway-process-wide until restart, NOT this-session-only.
            self._set_session_service_tier_override(session_key, tier)
            self._evict_cached_agent(session_key)
            return t("gateway.fast.route_session_only", family=family_label, label=label)
        # Session override, durably persisted so it survives a restart. A persistence failure keeps
        # the in-memory override live, but the change is then honestly process-wide until restart.
        self._set_session_service_tier_override(session_key, tier)
        self._evict_cached_agent(session_key)
        if self._persist_session_service_tier(session_key, tier):
            return t("gateway.fast.route_saved", family=family_label, label=label)
        return t("gateway.fast.route_session_only", family=family_label, label=label)

    def _fast_selection_refusal(self, tier: str, persist: bool, ctx: dict) -> Optional[str]:
        """Why a Fast tier cannot be enabled, or None (priority/auto/cold use the base verdict,
        ultrafast its own). ``--global`` gates on the configured gateway route, where the persisted
        default applies; a session toggle gates on the session's resolved route."""
        verdict = self._fast_verdict(tier, persist, ctx)
        if persist:
            if verdict.supported:
                return None
            if tier == "ultrafast":
                return t("gateway.fast.route_unavailable", reason=verdict.reason)
            return t("gateway.fast.not_supported")
        if ctx["persisted_preference"] and ctx["preference_unavailable"]:
            return t("gateway.fast.preference_unavailable", route=ctx["route"])
        if not verdict.supported:
            return t("gateway.fast.route_unavailable", reason=verdict.reason)
        return None

    def _fast_verdict(self, tier: Optional[str], persist: bool, ctx: dict):
        """The Fast capability a selection applies to: the configured gateway route for ``--global``
        (where agent.service_tier takes effect), else the session's resolved route."""
        ultra = tier == "ultrafast"
        if not persist:
            return ctx["ultrafast_capability"] if ultra else ctx["capability"]
        from gateway.run import _resolve_gateway_model
        from hermes_cli.models import resolve_fast_mode_capability_for_configured_route

        _, provider, api_mode = self._configured_route_identity(ctx["user_config"])
        model = _resolve_gateway_model(ctx["user_config"])
        base_url = ctx.get("configured_cpa_base_url")
        if base_url is False:
            return self._fast_cpa_indeterminate(f"{provider}/{model or '<unset>'}")
        if ultra and ctx.get("configured_ultrafast_denied"):
            return self._fast_account_refusal(f"{provider}/{model or '<unset>'}")
        return resolve_fast_mode_capability_for_configured_route(
            model=model, provider=provider, api_mode=api_mode, tier="ultrafast" if ultra else None,
            base_url=base_url,
        )

    async def _fast_route_context(self, source, session_key: str) -> Optional[dict]:
        """Resolve the session's route (persisted session preference > channel > config) and its
        Fast verdicts without checking out credentials; None when the persisted route is unreadable."""
        from gateway.run import _load_gateway_config
        from hermes_cli.models import resolve_fast_mode_capability

        user_config = _load_gateway_config()
        lookup = await asyncio.to_thread(self._persisted_session_route_identity, session_key)
        if lookup.state == "unavailable":
            return None
        model, provider, api_mode = self._resolve_configured_session_route_identity(
            source=source, session_key=session_key, user_config=user_config,
            persisted_route_lookup=lookup,
        )
        route = f"{provider or '<unknown>'}/{model or '<unset>'}"
        base_url = None
        if str(provider or "").strip().lower() == "cpa":
            # cpa's verdict is bound to the endpoint the session's turns actually use: read it from
            # the turn's own resolver, never the global config the session may override (t_73729dda).
            base_url = await asyncio.to_thread(
                self._fast_session_cpa_endpoint, source, session_key, user_config, lookup, model)
        if base_url is False:
            capability = ultrafast_capability = self._fast_cpa_indeterminate(route)
        else:
            capability = resolve_fast_mode_capability(
                model=model, provider=provider, api_mode=api_mode, base_url=base_url)
            ultrafast_capability = resolve_fast_mode_capability(
                model=model, provider=provider, api_mode=api_mode, tier="ultrafast", base_url=base_url)
        configured_model, configured_provider = None, self._configured_route_identity(user_config)[1]
        with contextlib.suppress(Exception):
            from gateway.run import _resolve_gateway_model
            configured_model = _resolve_gateway_model(user_config)
        # Upstream: ChatGPT accepts ``ultrafast`` from a plan without it and silently serves the default
        # tier, so the account's own Codex catalogue decides. Unknown never refuses.
        if ultrafast_capability.supported and await asyncio.to_thread(
                self._fast_codex_account_denies_ultrafast, model, provider, base_url, session_key):
            ultrafast_capability = self._fast_account_refusal(route)
        configured_ultrafast_denied = await asyncio.to_thread(
            self._fast_codex_account_denies_ultrafast, configured_model, configured_provider, None, None)
        configured_cpa_base_url = None
        if str(self._configured_route_identity(user_config)[1] or "").strip().lower() == "cpa":
            # `--global` and the picker judge the configured route: its endpoint comes from the same
            # default-route resolver a turn without a session override uses.
            configured_cpa_base_url = await asyncio.to_thread(self._fast_configured_cpa_endpoint)
        logger.debug("Fast capability route=%s api_mode=%s family=%s supported=%s",
                     route, api_mode or "", capability.family, capability.supported)
        return {
            "configured_cpa_base_url": configured_cpa_base_url,
            "configured_ultrafast_denied": configured_ultrafast_denied,
            "user_config": user_config,
            "capability": capability,
            "ultrafast_capability": ultrafast_capability,
            "route": route,
            "persisted_preference": lookup.identity,
            "preference_unavailable": session_key in getattr(self, "_session_model_override_unavailable", set()),
        }

    def _fast_session_cpa_endpoint(self, source, session_key: str, user_config: dict, lookup, model):
        """The base_url this session's next turn sends cpa requests to, from the turn's own route
        resolver (session /model override > channel > config). False when it cannot be proven: the
        resolve fails, it used a fallback (even one whose provider, model and endpoint match the
        primary), or it lands on another provider or model."""
        try:
            resolved_model, runtime, origin = self._resolve_session_agent_runtime(
                source=source, session_key=session_key, user_config=user_config,
                persisted_route_lookup=lookup, background=True, with_origin=True)
        except Exception:
            logger.debug("Fast: cpa session route unresolved for %s", session_key, exc_info=True)
            return False
        if origin.fallback:
            return False
        same_model = str(resolved_model or "").strip().lower() == str(model or "").strip().lower()
        if str(runtime.get("provider") or "").strip().lower() != "cpa" or not same_model:
            return False
        return runtime.get("base_url") or False

    @staticmethod
    def _fast_configured_cpa_endpoint():
        """The configured (default) route's cpa base_url from the turn's default-route resolver;
        False when it fails or resolves to a fallback rung instead of the configured route."""
        from gateway.run import _resolve_runtime_agent_kwargs

        try:
            runtime = _resolve_runtime_agent_kwargs()
        except Exception:
            logger.debug("Fast: configured cpa route unresolved", exc_info=True)
            return False
        if runtime.get("model") or str(runtime.get("provider") or "").strip().lower() != "cpa":
            return False
        return runtime.get("base_url") or False

    def _fast_codex_account_denies_ultrafast(self, model, provider, base_url, session_key: Optional[str]) -> bool:
        """True only when the ChatGPT account's Codex catalogue is readable and does not list Ultrafast
        for *model*. The resident agent's own credential is asked first (a pooled session may run on
        another account than the stored login). Blocking (it may fetch the catalogue): off the loop."""
        try:
            from hermes_cli.models import normalize_provider
            if not provider or normalize_provider(provider) != "openai-codex":
                return False
            from agent.codex_service_tiers import codex_account_offers_tier
            live = self._resident_agent_for(session_key) if session_key else None
            token = getattr(live, "api_key", None) if getattr(live, "provider", None) == "openai-codex" else None
            return codex_account_offers_tier(model, "ultrafast", base_url=base_url, access_token=token) is False
        except Exception:
            logger.debug("Fast: Codex account catalogue unreadable", exc_info=True)
            return False

    @staticmethod
    def _fast_account_refusal(route: str):
        from hermes_cli.models import FastModeCapability

        return FastModeCapability(
            supported=False, family="unsupported", request_overrides={},
            reason=f"the signed-in ChatGPT account's Codex catalogue does not list Ultrafast for `{route}`.")

    @staticmethod
    def _fast_cpa_indeterminate(route: str):
        from hermes_cli.models import FastModeCapability

        return FastModeCapability(
            supported=False, family="unsupported", request_overrides={},
            reason=f"the endpoint `{route}` sends to could not be resolved, so no fast tier is sent on it.")

    async def _send_fast_picker(
        self, event: MessageEvent, session_key: str, ctx: dict, persist: bool, tier: Optional[str],
    ) -> bool:
        """Interactive picker (parity with /model, /reasoning), shown only when the configured gateway
        route carries Fast. False = no picker sent; the caller replies with the text status."""
        from agent.fast_mode import service_tier_word
        from gateway.run import _resolve_gateway_model
        from hermes_cli.models import resolve_fast_mode_capability_for_configured_route

        try:
            _, provider, api_mode = self._configured_route_identity(ctx["user_config"])
            if ctx.get("configured_cpa_base_url") is False:
                return False
            route = dict(model=_resolve_gateway_model(ctx["user_config"]), provider=provider, api_mode=api_mode,
                         base_url=ctx.get("configured_cpa_base_url"))
            if not resolve_fast_mode_capability_for_configured_route(**route).supported:
                return False
            ultrafast = (not ctx.get("configured_ultrafast_denied")
                         and resolve_fast_mode_capability_for_configured_route(**route, tier="ultrafast").supported)
        except Exception:
            return False
        mode = service_tier_word(tier)

        async def _on_fast_choice(_chat_id: str, value: str) -> str:
            return self._apply_fast_selection(session_key, value, persist, ctx)

        return bool(await self._try_send_choice_picker(
            event,
            session_key,
            title=t("gateway.fast.picker_title", mode=mode),
            choices=[
                {"value": v, "label": t(f"gateway.fast.choice_{v}"), "is_current": mode == v}
                for v in ("fast", "normal", "auto", "cold", *(("ultrafast",) if ultrafast else ()))
            ],
            on_choice_selected=_on_fast_choice,
        ))

    def _fast_status_reply(self, ctx: dict, tier: Optional[str]) -> str:
        """Text status: the session route's Fast state and family, or why Fast is off there."""
        from agent.fast_mode import BOUNDED_MODES, STATIC_TIERS

        if ctx["persisted_preference"] and ctx["preference_unavailable"]:
            return t("gateway.fast.preference_unavailable", route=ctx["route"])
        capability, ultrafast = ctx["capability"], ctx["ultrafast_capability"]
        status_capability = (
            ultrafast
            if tier == "ultrafast" or (tier is None and not capability.supported and ultrafast.supported)
            else capability
        )
        if not status_capability.supported:
            key = "gateway.fast.preference_off" if ctx["persisted_preference"] else "gateway.fast.route_off"
            return t(key, reason=status_capability.reason)
        if tier in BOUNDED_MODES:
            state = tier
        else:
            state = t("gateway.fast.state_on" if tier in STATIC_TIERS else "gateway.fast.state_off")
        return t(
            "gateway.fast.preference_status" if ctx["persisted_preference"] else "gateway.fast.route_status",
            state=state,
            family=t(f"gateway.fast.family_{status_capability.family}"),
            route=ctx["route"],
        )

    async def _handle_fast_command(self, event: MessageEvent) -> Optional[str]:
        """Handle /fast (normal|fast|auto|cold|ultrafast|status), gated on the session's resolved
        route; session-scoped unless ``--global`` (persists agent.service_tier, parity with /model)."""
        # The /reasoning parser strips --global (any position) and normalizes unicode dashes.
        args, persist_global = self._parse_reasoning_command_args(event.get_command_args().strip().lower())
        # Normalized like /model and /reasoning (#30479): the tier override must land under the key
        # the next turn reads, and the eligibility check must see that turn's route.
        source = await asyncio.to_thread(self._normalize_source_for_session_key, event.source)
        session_key = self._session_key_for_source(source)
        tier = self._resolve_session_service_tier(session_key=session_key)
        self._service_tier = tier
        ctx = await self._fast_route_context(source, session_key)
        if ctx is None:
            return t("gateway.fast.preference_unavailable", route="<unreadable>")
        from agent.fast_mode import FAST_ARG_ALIASES
        args = FAST_ARG_ALIASES.get(args, args)
        if args and args != "status":
            return self._apply_fast_selection(session_key, args, persist_global, ctx)
        if await self._send_fast_picker(event, session_key, ctx, persist_global, tier):
            return None  # Picker sent — adapter handles the response
        return self._fast_status_reply(ctx, tier)
