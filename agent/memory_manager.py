"""MemoryManager — fans the agent's memory hooks out to registered providers.

The builtin provider is always allowed; only ONE external plugin provider may be
registered at a time (tool-schema bloat, conflicting backends).
"""

from __future__ import annotations

import contextvars
import inspect
import json
import logging
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from functools import partial
from typing import Any, Callable, Dict, List, Optional

from agent.memory_caller_scope import (
    SHARED_INSTANCE_REFUSAL, SessionHistory, bound_scope, caller_scope, claim_instance, in_owner_home, refused_tool_message,
)
# Moved to agent.memory_context / agent.memory_manager_tools / session_rules.turns; still importable here because agent.memory_manager is a public
# module for plugins (hermes_cli/data/plugin_api.json).
from agent.memory_context import StreamingContextScrubber, build_memory_context_block, provider_visible_messages
from agent.memory_cron_retention import CronRunRetention
from session_rules.turns import sanitize_context
from agent.memory_manager_tools import (inject_memory_provider_tools, memory_provider_tools_enabled,
                                        memory_provider_tools_exposed, normalize_tool_schema, resolve_memory_tool_alias)
from agent.memory_provider import MemoryProvider, PRE_COMPRESS_CHECKPOINT_API_VERSION, SessionMemory, ctx_bound, spawn_context_thread
from agent.plugin_live_notes import TurnNotes
from agent.redact import redact_for_egress
from agent.route_note_ingest import relabel_route_note_text
from agent.secret_served import on_one_reading
from agent.tool_dispatch_helpers import mask_tool_row_content
from session_rules.shared_turns import without_shared_turns
from session_rules.turns import extract_user_instruction_from_skill_message
from hermes_constants import hermes_home_key
from agent.hook_output_spill import get_spill_config, spill_if_oversized
from tools.registry import tool_error
from tools.session_search_tool import group_memory_capture

logger = logging.getLogger(__name__)

# Providers that predate the checkpoint-API attribute are on the best-effort v1 contract.
_LEGACY_PRE_COMPRESS_API_VERSION = 1

# shutdown_all() drain bound; workers are daemon threads so a wedged provider never
# blocks interpreter exit.
_SYNC_DRAIN_TIMEOUT_S = 5.0
_EXTERNAL_PREFETCH_TIMEOUT_S = 8.0
# A background provider call (sync_turn / queue_prefetch) running longer than this is treated as
# stuck. Well above the shutdown drain bound and the prefetch timeout so a slow-but-healthy backend
# is never counted.
_BACKGROUND_CALL_STALL_S = 30.0
# Admission for external provider calls per (home, provider); see _StuckCallGate. Python cannot stop a
# thread, so every stuck call pins one until it returns. New calls stop once this many calls that started
# after the provider's last successful return are overdue; older orphans belong to an outage it has
# since recovered from.
_MAX_STUCK_CALLS = 4
# While the gate is closed, one call per interval goes through, so a recovered backend proves itself
# without waiting for an orphan to return.
_PROBE_INTERVAL_S = 60.0
# Hard cap on calls in flight per (home, provider), orphans included: failed probes pin one more thread
# each, so admission (probes too) stops here and a backend that stays wedged pins a bounded number.
_MAX_INFLIGHT_CALLS = 16



def _would_mask(args: dict[str, Any], names: tuple[str, ...]) -> bool:
    """Whether the archival scrub or the card mask changes one of these arguments. They are stored as text: one word
    and a text that begins with ``data:`` are checked too."""
    from agent.redact_cards import card_knob, mask_card_numbers
    texts = [str(args[n]) for n in names if n in args]
    return any(_scrub(t) != t or (card_knob("mask_card_numbers_memory_capture") and mask_card_numbers(t) != t) for t in texts)


def _masked_text_refused(tool_name: str) -> str:
    return (f"not applied: an argument of {tool_name} holds a credential, a link with one in it, or a card number, and this tool "
            "replaces stored text by exactly what it is given. Name where the secret is kept instead.")


def _note_card_masked(result: Any) -> Any:
    """A memory tool result with a plain note that card numbers in the call were masked (t_0171c33b)."""
    note = "A card number in this call was masked to its last four digits before it reached memory; anything this call saved holds the masked number."
    try:
        data = json.loads(result) if isinstance(result, str) else None
    except ValueError:
        data = None
    if isinstance(data, dict):
        return json.dumps({**data, "card_number_masked": note})
    return f"{result}\n[{note}]" if isinstance(result, str) else result


# -- Signature introspection (providers are duck-typed; call shapes vary) -----

def _signature_params(fn: Callable[..., Any]):
    """``fn``'s parameter mapping, or None when uninspectable (C callables, exotic proxies)."""
    try:
        return inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return None


def _has_var_kwargs(params) -> bool:
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _accepts_require_checkpoint(fn: Callable[..., Any]) -> bool:
    """True if ``fn`` can receive the ``require_checkpoint`` keyword (unreadable signatures -> False).

    Bare-shape v2 providers (``on_pre_compress(self, messages)``) would raise TypeError on the
    keyword, which the host would re-raise as a checkpoint failure despite a successful write.
    """
    params = _signature_params(fn)
    if params is None:
        return False
    kind = getattr(params.get("require_checkpoint"), "kind", None)
    return _has_var_kwargs(params) or kind in (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)


# -- Provider egress scrubbing -----------------------------------------------

def _scrub(text: str, *, urls: bool = True) -> str:
    """The shared egress scrub. Like chat-platform and cron delivery it holds even when
    ``security.redact_secrets`` is off (that setting governs local logs, not what leaves the agent)
    and fails closed. ``urls`` also masks URL query credentials: right for what a provider stores,
    wrong for a tool argument it may fetch (a pre-signed ``?X-Amz-Signature=`` URL to index).
    Phone numbers pass as typed: the fleet stores contacts in memory on purpose, and a masked number
    could be neither saved nor searched (operator ruling 2026-12-22, fork-permanent)."""
    return redact_for_egress(text, urls=urls, keep_phone_numbers=True)


_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-./+]{16,}")
# Searching the outgoing tokens for each transcript token costs more the longer they are. On a 3.9M-character
# transcript with 52k distinct tokens it took 390 ms at 31k characters and 600 ms at 48k; scrubbing it all took 648 ms.
_SENT_SEARCH_MAX = 32_000


def _redact_for_provider(*values: Any, urls: bool = True, unsent: Any = None, labels: tuple = ()) -> Any:
    """Copies of ``values`` with every string scrubbed before it reaches a memory provider.

    Providers archive whatever they are handed (#115104), so each manager fan-out (turn sync, recall
    queries, session-end and pre-compress transcripts, memory-tool mirrors, delegation results, provider
    tool args) goes through ``_scrub``; tool args pass ``urls=False`` because the provider may act on them. Walks dicts/lists/tuples so tool-call arguments and multimodal text
    parts are covered; ``data:`` URLs (inline media) pass through. A value the scrub masked anywhere in the
    hand-off is then masked everywhere in it, so a key detected in a tool result is also caught where the
    model repeats it bare in prose. Never mutates the caller's objects: unchanged values come back as-is,
    changed containers as shallow copies. One value in → one value out; several → a tuple. The files that name
    the exact values to mask are asked once per hand-off, not once per string, and the hand-off is
    scrubbed again when a served list changed meanwhile (``on_one_reading``).

    ``unsent`` is part of the same turn but goes to no provider (the transcript, when none takes it). It is
    not returned; it only teaches: a key detected there is still masked in ``values``. Only a token that
    occurs in the scrubbed ``values`` can change them, so only the strings holding one are scrubbed (all of them
    when ``values`` are too long to search, ``_SENT_SEARCH_MAX``). Scrubbing
    whole transcripts nobody received was 18% of the gateway's GIL time.

    ``labels`` are values without inline media (a turn author's name and id), returned after ``values``: one that
    begins with ``data:`` is scrubbed like any other text, in every pass.
    """
    learned: set = set()

    def walk(value: Any, fix, media: bool = True) -> Any:
        if isinstance(value, str):
            return value if not value or (media and value.startswith("data:")) else fix(value)
        if isinstance(value, dict):
            out = {k: walk(v, fix, media) for k, v in value.items()}
            return value if all(out[k] is value[k] for k in value) else out
        if isinstance(value, (list, tuple)):
            items = [walk(v, fix, media) for v in value]
            if all(new is old for new, old in zip(items, value)):
                return value
            return tuple(items) if isinstance(value, tuple) else items
        return value

    def scrub(text: str) -> str:
        out = _scrub(text, urls=urls)
        if out != text:
            learned.update(set(_TOKEN_RE.findall(text)) - set(_TOKEN_RE.findall(out)))
        return out

    def walk_all(items, fix) -> list:
        return [walk(v, fix, media=n < len(values)) for n, v in enumerate(items)]

    def scrub_all() -> list:
        scrubbed = walk_all((*values, *labels), scrub)
        if unsent is not None:
            # The scrubbed text, not the original: the second pass below runs on it, and a mask can form a new token.
            runs: list = []
            walk_all(scrubbed, lambda t: runs.extend(_TOKEN_RE.findall(t)) or t)  # text parts in lists and dicts too
            sent = "\n".join(runs)
            if len(sent) > _SENT_SEARCH_MAX:
                walk(unsent, scrub)
            elif sent:
                walk(unsent, lambda t: scrub(t) if any(token in sent for token in set(_TOKEN_RE.findall(t))) else t)
        return scrubbed

    scrubbed = on_one_reading(scrub_all)
    if learned:
        pattern = re.compile("|".join(re.escape(t) for t in sorted(learned, key=len, reverse=True)))
        scrubbed = walk_all(scrubbed, lambda t: pattern.sub("[redacted]", t) if pattern.search(t) else t)
    return scrubbed[0] if len(scrubbed) == 1 else tuple(scrubbed)


def _redact_messages_for_egress(messages: Optional[list[Any]]) -> Optional[list[Any]]:
    """Scrubbed copies of whole transcript rows safe to hand to a memory provider."""
    if messages is None:
        return None
    return list(_redact_for_provider(provider_visible_messages(messages)))


class _StuckCallGate:
    """Process-wide admission for one kind of external provider call, keyed by (Hermes home, provider).

    A new MemoryManager is built per agent, so a per-instance view would let every fresh manager start
    one more call against a hung backend and pin one more thread. Shared, the gate closes once
    _MAX_STUCK_CALLS calls that started after the key's last successful return are past their deadline,
    admits one half-open probe per _PROBE_INTERVAL_S while closed, and never lets more than
    _MAX_INFLIGHT_CALLS be in flight. Calls not yet overdue are not counted, so healthy concurrent
    sessions run side by side. Each call removes only its own entry.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: dict[tuple[str, str], dict[object, tuple[float, float]]] = {}  # token -> (start, deadline)
        self.last_ok: dict[tuple[str, str], float] = {}
        self.probe_at: dict[tuple[str, str], float] = {}  # interval start: gate close, then each probe
        self.skips: dict[tuple[str, str], int] = {}

    def enter(self, key: tuple[str, str], token: object, timeout: float) -> Optional[tuple[int, int, int]]:
        """Register ``token`` and return None, or ``(stuck, in_flight, skips)`` when the call is skipped."""
        now = time.monotonic()
        with self.lock:
            calls = self.calls.setdefault(key, {})
            last_ok = self.last_ok.get(key, float("-inf"))
            stuck = sum(start > last_ok and now > deadline for start, deadline in calls.values())
            if len(calls) >= _MAX_INFLIGHT_CALLS:
                admit = False
            elif stuck < _MAX_STUCK_CALLS:
                admit = True
                self.probe_at.pop(key, None)
                self.skips.pop(key, None)  # gate open: the next outage warns on its first skip
            else:
                admit = now - self.probe_at.setdefault(key, now) >= _PROBE_INTERVAL_S
                if admit:
                    self.probe_at[key] = now
            if not admit:
                skips = self.skips[key] = self.skips.get(key, 0) + 1
                return stuck, len(calls), skips
            calls[token] = (now, now + timeout)
            return None

    def leave(self, key: tuple[str, str], token: object, *, ok: bool) -> None:
        with self.lock:
            calls = self.calls.get(key)
            if calls is None or calls.pop(token, None) is None:
                return
            if calls:
                if ok:
                    self.last_ok[key] = time.monotonic()
                return
            for state in (self.calls, self.last_ok, self.probe_at, self.skips):
                state.pop(key, None)


def group_capture_off(manager: Any) -> bool:
    """``group_sessions.memory_capture: false``, asked for *manager*'s profile (no manager: the active one)."""
    return not in_owner_home(manager._bound_scope if isinstance(manager, MemoryManager) else None, group_memory_capture)()


class MemoryManager:
    """Builtin provider (always first) plus at most one external provider.

    Failures in one provider never block the other: every fan-out hook logs and
    swallows per-provider exceptions.
    """

    # External prefetch threads (#134392) and background sync_turn / queue_prefetch calls. The home is
    # part of the key because one gateway process can serve several profiles, each with its own config
    # and credentials for a same-named provider: one profile's hung backend must not silence another's.
    _PREFETCH_GATE = _StuckCallGate()
    _BACKGROUND_GATE = _StuckCallGate()

    def __init__(self, *, external_prefetch_timeout: Optional[float] = None) -> None:
        self._providers: list[MemoryProvider] = []
        self._tool_to_provider: dict[str, MemoryProvider] = {}
        self._external_prefetch_spill_config: Optional[dict[str, Any]] = None
        self._has_external: bool = False
        timeout = external_prefetch_timeout
        timeout = _EXTERNAL_PREFETCH_TIMEOUT_S if timeout is None else float(timeout)
        if timeout <= 0:
            raise ValueError("external_prefetch_timeout must be positive")
        self._external_prefetch_timeout = timeout
        # Captured at build time, inside the profile scope the agent is built for.
        self._home_key = hermes_home_key()
        # Single-worker background executor for end-of-turn sync/prefetch, created lazily so
        # the builtin-only path spawns no threads; one worker serializes a provider's writes.
        self._sync_executor: Optional[ThreadPoolExecutor] = None
        self._sync_executor_lock = threading.Lock()
        # Futures by durability class ("write" / "prefetch") so shutdown can drain FIFO
        # within a bound, then report exactly what it abandoned.
        self._background_futures: dict[Future, str] = {}
        self._shutting_down = False
        self._teardown_claim: Optional[str] = None  # see claim_teardown()
        self._shutdown_drain_state: dict[str, Any] = {
            "status": "not_started", "abandoned_writes": 0, "abandoned_prefetches": 0, "active_tasks": 0,
        }
        # The profile ``initialize_all`` bound the providers to; tool calls must come from it (#140058).
        # hermes-webui reads it back.
        self._bound_scope: Optional[dict[str, Any]] = None
        # Captured at initialize_all(). A fork ("subagent") holds a provider only for the checkpoint gate; its
        # turn writes and recall must not reach the user's memory. "primary" until initialized, so the legacy
        # construction path keeps writing.
        self._agent_context = "primary"
        self._chat_type = ""  # of the chat this agent answers in; "" outside a messaging chat
        self._chat_shared = False  # the last turn said several people write there: a group DM has chat_type "dm"
        self._turn_uncounted = False  # this turn alone counts as shared (a failed member count): not the chat
        self._history: SessionHistory | None = None
        self._cron_retention = CronRunRetention()  # a quiet cron run hands nothing over (memory_cron_retention)
        self._tool_call_keywords_cache: dict[int, Optional[frozenset[str]]] = {}

    def _each_provider(self, label: str, call: Callable[[MemoryProvider], Any], *, level: int = logging.DEBUG,
                       providers: Optional[list[MemoryProvider]] = None, exc_info: bool = False) -> list[Any]:
        """Call ``call(provider)`` per provider, logging+swallowing failures; returns successes in order.
        ``label`` completes the log line ``Memory provider '<name>' <label>: <exc>``."""
        results: list[Any] = []
        for provider in self._providers if providers is None else providers:
            try:
                results.append(call(provider))
            except Exception as e:
                logger.log(level, "Memory provider '%s' %s: %s", provider.name, label, e, exc_info=exc_info)
        return results

    def _owner_allows(self, hook: str) -> bool:
        """Whether a lifecycle hook may reach the providers: only from the profile they were initialized
        for (#140058; see ``agent/memory_caller_scope.py``). Nothing to reach, nothing to refuse."""
        return not self._providers or caller_scope(self._bound_scope, f"hook {hook}") is not None

    def _fork_turn_hooks_suppressed(self) -> bool:
        """A fork's writes and recall (on_turn_start, sync, prefetch, session-end extraction, delegation notes)
        stay off on the host, independent of whether each provider honours ``agent_context``: before the
        checkpoint gate armed them, forks ran with no provider at all. ``initialize``, ``on_session_switch``
        and ``on_pre_compress`` (the checkpoint) are not gated."""
        return self._agent_context == "subagent"

    def note_turn(self, shared: Any, uncounted: Any) -> None:
        """Whether the running turn is shared; *uncounted*: only because nobody could count who reads along, which says
        nothing about the chat's other turns."""
        self._chat_shared, self._turn_uncounted = bool(shared) and not uncounted, bool(uncounted)

    def _rows_to_hand_over(self, messages: Any) -> Any:
        """*messages* without the turns ``group_sessions.memory_capture: false`` keeps out, whatever the turn that hands
        them over is."""
        kept = without_shared_turns(messages)
        return messages if kept is messages or not group_capture_off(self) else kept

    def _group_chat_kept_out(self, *, this_turn: bool = True) -> bool:
        """``group_sessions.memory_capture: false``: what is said in a group, channel or thread is not handed to a
        provider to keep. Asked at every hand-off, so an edit of the config reaches running chats. Recall is not
        gated, nor is a save the agent makes with a memory tool. The config is the bound profile's: a caller may name
        that profile by its secret scope alone (``caller_scope``), with the process's own home still active.
        *this_turn* False: for a hand-off of the whole transcript, whose rows say it (``_rows_to_hand_over``)."""
        shared = self._chat_shared or self._chat_type not in ("", "dm") or (this_turn and self._turn_uncounted)
        return shared and group_capture_off(self)

    def _tool_call_keywords(self, provider: MemoryProvider) -> Optional[frozenset[str]]:
        """The keywords ``provider.handle_tool_call`` declares; None when it takes any (``**kwargs``, or
        a signature that can't be read). Worked out once per provider, not on every tool call."""
        if id(provider) not in self._tool_call_keywords_cache:
            params = _signature_params(provider.handle_tool_call)
            self._tool_call_keywords_cache[id(provider)] = (
                None if params is None or _has_var_kwargs(params) else frozenset(params))
        return self._tool_call_keywords_cache[id(provider)]

    def _drop_provider(self, provider: MemoryProvider) -> None:
        self._tool_call_keywords_cache.pop(id(provider), None)
        self._providers = [p for p in self._providers if p is not provider]
        self._tool_to_provider = {t: p for t, p in self._tool_to_provider.items() if p is not provider}
        self._has_external = any(p.name != "builtin" for p in self._providers)

    def add_provider(self, provider: MemoryProvider) -> None:
        """Register a provider; builtin always accepted, only ONE external allowed."""
        if provider.name != "builtin" and self._has_external:
            existing = next((p.name for p in self._providers if p.name != "builtin"), "unknown")
            logger.warning(
                "Rejected memory provider '%s' — external provider '%s' is "
                "already registered. Only one external memory provider is "
                "allowed at a time. Configure which one via memory.provider "
                "in config.yaml.", provider.name, existing,
            )
            return

        # Load schemas BEFORE mutating any manager state: a provider whose schema
        # load raises must leave `_providers` / `_has_external` untouched, otherwise
        # it blocks every later external provider in this process (#9948).
        schemas = list(provider.get_tool_schemas())

        if provider.name != "builtin":
            from hermes_cli.config import load_config

            # Recall is provider-ranked: a profile with memory.prefetch_spill_enabled: false keeps it whole.
            # The fork spills by default (parity slice 2, R6); the shipped default is in config_defaults.
            # Snapshot both gates at registration, never re-read them mid-conversation.
            memory = load_config().get("memory", {})
            spill_config = get_spill_config()
            if not (isinstance(memory, dict) and memory.get("prefetch_spill_enabled", True) is True):
                # Switched off, but keep a ceiling so a runaway provider can't overflow the context.
                spill_config["max_chars"] = max(spill_config["max_chars"] * 10, 100_000)
            self._external_prefetch_spill_config = spill_config
            self._has_external = True

        self._providers.append(provider)
        self._reindex_provider(provider, schemas)

        logger.info("Memory provider '%s' registered (%d tools)", provider.name, len(schemas))

    def _reindex_provider(self, provider: MemoryProvider, schemas: Optional[list[Any]] = None) -> None:
        """(Re)build the tool→provider routing table for one provider.

        Called at ``add_provider`` time AND again after ``initialize`` (via
        ``initialize_all``): a provider may GATE tools behind config that only
        resolves in ``initialize()`` (e.g. mem0's ``memory_forget``/``memory_delete``
        appear in ``get_tool_schemas()`` only once ``destructive_tools_enabled``
        is read at init). Indexing solely at registration would advertise those
        tools in the schema while the routing table resolves them to "Unknown
        tool". Idempotent: only adds names not already routed (built-ins /
        first-provider still win).
        """
        if schemas is None:
            schemas = list(provider.get_tool_schemas())
        # Core tool names are reserved: built-ins always win at agent init, so a shadowing
        # provider tool would linger in ``_tool_to_provider`` and hijack dispatch.
        # ``clarify``, ``delegate_task``). Reject it here, at the door, so it never enters the routing table
        # at all — matching the built-ins-always-win invariant used by the TTS/browser/search provider
        # registries. See #40466.
        from tools.toolsets import _HERMES_CORE_TOOLS

        for raw_schema in schemas:
            schema = normalize_tool_schema(raw_schema)
            if schema is None:
                continue
            tool_name = schema["name"]
            if tool_name in _HERMES_CORE_TOOLS:
                logger.warning(
                    "Memory provider '%s' tool '%s' shadows a reserved core "
                    "tool name; registration ignored. Core tools always win — "
                    "rename the provider's tool to something unique.", provider.name, tool_name,
                )
            elif tool_name in self._tool_to_provider and self._tool_to_provider[tool_name] is not provider:
                logger.warning(
                    "Memory tool name conflict: '%s' already registered by %s, "
                    "ignoring from %s", tool_name, self._tool_to_provider[tool_name].name, provider.name,
                )
            else:
                self._tool_to_provider[tool_name] = provider

    @property
    def providers(self) -> list[MemoryProvider]:
        return list(self._providers)

    def get_provider(self, name: str) -> Optional[MemoryProvider]:
        return next((p for p in self._providers if p.name == name), None)

    def build_system_prompt(self) -> str:
        """Join every provider's non-empty ``system_prompt_block()`` with blank lines."""
        blocks = self._each_provider("system_prompt_block() failed", lambda p: p.system_prompt_block(),
                                      level=logging.WARNING)
        return "\n\n".join(b for b in blocks if b and b.strip())

    # A /skill or /bundle turn embeds the whole skill body in the model-facing message;
    # providers get just the user's instruction (None for a bare invocation).
    # Gateway HARNESS metadata is stripped first (``_strip_harness_metadata``): platform
    # surfaces decorate the user's message with per-turn scaffolding — a leading timestamp,
    # the Discord ``[Triggering message id: ...]`` block, ``[Replying to: "..."]`` pointers,
    # voice-channel notes, a channel-context backfill ending in ``[New message]``, and a
    # ``[<sender>]`` prefix in group chats. Judging recall gates or embedding capture on the
    # decorated text instead of the user's words breaks both (observed live 2026-08-08, fork #518).
    @staticmethod
    def _strip_skill_scaffolding(text: str, *, labelled: Optional[bool] = None):
        return extract_user_instruction_from_skill_message(MemoryManager._strip_harness_metadata(text, labelled=labelled))

    _HARNESS_LEADING_PATTERNS = (
        re.compile(r"^\[\w{3} \d{4}-\d\d-\d\d \d\d:\d\d:\d\d [^\]\n]{1,8}\]\s*"),
        re.compile(r"^\[Triggering message id:[^\]]*\]\s*"),
        re.compile(r'^\[Replying to(?: your previous message)?: ".*?"\]\s*', re.DOTALL),
        re.compile(r"^\[Voice channel now:[^\]]*\]\s*"),
    )
    # "[IMPORTANT: ...]" opens skill scaffolding or a typed look-alike, never a sender name.
    _HARNESS_SENDER_PREFIX = re.compile(r"^\[(?!IMPORTANT: )[^\]\n]{1,80}\] ")
    _HARNESS_SENDER_LABEL = re.compile(r"^\[(?!IMPORTANT: )[^\]\n]+\] ")   # known to be one: a batch's names have no limit

    @staticmethod
    def _strip_harness_metadata(text: str, *, labelled: Optional[bool] = None) -> str:
        """Remove gateway per-turn decoration, returning the user's own text. *labelled*: whether the gateway put a
        ``[Name]`` in front of it. False: a leading bracket is the user's. None (not said): only a short one goes.

        Fail-safe: any error — or a strip that would leave nothing — returns
        the input unchanged (better to gate on decorated text than to lose the
        turn entirely).
        """
        if not isinstance(text, str) or not text:
            return text
        try:
            cleaned = text
            marker = "[New message]\n"
            idx = cleaned.rfind(marker)
            if idx != -1:
                cleaned = cleaned[idx + len(marker):]
            stripped_something = True
            while stripped_something:
                stripped_something = False
                cleaned = cleaned.lstrip()
                for pat in MemoryManager._HARNESS_LEADING_PATTERNS:
                    m = pat.match(cleaned)
                    if m:
                        cleaned = cleaned[m.end():]
                        stripped_something = True
            cleaned = cleaned.lstrip()
            label = MemoryManager._HARNESS_SENDER_LABEL if labelled else MemoryManager._HARNESS_SENDER_PREFIX
            m = label.match(cleaned) if labelled is not False else None
            if m:
                cleaned = cleaned[m.end():]
            cleaned = cleaned.strip()
            return cleaned if cleaned else text
        except Exception:
            return text

    def prefetch_all(self, query: str, *, session_id: str = "",
                     turn_handles: Optional[dict[Any, Any]] = None) -> str:
        """Merge non-empty prefetch context from all providers (failures are non-fatal).
        ``turn_handles`` is what on_turn_start() returned for THIS turn: a provider that handed
        back a handle gets that same object as ``turn_handle``; every other provider is called
        exactly as before."""
        if self._fork_turn_hooks_suppressed():
            return ""
        # Scrub, then strip: the order on_turn_start() gives a handle provider, which serves its search
        # only when both texts are equal. The scrub covers the whole text, so the other order can differ.
        clean_query = self._strip_skill_scaffolding(_redact_for_provider(query))
        if not clean_query or not self._owner_allows("prefetch"):
            return ""
        handles = turn_handles or {}
        parts = self._each_provider(
            "prefetch failed (non-fatal)",
            lambda p: self._prefetch_provider(p, clean_query, session_id=session_id,
                                              turn_handle=handles.get(id(p))),
        )
        return "\n\n".join(p for p in parts if p and p.strip())

    def follow_late_recall(self, turn_handles: dict[Any, Any], notes: TurnNotes, *,
                           session_id: str = "") -> None:
        """After prefetch_all(): a handle with ``on_late(deliver, ended)`` may still hand over, from its own
        thread, what its search found after the turn had stopped waiting."""
        if self._fork_turn_hooks_suppressed() or not turn_handles or not self._owner_allows("prefetch"):
            return

        def _follow(p: MemoryProvider) -> None:
            on_late = getattr(turn_handles.get(id(p)), "on_late", None)

            def _deliver(text: str) -> bool:
                if notes.ended.is_set():
                    return False
                # The tool row was masked before this joins it, and the spill file never is: the row's masks, here.
                text = relabel_route_note_text(mask_tool_row_content("memory", text))
                return notes.put(build_memory_context_block(self._spill_prefetch(p, text, session_id), drop_repeats=False))

            if callable(on_late):
                on_late(ctx_bound(_deliver), notes.ended)   # any thread: the profile is this turn's

        self._each_provider("late recall failed (non-fatal)", _follow)

    def _prefetch_provider(self, provider: MemoryProvider, query: str, *, session_id: str = "",
                           turn_handle: Any = None) -> str:
        """Run one provider's prefetch; external providers are bounded by a timeout. A stuck external
        call keeps running on its daemon thread; _PREFETCH_GATE decides whether later turns call again."""
        kwargs: dict[str, Any] = {"session_id": session_id}
        if turn_handle is not None:
            kwargs["turn_handle"] = turn_handle
        if provider.name == "builtin":
            return provider.prefetch(query, **kwargs)
        if turn_handle is not None:
            # A handle consumer is bounded by its own deadline and serves only its own turn, so it
            # runs inline: _PREFETCH_GATE below must not drop an overlapping turn.
            return self._spill_prefetch(provider, provider.prefetch(query, **kwargs) or "", session_id)

        result_box: dict[str, Any] = {}

        key = self._registry_key(provider)

        def _run() -> None:
            try:
                result_box["value"] = provider.prefetch(query, **kwargs) or ""
            except Exception as exc:  # pragma: no cover - re-raised by caller
                result_box["error"] = exc
            finally:
                self._PREFETCH_GATE.leave(key, thread, ok="error" not in result_box)

        thread = spawn_context_thread(_run, name=f"memory-prefetch-{provider.name}")
        skipped = self._PREFETCH_GATE.enter(key, thread, self._external_prefetch_timeout)
        if skipped:
            logger.debug("Memory provider '%s' prefetch skipped (%d stuck, %d in flight)",
                         provider.name, *skipped[:2])
            return ""
        try:
            thread.start()
        except RuntimeError:
            # Never started, so its finally never runs: drop the entry or it would count forever.
            self._PREFETCH_GATE.leave(key, thread, ok=False)
            raise

        thread.join(self._external_prefetch_timeout)
        if thread.is_alive():
            logger.warning(
                "Memory provider '%s' prefetch timed out after %.1fs; the call keeps running in the "
                "background (later turns may skip it while the provider stays stuck)", provider.name,
                self._external_prefetch_timeout,
            )
            return ""

        if "error" in result_box:
            raise result_box["error"]
        return self._spill_prefetch(provider, result_box.get("value", ""), session_id)

    def _spill_prefetch(self, provider: MemoryProvider, result: str, session_id: str) -> str:
        if result and result.strip():
            # Limits recall replayed with the user turn's api_content, by the registration snapshot
            # (memory.prefetch_spill_enabled: false raises the limit to the runaway ceiling).
            result = spill_if_oversized(
                result, session_id=session_id, source=f"{provider.name} memory prefetch",
                config=self._external_prefetch_spill_config,
            )
        return result

    def describe_recall(self) -> str:
        """Deterministic recall indicator line (e.g. ``"🧠 Provider — recalled 3 memories"``); ``""`` if none.
        Call right after :meth:`prefetch_all` so the user SEES memory was used even if the model is silent."""
        segments: list[str] = []
        for status in self._each_provider("recall_status failed (non-fatal)", lambda p: p.recall_status()):
            if status is None:
                continue
            # count <= 0: content injected but no discrete count (reflect)
            detail = ("recalled 1 memory" if status.count == 1 else f"recalled {status.count} memories"
                      if status.count > 1 else "recalled relevant memory")
            segments.append(f"{status.glyph} {status.provider_label} — {detail}")
        return "  ".join(segments)

    def queue_prefetch_all(self, query: str, *, session_id: str = "") -> None:
        """Queue background prefetch on all providers for the next turn (see ``sync_all``)."""
        if self._fork_turn_hooks_suppressed() or not self._cron_retention.admits_followups():
            return
        providers = list(self._providers)
        clean_query = self._strip_skill_scaffolding(query) if providers else None
        if not clean_query or not self._owner_allows("queue_prefetch"):
            return
        clean_query = _redact_for_provider(clean_query)
        self._submit_background(lambda: self._each_provider(
            "queue_prefetch failed (non-fatal)",
            lambda p: self._call_unless_stalled(p, lambda: p.queue_prefetch(clean_query, session_id=session_id)),
            providers=providers,
        ), kind="prefetch")

    @staticmethod
    def _provider_sync_accepts(provider: MemoryProvider, keyword: str) -> bool:
        """Whether ``sync_turn`` accepts ``keyword`` (uninspectable → assume yes)."""
        params = _signature_params(provider.sync_turn)
        return params is None or _has_var_kwargs(params) or keyword in params

    def _may_take_messages(self, provider: MemoryProvider) -> bool:
        """``_provider_sync_accepts`` on the turn thread: a provider it cannot judge counts as a taker, and fails
        alone on the worker as before."""
        try:
            return self._provider_sync_accepts(provider, "messages")
        except AttributeError:  # no ``sync_turn``
            return True

    def sync_all(self, user_content: str, assistant_content: str, *, session_id: str = "",
                 messages: Optional[list[dict[str, Any]]] = None,
                 turn_author: Optional[dict[str, Any]] = None,
                 turn_user_at: Optional[float] = None, turn_is_machinery: Optional[bool] = None,
                 turn_speakers: Optional[list[dict[str, Any]]] = None, turn_shared: Optional[bool] = None,
                 turn_labelled: Optional[bool] = None, turn_uncounted: Optional[bool] = None,
                 turn_message: Optional[dict[str, Any]] = None) -> None:
        """Sync a completed turn to all providers on the background worker.

        Never inline: a provider's ``sync_turn`` may block for minutes, which kept ``run_conversation``
        open after the user saw the response. The single worker also serializes writes (turn N before N+1).
        ``turn_author``, ``turn_user_at`` (when this turn's user message arrived), ``turn_is_machinery`` (the
        runtime wrote the user side, not ``turn_author``), ``turn_speakers`` (``agent.turn_author.turn_speakers``:
        each message of a user side that several people of a shared chat wrote) and ``turn_shared`` (several people
        write in the chat, a group DM's too) reach only providers whose ``sync_turn`` accepts them, as does ``turn_message``
        (``gateway.inbound_record.turn_message``: the chat message, or messages, the turn holds). ``turn_labelled``:
        whether the gateway put a ``[Name]`` in front of the user side (``_strip_harness_metadata``).
        ``turn_uncounted``: ``note_turn``.

        Everything forwarded is provider egress: turn strings, the author's name and id AND the ``messages`` transcript slice
        (tool outputs included) go through ``_redact_for_provider`` so secrets are never archived
        verbatim in a provider's store (#115104).
        """
        self.note_turn(turn_shared, turn_uncounted)
        if self._fork_turn_hooks_suppressed() or not self._cron_retention.admit_turn(assistant_content):
            return
        providers = list(self._providers)
        clean_user_content = self._strip_skill_scaffolding(user_content, labelled=turn_labelled) if providers else None
        if not clean_user_content or not self._owner_allows("sync_turn") or self._group_chat_kept_out():
            return
        redacted_messages = None  # never the raw transcript
        if turn_speakers:
            turn_speakers = [{**{k: v for k, v in s.items() if k != "labelled"}, "text": self._strip_skill_scaffolding(
                s["text"], labelled=turn_labelled if s.get("labelled") else False) or ""} for s in turn_speakers]
        labels = (turn_author, turn_speakers)
        if messages is not None and any(self._may_take_messages(p) for p in providers):
            kept = self._rows_to_hand_over(messages)
            clean_user_content, assistant_content, redacted_messages, turn_author, turn_speakers = _redact_for_provider(
                clean_user_content, assistant_content, kept, unsent=None if kept is messages else messages, labels=labels)
        else:
            clean_user_content, assistant_content, turn_author, turn_speakers = _redact_for_provider(
                clean_user_content, assistant_content, unsent=messages, labels=labels)
        optional_kwargs = {"messages": redacted_messages, "turn_author": turn_author, "turn_user_at": turn_user_at,
                           "turn_is_machinery": turn_is_machinery, "turn_speakers": turn_speakers, "turn_shared": turn_shared,
                           "turn_message": turn_message}

        def _sync(provider: MemoryProvider) -> None:
            kwargs: dict[str, Any] = {"session_id": session_id}
            for keyword, value in optional_kwargs.items():
                if value is not None and self._provider_sync_accepts(provider, keyword):
                    kwargs[keyword] = value
            self._call_unless_stalled(
                provider, lambda: provider.sync_turn(clean_user_content, assistant_content, **kwargs))

        self._submit_background(
            lambda: self._each_provider("sync_turn failed", _sync, level=logging.WARNING, providers=providers)
        )

    def _submit_background(self, fn, *, kind: str = "write") -> None:
        """Queue ``fn`` on the serialized worker (created lazily; None once shutting down) and track its
        durability class. Runs under the caller's contextvars (``ctx_bound``). If the executor is
        unavailable outside shutdown, run inline — the historical fail-safe."""
        fn = ctx_bound(in_owner_home(self._bound_scope, fn))
        future = None
        try:
            # Executor selection, submit and track happen atomically with the shutdown snapshot:
            # an idle worker is retired by _forget_background_future (fork #824), so the executor
            # read outside the lock could already be shut down. The callback is attached
            # outside the lock: an already-completed future invokes callbacks synchronously.
            with self._sync_executor_lock:
                if self._shutting_down:
                    logger.warning("Memory manager is shutting down; rejecting late %s task", kind)
                    return
                executor = self._get_sync_executor_locked()
                if executor is not None:
                    future = executor.submit(fn)
                    self._background_futures[future] = kind
        except RuntimeError:
            if self._shutting_down:
                logger.warning("Memory manager shut down during %s submission; task rejected", kind)
                return
        if future is not None:
            future.add_done_callback(self._forget_background_future)
            return
        try:
            fn()
        except Exception as e:  # pragma: no cover - fn guards internally
            logger.debug("Inline memory background task failed: %s", e)

    def _call_unless_stalled(self, provider: MemoryProvider, call: Callable[[], Any]) -> None:
        """Run a background provider call unless _BACKGROUND_GATE skips it (the provider has stuck calls);
        skipping costs that turn's write/prefetch but stops a wedged backend from pinning one more
        thread per fresh manager. The builtin provider is never gated."""
        if provider.name == "builtin":
            call()
            return
        key = self._registry_key(provider)
        token = object()
        skipped = self._BACKGROUND_GATE.enter(key, token, _BACKGROUND_CALL_STALL_S)
        if skipped:
            stuck, in_flight, skips = skipped
            if skips == 1 or skips % 100 == 0:
                logger.warning(
                    "Memory provider '%s' has %d background calls stuck for over %.0fs (%d in flight); "
                    "skipping its sync/prefetch until it recovers (%d skipped)", provider.name, stuck,
                    _BACKGROUND_CALL_STALL_S, in_flight, skips,
                )
            return
        ok = False
        try:
            call()
            ok = True
        finally:
            self._BACKGROUND_GATE.leave(key, token, ok=ok)

    def _registry_key(self, provider: MemoryProvider) -> tuple[str, str]:
        """Process-wide registry key: the home the providers were bound to (``initialize_all``, which may
        name another profile than the one this manager was built in), else the build-time home."""
        return ((self._bound_scope or {}).get("home_key") or self._home_key, provider.name)

    def _forget_background_future(self, future: Future) -> None:
        idle_executor = None
        with self._sync_executor_lock:
            self._background_futures.pop(future, None)
            if not self._background_futures and not self._shutting_down:
                idle_executor = self._sync_executor
                self._sync_executor = None
        if idle_executor is not None:
            # Called from the worker that just completed. wait=False queues the
            # executor sentinel without attempting to join the current thread.
            idle_executor.shutdown(wait=False, cancel_futures=False)

    def _get_sync_executor_locked(self) -> Optional[ThreadPoolExecutor]:
        """Return/create the executor while ``_sync_executor_lock`` is held."""
        if self._shutting_down:
            return None
        if self._sync_executor is None:
            try:
                # Daemon workers (see agent.daemon_pool): a provider wedged
                # on a network call must never block interpreter exit.
                from agent.daemon_pool import DaemonThreadPoolExecutor
                self._sync_executor = DaemonThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix="mem-sync",
                )
            except Exception as e:  # pragma: no cover - resource exhaustion
                logger.warning("Failed to create memory sync executor: %s", e)
                return None
        return self._sync_executor

    def _get_sync_executor(self) -> Optional[ThreadPoolExecutor]:
        """Lazily create the single-worker background executor."""
        with self._sync_executor_lock:
            return self._get_sync_executor_locked()

    def flush_pending(self, timeout: Optional[float] = None) -> bool:
        """Block until queued sync/prefetch work has drained (False on timeout).
        With a single worker, a sentinel task completing proves every earlier task ran."""
        with self._sync_executor_lock:  # idle retirement (#824) may shut the executor down concurrently
            executor = self._sync_executor
            if executor is None:
                return True
            try:
                fut = executor.submit(lambda: None)
            except RuntimeError:
                return True  # executor already shut down — nothing pending
        try:
            fut.result(timeout=timeout)
        except Exception as e:
            return isinstance(e, RuntimeError)
        return True

    def get_all_tool_schemas(self) -> list[dict[str, Any]]:
        """Collect deduplicated tool schemas from all providers; reserved core tool names are
        skipped because :meth:`add_provider` refuses to route them."""
        from tools.toolsets import _HERMES_CORE_TOOLS

        schemas: list[dict[str, Any]] = []
        seen = set()

        def _collect(provider: MemoryProvider) -> None:
            for raw_schema in provider.get_tool_schemas():
                schema = normalize_tool_schema(raw_schema)
                if schema is None:
                    logger.warning(
                        "Memory provider '%s' returned a tool schema with "
                        "no resolvable name; skipping (%r)", provider.name, raw_schema,
                    )
                elif schema["name"] not in _HERMES_CORE_TOOLS and schema["name"] not in seen:
                    schemas.append(schema)
                    seen.add(schema["name"])

        self._each_provider("get_tool_schemas() failed", _collect, level=logging.WARNING)
        return schemas

    def get_all_tool_names(self) -> set:
        return set(self._tool_to_provider)

    def has_tool(self, tool_name: str) -> bool:
        return tool_name in self._tool_to_provider

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs) -> str:
        """Route a tool call to its provider; returns a JSON string (tool_error on failure)."""
        tool_name = resolve_memory_tool_alias(tool_name, self._tool_to_provider) or tool_name
        provider = self._tool_to_provider.get(tool_name)
        if provider is None:
            return tool_error(f"No memory provider handles tool '{tool_name}'")
        scope = caller_scope(self._bound_scope, f"tool {tool_name}")
        if scope is None:
            return tool_error(refused_tool_message(tool_name))
        kwargs = {**kwargs, **scope}
        # A provider written against ``handle_tool_call(tool_name, args)`` gets only what it declares.
        accepted = self._tool_call_keywords(provider)
        if accepted is not None:
            kwargs = {k: v for k, v in kwargs.items() if k in accepted}
        given = args
        args = _redact_for_provider(args, urls=False)  # the provider may fetch a URL argument
        from hermes_cli.observability.shared_metrics_loop import record_provider_memory_call
        # t_0171c33b: card numbers in a memory tool call (a saved fact, a search) are masked before any provider.
        # Only free text (a value with whitespace) is masked: a one-token value is a selector (a URI, an id) that
        # must reach the provider exactly, or a delete/update could land on a different record.
        try:
            from agent.redact_cards import card_knob, mask_card_numbers
            card_masked = False
            if _would_mask(given, getattr(provider, "exact_text_args", {}).get(tool_name, ())):
                return tool_error(_masked_text_refused(tool_name))
            if isinstance(args, dict) and card_knob("mask_card_numbers_memory_capture"):
                masked_args = {k: mask_card_numbers(v) if isinstance(v, str) and len(v.split()) > 1 else v
                               for k, v in args.items()}
                card_masked = masked_args != args
                args = masked_args
        except Exception as e:
            return tool_error(f"Memory tool '{tool_name}' refused: card-number mask failed ({e})")
        try:
            result = provider.handle_tool_call(tool_name, args, **kwargs)
        except Exception as e:
            logger.error("Memory provider '%s' handle_tool_call(%s) failed: %s", provider.name, tool_name, e)
            record_provider_memory_call(provider.name, tool_name, args, raised=True)
            return tool_error(f"Memory tool '{tool_name}' failed: {e}")
        record_provider_memory_call(provider.name, tool_name, args, result)
        if card_masked:
            result = _note_card_masked(result)
        return result

    def on_turn_start(self, turn_number: int, message: str, *, turn_shared: bool = False, turn_uncounted: bool = False,
                      **kwargs) -> dict[Any, Any]:
        """Tick every provider. Returns {id(provider): handle} for each provider whose on_turn_start
        returned a non-None handle AND whose prefetch() takes ``turn_handle``; the caller keeps
        this dict for the turn and passes it to prefetch_all(turn_handles=...)."""
        self.note_turn(turn_shared, turn_uncounted)
        handles: dict[Any, Any] = {}
        if self._fork_turn_hooks_suppressed() or not self._owner_allows("on_turn_start"):
            return handles
        # previous_message is earlier user text, so it is scrubbed with the message (one learned-token set). The rest
        # are identity/runtime values, raw as in sync_all: masking a phone-number author_id merges two senders.
        if "previous_message" in kwargs:
            message, previous = _redact_for_provider(message, kwargs["previous_message"])
            kwargs = {**kwargs, "previous_message": previous}
        else:
            message = _redact_for_provider(message)

        def _tick(p: MemoryProvider) -> None:
            # A provider written before the author kwargs declares (turn_number, message) only; it still gets its tick.
            params = _signature_params(p.on_turn_start)
            accepted = kwargs if params is None or _has_var_kwargs(params) else {k: v for k, v in kwargs.items() if k in params}
            handle = p.on_turn_start(turn_number, message, **accepted)
            if handle is not None:
                prefetch_params = _signature_params(p.prefetch)
                if prefetch_params is not None and "turn_handle" in prefetch_params:
                    handles[id(p)] = handle

        self._each_provider("on_turn_start failed", _tick)
        return handles

    def on_session_end(self, messages: list[dict[str, Any]]) -> None:
        if (self._fork_turn_hooks_suppressed() or not self._cron_retention.admits_session_end(messages)
                or not self._owner_allows("on_session_end") or self._group_chat_kept_out(this_turn=False)):
            return
        kept = self._rows_to_hand_over(messages or [])
        if messages and not kept:
            return
        redacted = _redact_messages_for_egress(kept) or []
        self._each_provider("on_session_end failed", lambda p: p.on_session_end(redacted), level=logging.WARNING,
                            exc_info=True)

    def commit_session_boundary_async(self, messages: list[dict[str, Any]], *, new_session_id: str,
                                      parent_session_id: str = "", reason: str = "new_session") -> None:
        """Queue old-session extraction + provider rebinding as ONE serialized task.

        ``on_session_end`` (LLM-bound, seconds) must run strictly BEFORE ``on_session_switch`` rebinds
        provider state; an ad-hoc thread raced the inline switch and misattributed transcripts.

        Running extraction inline blocked the /new command for the whole LLM round-trip (#16454); running it
        on an ad-hoc thread raced the inline switch — providers key off internal state, so a late
        ``on_session_end`` ran against post-switch bindings (transcript misattributed to the new session id,
        double-ingest of the old turn buffer, new-session buffers cleared).
        Submitting BOTH hooks as one task on the manager's single background worker gives both properties at
        a single chokepoint: the caller returns immediately, and the worker's FIFO order serializes
        end→switch against every other provider write (per-turn ``sync_all``, prefetches), which already
        share the same worker. If the executor is unavailable, ``_submit_background`` degrades to inline
        execution — the pre-#16454 synchronous behavior, slow but correct.
        """
        if not self._providers or not self._owner_allows("session_boundary"):
            return
        snapshot = list(messages or [])

        def _run() -> None:  # both hooks already guard per-provider
            try:
                self.on_session_end(snapshot)
            except Exception as e:  # pragma: no cover
                logger.warning("Session-boundary extraction failed: %s", e)
            try:
                self.on_session_switch(new_session_id, parent_session_id=parent_session_id, reset=True, reason=reason)
            except Exception as e:  # pragma: no cover
                logger.warning("Session-boundary switch failed: %s", e)

        self._submit_background(_run)

    def on_session_switch(self, new_session_id: str, *, parent_session_id: str = "", reset: bool = False,
                          rewound: bool = False, **kwargs) -> None:
        """Notify providers that ``AIAgent.session_id`` rotated without teardown
        (``/resume``, ``/branch``, ``/reset``, ``/new``, compression). ``rewound=True``
        (``/undo``): same id, truncated transcript."""
        if not new_session_id or not self._owner_allows("on_session_switch"):
            return
        if self._history is not None:
            self._history.session_id = new_session_id
        if rewound:  # forward only when set so it never pollutes providers' **kwargs
            kwargs["rewound"] = True
        self._each_provider(
            "on_session_switch failed",
            lambda p: p.on_session_switch(new_session_id, parent_session_id=parent_session_id, reset=reset, **kwargs),
        )

    @staticmethod
    def _checkpoint_api_version(provider: MemoryProvider) -> Optional[int]:
        """Provider's advertised pre-compress checkpoint API version; None if unparseable."""
        try:
            return int(getattr(provider, "pre_compress_checkpoint_api_version", _LEGACY_PRE_COMPRESS_API_VERSION))
        except (TypeError, ValueError):
            return None

    def supports_pre_compress_checkpoint(self, api_version: int = PRE_COMPRESS_CHECKPOINT_API_VERSION) -> bool:
        """Return whether an active provider guarantees checkpoint API support."""
        versions = (self._checkpoint_api_version(p) for p in self._providers)
        return any(v is not None and v >= api_version for v in versions)

    def on_pre_compress(self, messages: list[dict[str, Any]], *,
                        evidence_messages: Optional[list[dict[str, Any]]] = None, require_checkpoint: bool = False,
                        checkpoint_api_version: int = PRE_COMPRESS_CHECKPOINT_API_VERSION) -> str:
        """Notify providers before compression; return their combined summary-prompt text.

        ``messages`` is the raw v1 transcript; ``evidence_messages`` is the host-normalized list handed
        only to checkpoint (v2+) providers. With ``require_checkpoint`` at least one checkpoint provider
        must succeed — its exception propagates so the caller keeps the uncompressed transcript. Not gated
        for forks (``_fork_turn_hooks_suppressed``): the checkpoint is why a fork holds a provider, so a v2
        provider must save here whatever its non-primary write scope.
        """
        if not self._owner_allows("on_pre_compress"):
            if require_checkpoint:  # the caller keeps the uncompressed transcript
                raise RuntimeError("Memory pre-compress checkpoint refused; see `hermes logs errors`")
            return ""
        if not require_checkpoint:
            if self._group_chat_kept_out(this_turn=False):
                return ""
            kept, evidence_messages = self._rows_to_hand_over(messages), self._rows_to_hand_over(evidence_messages)
            if messages and not kept:
                return ""
            messages = kept
        parts = []
        checkpoint_succeeded = False
        messages, evidence_messages = _redact_for_provider(
            provider_visible_messages(messages or []),
            provider_visible_messages(evidence_messages),
        )
        for provider in self._providers:
            version = self._checkpoint_api_version(provider)
            if version is None:
                version = _LEGACY_PRE_COMPRESS_API_VERSION
            is_checkpoint_provider = version >= checkpoint_api_version
            use_evidence = is_checkpoint_provider and evidence_messages is not None
            provider_messages = evidence_messages if use_evidence else messages
            kwargs: dict[str, Any] = {}
            # v1 providers and bare-shape v2 providers never see the signal.
            if is_checkpoint_provider and _accepts_require_checkpoint(provider.on_pre_compress):
                kwargs["require_checkpoint"] = require_checkpoint
            try:
                result = provider.on_pre_compress(provider_messages, **kwargs)
                if result and result.strip():
                    parts.append(result)
                checkpoint_succeeded = checkpoint_succeeded or is_checkpoint_provider
            except Exception as e:
                logger.debug("Memory provider '%s' on_pre_compress failed: %s", provider.name, e)
                if require_checkpoint and is_checkpoint_provider:
                    raise
        if require_checkpoint and not checkpoint_succeeded:
            raise RuntimeError(
                f"No active memory provider completed pre-compress checkpoint API v{checkpoint_api_version}"
            )
        return "\n\n".join(parts)

    @staticmethod
    def _provider_memory_write_metadata_mode(provider: MemoryProvider) -> str:
        """How to pass metadata to ``on_memory_write``: "keyword", "positional", or "legacy" (none)."""
        params = _signature_params(provider.on_memory_write)
        if params is None or _has_var_kwargs(params) or "metadata" in params:
            return "keyword"
        accepted = sum(p.kind is not inspect.Parameter.VAR_POSITIONAL for p in params.values())
        return "positional" if accepted >= 4 else "legacy"

    def on_memory_write(self, action: str, target: str, content: str,
                        metadata: Optional[dict[str, Any]] = None) -> None:
        """Notify external providers when the built-in memory tool writes (skips builtin, the source)."""
        if not self._owner_allows("on_memory_write"):
            return
        content, metadata = _redact_for_provider(content, dict(metadata or {}))

        def _notify(provider: MemoryProvider) -> None:
            mode = self._provider_memory_write_metadata_mode(provider)
            if mode == "legacy":
                provider.on_memory_write(action, target, content)
            elif mode == "positional":
                provider.on_memory_write(action, target, content, dict(metadata or {}))
            else:
                provider.on_memory_write(action, target, content, metadata=dict(metadata or {}))

        external = [p for p in self._providers if p.name != "builtin"]
        self._each_provider("on_memory_write failed", _notify, providers=external)

    # Actions mirrored to external providers; non-mutating results (errors, staged) are
    # filtered by ``notify_memory_tool_write`` first.
    _MIRRORED_MEMORY_ACTIONS = {"add", "replace", "patch", "remove"}

    @staticmethod
    def _memory_tool_result_succeeded(result: Any) -> bool:
        """True only when the built-in memory tool actually committed a write. Fails closed (non-JSON,
        non-dict, missing ``success``, staged for approval) so providers never mirror a write that did not land."""
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except Exception:
                return False
        return isinstance(result, dict) and result.get("success") is True and result.get("staged") is not True

    def notify_memory_tool_write(self, tool_result: Any, tool_args: dict[str, Any], *,
                                 build_metadata: Optional[Callable[[], dict[str, Any]]] = None,
                                 scope_version: Optional[str] = None) -> None:
        """Mirror a built-in memory tool call to external providers.

        Gates on a committed write, expands single-op and batched ``operations`` shapes, keeps only
        mutating actions, and forwards ``old_text`` plus provenance from ``build_metadata``. An add
        the store reports as already present changed nothing and is not mirrored, so repeated
        identical writes reach a provider once. ``scope_version`` is the target's committed content
        version after the write (``MemoryStore.committed_version``).
        ``previous_content`` comes only from the committed store result, never the search
        argument: a partial provider registry cannot safely resolve that argument itself.
        """
        if not self._memory_tool_result_succeeded(tool_result):
            return
        result = json.loads(tool_result) if isinstance(tool_result, str) else tool_result
        if result.get("unchanged") is True:
            return
        target = str(tool_args.get("target") or "memory")
        operations = tool_args.get("operations")
        batched = isinstance(operations, list) and bool(operations)
        unchanged = set(result.get("unchanged_operations") or ()) if batched else set()
        for index, op in enumerate(operations if batched else [tool_args], start=1):
            action = str(op.get("action") or "") if isinstance(op, dict) else ""
            if action not in self._MIRRORED_MEMORY_ACTIONS or index in unchanged:
                continue
            try:
                metadata = dict(build_metadata() if build_metadata else {})
                metadata.pop("previous_content", None)
                if scope_version:
                    metadata["scope_version"] = scope_version
                old_text = op.get("old_text")
                if old_text:
                    metadata["old_text"] = str(old_text)
                field = {"replace": "replaced", "patch": "patched", "remove": "removed"}.get(action)
                if field:
                    if batched:
                        entries = result.get(f"{field}_entries", {})
                        previous = entries.get(str(index), entries.get(index)) if isinstance(entries, dict) else None
                    else:
                        previous = result.get(f"{field}_entry")
                        if field == "patched" and previous is None:
                            previous = result.get("patched_entry_before")
                    if isinstance(previous, str) and previous:
                        metadata["previous_content"] = previous
                mirrored_action, content = action, str(op.get("content") or op.get("new_text") or "")
                if action == "patch":
                    # To a provider a patch replaced the whole entry with its edited form; mirror it as
                    # that replace, with the entry the store reports, so providers that know
                    # add/replace/remove handle it unchanged.
                    if batched:
                        after_entries = result.get("patched_entries_after") or {}
                        after = after_entries.get(str(index), after_entries.get(index))
                    else:
                        after = result.get("patched_entry_after")
                    mirrored_action, content = "replace", str(after or "")
                self.on_memory_write(mirrored_action, target, content, metadata=metadata)
            except Exception as e:
                logger.debug("notify_memory_tool_write failed for op %s: %s", action, e)

    def on_delegation(self, task: str, result: str, *, child_session_id: str = "", **kwargs) -> None:
        if self._fork_turn_hooks_suppressed() or not self._owner_allows("on_delegation") or self._group_chat_kept_out():
            return
        task, result = _redact_for_provider(task, result)
        self._each_provider(
            "on_delegation failed",
            lambda p: p.on_delegation(task, result, child_session_id=child_session_id, **kwargs),
        )

    def claim_teardown(self, *, session_end: bool) -> bool:
        """Claim extraction + ``shutdown_all()`` for end-of-session shutdown or soft release. The first
        claimer wins and the loser skips, so the two never overlap and providers (no idempotency
        contract) are never shut down twice. Session-end callers may re-claim (the gateway claims before
        its flush, then ``shutdown_memory_provider`` claims again); a soft release is once-only and also
        loses to a manager another owner is already draining."""
        with self._sync_executor_lock:
            if self._teardown_claim is None and (session_end or not self._shutting_down):
                self._teardown_claim = "session_end" if session_end else "soft_release"
                return True
            return session_end and self._teardown_claim == "session_end"

    def release_soft(self) -> None:
        """Soft release (cache eviction, CLI agent rebuild): stop provider writer threads, which otherwise leak
        one per evicted agent, WITHOUT on_session_end(): sweeps commit first and a pending session end owns
        both. Flush first, since shutdown_all()'s short drain would cancel writes the old worker finished."""
        if self.claim_teardown(session_end=False):
            self.flush_pending(timeout=10)
            self.shutdown_all()

    def shutdown_all(self) -> None:
        """Drain the background executor (bounded), then shut providers down in reverse order."""
        self._drain_sync_executor()
        if self._history is not None:
            self._history.session_id = ""
            self._history = None
        self._each_provider("shutdown failed", lambda p: p.shutdown(), level=logging.WARNING,
                            providers=self._providers[::-1])

    @property
    def shutdown_drain_state(self) -> dict[str, Any]:
        """Snapshot of the most recent bounded shutdown drain outcome."""
        with self._sync_executor_lock:
            return dict(self._shutdown_drain_state)

    def _drain_sync_executor(self) -> None:
        """Give queued FIFO work a bounded chance, then abandon explicitly."""
        with self._sync_executor_lock:
            self._shutting_down = True
            executor = self._sync_executor
            self._sync_executor = None
            tracked = dict(self._background_futures)
            self._shutdown_drain_state = {
                "status": "draining" if executor is not None else "drained",
                "abandoned_writes": 0, "abandoned_prefetches": 0,
                "active_tasks": sum(not future.done() for future in tracked),
            }
        if executor is None:
            return

        # shutdown(wait=False) closes submission without touching the FIFO; waiting on the
        # tracked futures lets the worker run every queued task in order up to the deadline.
        executor.shutdown(wait=False, cancel_futures=False)
        _, pending = wait(tuple(tracked), timeout=_SYNC_DRAIN_TIMEOUT_S)
        cancelled = [tracked[future] for future in pending if future.cancel()]
        active_tasks = len(pending) - len(cancelled)
        abandoned_prefetches = cancelled.count("prefetch")
        abandoned_writes = len(cancelled) - abandoned_prefetches
        with self._sync_executor_lock:
            self._shutdown_drain_state.update(
                status="timed_out" if pending else "drained", abandoned_writes=abandoned_writes,
                abandoned_prefetches=abandoned_prefetches, active_tasks=active_tasks,
            )
        if not pending:
            return
        logger.warning(
            "Memory shutdown drain timed out after %.2fs; abandoning %d queued "
            "memory write(s) and %d queued prefetch(es); %d active task(s) remain detached",
            _SYNC_DRAIN_TIMEOUT_S, abandoned_writes, abandoned_prefetches, active_tasks,
        )

    def initialize_for_agent(self, say: Optional[Callable[[str], None]] = None, **kwargs) -> bool:
        """``initialize_all`` for an agent build; True while an external provider is still served. One
        refused by ``claim_instance`` is dropped and logged, and ``say`` (the agent's startup warning
        sink) tells the user this profile now runs without it."""
        before = [p for p in self._providers if p.name != "builtin"]
        self.initialize_all(**kwargs)
        for provider in (p for p in before if not any(p is kept for kept in self._providers)):
            logger.warning("Memory provider %r is disabled for this profile: its provider instance was refused "
                           "(%s; the refusal line above names the reason and both homes). Other memory "
                           "providers are unaffected.", provider.name, SHARED_INSTANCE_REFUSAL)
            if say is not None:
                say(f"⚠️ Memory provider {provider.name!r} is disabled for this profile: its provider instance was "
                    "refused. Built-in memory still works; the operator can see why with `hermes logs errors`.")
        return self._has_external

    def initialize_all(self, session_id: str, **kwargs) -> None:
        """Initialize all providers, injecting ``hermes_home`` so they resolve profile-scoped paths."""
        if "hermes_home" not in kwargs:
            from hermes_constants import get_hermes_home
            kwargs["hermes_home"] = str(get_hermes_home())
        self._bound_scope = bound_scope(kwargs["hermes_home"], kwargs.get("agent_identity"))
        _context = kwargs.get("agent_context")
        self._agent_context = _context if isinstance(_context, str) and _context.strip() else "primary"
        self._cron_retention = CronRunRetention(self._agent_context)
        self._chat_type = str(kwargs.get("chat_type") or "")
        # One instance, one profile: never rebind an instance another profile's manager bound (#140058).
        for provider in [p for p in self._providers if p.name != "builtin"]:
            if not claim_instance(provider, kwargs["hermes_home"], manager=self):
                self._drop_provider(provider)
        if self._history is not None:
            self._history.session_id = ""
        self._history = (SessionHistory(session_id, kwargs["hermes_home"], _redact_for_provider)
                         if self._agent_context == "primary" else None)
        if self._history is not None:
            store = SessionMemory(self._history.read)
            observers: list[MemoryProvider] = [
                p for p in self._providers
                if getattr(type(p), "bind_store", MemoryProvider.bind_store) is not MemoryProvider.bind_store
            ]
            self._each_provider("history binding failed", lambda p: p.bind_store(store), providers=observers)

        def _init(p: MemoryProvider) -> None:
            p.initialize(session_id=session_id, **kwargs)
            try:
                self._reindex_provider(p)  # tools gated on init-time config join the routing table
            except Exception as e:
                logger.warning("Memory provider '%s' re-index after init failed: %s", p.name, e)

        self._each_provider("initialize failed", _init, level=logging.WARNING)
