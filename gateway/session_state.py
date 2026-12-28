"""Per-session gateway state in one container (replaces ~19 session_key-keyed dicts on
GatewayRunner that bred boundary drift and wholesale-reset races).  Scopes follow where each dict
was CLEARED: ``turn`` at the end of every turn; ``conversation`` at conversation boundaries (/new,
/resume, auto-reset, expiry); ``persistent`` fields have their own lifecycles."""

from __future__ import annotations

from collections.abc import MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Callable, Dict, Iterator, List, NamedTuple, Optional, Tuple

# /fast stores "priority" or None (explicit normal), so key PRESENCE decides, not truthiness.
_UNSET_TIER = object()
SERVICE_TIER_UNSET = _UNSET_TIER  # public alias


@dataclass
class TurnState:
    """State scoped to one running gateway turn.  ``lease_tokens`` is NOT touched by
    ``clear()``: ``_release_turn_lease`` owns it (release exactly once)."""

    agent: Any = None  # running AIAgent (or _AGENT_PENDING_SENTINEL); None = idle
    # The MessageEvent that opened the running turn and the live TurnContext: a successful busy
    # redirect re-anchors both to the redirecting message (#115001).
    event: Any = None
    ctx: Any = None
    # The queued follow-up the turn is running now (its own sender's turn, see ``running_event``).
    follow_up_event: Any = None
    started_ts: float = 0.0  # 0.0 = not running
    lease: Any = None  # cross-process active-session slot lease
    busy_ack_ts: float = 0.0  # debounce; 0.0 = never acked
    # True from the moment /stop (or /new) starts tearing this turn down until the slot is released.
    # The slot is freed only at the END of that teardown (durable marker write, adapter interrupt),
    # so a command the busy path would reject waits on this instead of bouncing.
    stopping: bool = False
    # Last INFO log of PHASE=lease_flush_queued. Not reset by clear(): the slot clears BEFORE the
    # flush it debounces, and the requeue back-off re-queues the same wake about once a second.
    flush_log_ts: float = 0.0
    # Ends the turn while it is still in pre-agent setup (``run_turn_setup_guard``); None otherwise.
    setup_stop: Optional[Callable[[], bool]] = None
    # Held turn-lease tokens keyed by acquiring run generation: release/rebind resolve the
    # token for their own generation, so a displaced turn's unwind frees only its own lease and
    # never a successor's (an evicted turn and its replacement may both hold one briefly).
    lease_tokens: dict[int, Any] = field(default_factory=dict)
    # Agents taken out of the cache while this turn still ran them (a one-turn ``model_override``
    # agent): ``_release_running_agent_state`` releases them once the slot clears.
    retired_agents: list[Any] = field(default_factory=list)

    def started_at(self) -> Optional[datetime]:
        """When the running turn started (an in-band follow-up re-stamps the clock); None when idle."""
        return datetime.fromtimestamp(self.started_ts, UTC) if self.started_ts else None

    def running_event(self) -> Any:
        """The event whose input the worker is running now: a drained queued follow-up, else the
        opener. A steer or redirect folds into THIS one, so it clears the actor approvals read."""
        return self.follow_up_event if self.follow_up_event is not None else self.event

    @contextmanager
    def running_follow_up(self, event: Any) -> Iterator[None]:
        """Run *event* (a queued follow-up) as the slot's running turn; restore the outer one on
        exit unless the slot was cleared or rebound meanwhile."""
        previous, self.follow_up_event = self.follow_up_event, event
        try:
            yield
        finally:
            if self.follow_up_event is event:
                self.follow_up_event = previous

    def clear(self) -> None:
        """Reset the per-turn slot.  The caller pops ``lease`` first to release it."""
        self.agent = self.lease = self.event = self.ctx = self.follow_up_event = self.setup_stop = None
        self.started_ts = self.busy_ack_ts = 0.0
        self.stopping = False


@dataclass
class ConversationState:
    """State scoped to one conversation (survives turns, not boundaries)."""

    # A /model route only this process has: a one-turn model, a pick on its way to the pin store, or one the
    # pin alone cannot rebuild. The choice itself is the chat's pin (gateway/chat_model_pins.py).
    model_override: Optional[dict[str, Any]] = None
    model_pick_count: int = 0  # /model commits, a clear included: how a caller sees that its command landed
    one_turn_restore: Optional[dict[str, Any]] = None  # /model --once snapshot
    reasoning_override: Optional[dict[str, Any]] = None  # /reasoning override
    # One-shot: /reasoning already announced this effort before agent re-init.
    announced_reasoning_effort: Optional[str] = None
    service_tier_override: Any = _UNSET_TIER  # /fast: "priority" or None; _UNSET_TIER = absent
    last_resolved_model: str = ""  # last successfully-resolved non-empty model
    queued_events: list[Any] = field(default_factory=list)  # /queue overflow FIFO (head in adapter)
    # User /queue items held by /stop: no drain/rescue/promotion reads this; only /queue run|clear
    # or a session boundary empties it (gateway/queue_mgmt.py, spec 2026-10-12 D14).
    held_queue: list[Any] = field(default_factory=list)
    # Mid-turn /model X, /reasoning X, /fast X in typed order (nothing replaced): each runs as the command
    # at the session's next idle moment (run_busy.take_deferred_setting); a field so clear() drops it.
    deferred_settings: list[Any] = field(default_factory=list)
    # Follow-up the drain popped that no turn has claimed yet (queue_mgmt.mark_inflight).
    inflight_followup: Any = None
    # A person steer was accepted since the last drain and its place is marked on the items ahead
    # of it (queue_mgmt.record_steer_place, t_1eb0a176).
    steer_place_recorded: bool = False
    steer_place_generation: Optional[int] = None  # the run generation that recorded it (#698 a8fedabe6cb6)
    automatic_turns_paused: Optional[bool] = None  # None: hydrate the durable /stop marker
    sidecar_notes: list[str] = field(default_factory=list)  # one-shot must-deliver notes
    ephemeral_pin: Optional[tuple[Any, ...]] = None  # pinned session-context (change_key, text, redact_pii)
    # (channel_prompt, parent_chat_id) of the last non-internal turn; internal events reuse it
    channel_pin: Optional[tuple[Optional[str], Optional[str]]] = None
    vc_last: Optional[str] = None  # last voice-channel context delivered

    def clear(self) -> None:
        """Reset every field to its default, so new fields are cleared automatically."""
        self.__dict__.update(ConversationState().__dict__)


@dataclass
class PersistentState:
    """State with its own lifecycle — NOT cleared wholesale by turn or boundary resets
    (approvals/update prompts ARE cleared, individually, by the boundary security funnel)."""

    approvals: Optional[dict[str, Any]] = None  # {"command": ..., "pattern_key": ...}
    update_prompt_pending: bool = False  # /update prompt awaiting a reply
    native_image_paths: list[str] = field(default_factory=list)  # consumed one-shot
    native_media: dict[str, Any] = field(default_factory=dict)  # {"audio", "video", "video_audio"}; consumed one-shot
    # Legacy runner-level pending text (flushed on shutdown); not the adapter-level one.
    pending_command_text: Optional[str] = None
    run_generation: int = 0  # monotonic; NEVER reset (stale-run detection depends on it)
    # Highest run generation explicitly INVALIDATED (/stop, /new, reset, eviction via
    # ``_invalidate_session_run_generation``). A generation <= this is "stopped and draining"; a
    # generation above it that is merely no longer current was SUPERSEDED by a later inbound's own
    # ``_begin_session_run_generation`` and is a live turn (t_d659b247: the turn-lease stale test
    # must read this, not currency, or a turn still flushing its reply is treated as a zombie).
    invalidated_run_generation: int = 0
    # Highest generation a USER reset (/new, /reset, /resume) invalidated, recorded at its scope clear:
    # a stopped turn's unread steer at or below it is dropped and counted, not held (PR-B, t_1eb0a176).
    user_reset_generation: int = 0
    # Generation of the last turn actually STARTED here (written at turn start, never by invalidation): a
    # stopped turn's late leftover is held only while it is still the last turn started (PR-B F2).
    last_turn_generation: int = 0
    # Highest generation invalidated by a /stop, busy /queue run or busy /new (_interrupt_and_clear_session): only
    # such a turn holds its late leftover; one invalidated by eviction alone drops it as ea07 (Prism 514a6f584439).
    person_invalidated_generation: int = 0
    # Consecutive hygiene compression failures (the in-agent ladder is unreachable: hygiene builds
    # a FRESH AIAgent per run).  Reset on success; process-local, mirrored to the DB by run.py.
    # Monotonic run-generation counter (#28686). NEVER reset: clearing it would break stale-run detection.
    # The in-agent compressor escalates repeat timeouts via ContextCompressor._consecutive_timeout_failures,
    # but hygiene builds a FRESH AIAgent per run and bind_session_state() zeroes that counter, so the
    # in-agent ladder is structurally unreachable from the gateway. Tracking the streak here — outside the
    # per-run agent — lets hygiene escalate its cooldown instead of retrying on a flat interval forever.
    # Reset on a successful compression, not by turn/boundary resets. PROCESS-LOCAL, deliberately:
    # `PersistentState` means "survives turn and boundary resets", NOT "survives a restart" — this field has
    # no disk flush (unlike `pending_command_text` above, #72680), so a gateway restart drops escalation
    # back to rung 1 while the DB-backed deadline itself survives (#74136). Keying on `session_key` rather
    # than `session_id` is what buys correctness across compaction ROTATION (the sid changes, the chat does
    # not). gateway.run mirrors this value to the DB keyed by session_key so the same semantics also survive
    # gateway restarts.
    hygiene_failure_streak: int = 0
    # Identity of the request last re-run after a compression-exhaustion reset (#137565): the same
    # request exhausting the fresh session too is not re-run again. Process-local.
    exhaustion_replayed: Optional[str] = None


@dataclass
class SessionState:
    """All per-session gateway state, grouped by lifecycle scope."""

    turn: TurnState = field(default_factory=TurnState)
    conversation: ConversationState = field(default_factory=ConversationState)
    persistent: PersistentState = field(default_factory=PersistentState)


# --- Legacy dict-view adapters: tests read/write the old dict attributes directly
# (``runner._running_agents = {}``); each view is a LIVE MutableMapping over one field.


class _FieldSpec(NamedTuple):
    """One legacy dict: scope attr, field name, default factory, presence test."""
    scope: str
    name: str
    default: Callable[[], Any]
    is_present: Callable[[Any], bool]


def _spec(scope: str, name: str, default: Any) -> _FieldSpec:
    """``default`` is a type (presence = truthiness) or a sentinel (presence = ``is not``)."""
    if isinstance(default, type):
        return _FieldSpec(scope, name, default, bool)
    return _FieldSpec(scope, name, lambda: default, lambda v: v is not default)


class _RunnerView(MutableMapping):
    """Shared plumbing: live view over ``runner._sessions``, dict-comparable."""

    __slots__ = ("_runner",)

    def __init__(self, runner: Any) -> None:
        self._runner = runner

    def _sessions(self) -> dict[str, SessionState]:
        return self._runner.__dict__.get("_sessions") or {}

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __eq__(self, other: object) -> bool:  # Mapping has no __eq__; tests compare to dicts
        if isinstance(other, (dict, MutableMapping)):
            return dict(self.items()) == dict(other)
        return NotImplemented


class SessionFieldView(_RunnerView):
    """Live dict-like view of one SessionState field across sessions."""

    __slots__ = ("_spec",)

    def __init__(self, runner: Any, spec: _FieldSpec) -> None:
        super().__init__(runner)
        self._spec = spec

    def _value(self, state: SessionState) -> Any:
        return getattr(getattr(state, self._spec.scope), self._spec.name)

    def _set(self, state: SessionState, value: Any) -> None:
        setattr(getattr(state, self._spec.scope), self._spec.name, value)

    def _present(self, key: Any) -> Optional[SessionState]:
        """The session state for ``key`` if its field is present, else None."""
        state = self._sessions().get(key)
        return state if state is not None and self._spec.is_present(self._value(state)) else None

    def _held(self, key: str) -> SessionState:
        state = self._present(key)
        if state is None:
            raise KeyError(key)
        return state

    def __getitem__(self, key: str) -> Any:
        return self._value(self._held(key))

    def __setitem__(self, key: str, value: Any) -> None:
        self._set(self._runner._session_state(key), value)

    def __delitem__(self, key: str) -> None:
        self._set(self._held(key), self._spec.default())

    def __iter__(self) -> Iterator[str]:
        return (k for k in list(self._sessions()) if self._present(k) is not None)

    def __contains__(self, key: object) -> bool:
        return self._present(key) is not None

    def clear(self) -> None:  # avoid MutableMapping's popitem loop
        for state in list(self._sessions().values()):
            self._set(state, self._spec.default())

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return f"SessionFieldView({self._spec.scope}.{self._spec.name}, {dict(self.items())!r})"


# One spec per legacy dict attribute.
LEGACY_FIELD_SPECS: dict[str, _FieldSpec] = {
    "_running_agents": _spec("turn", "agent", None),
    "_session_model_overrides": _spec("conversation", "model_override", None),
    # Every view the runner binds needs its row here (``legacy_dict_property`` raises KeyError at import
    # otherwise). Product code reads SessionState; these serve the fork tests that still set the dicts.
    "_running_agents_ts": _spec("turn", "started_ts", float),
    "_active_session_leases": _spec("turn", "lease", None),
    "_busy_ack_ts": _spec("turn", "busy_ack_ts", float),
    "_session_run_generation": _spec("persistent", "run_generation", int),
    "_pending_one_turn_model_restores": _spec("conversation", "one_turn_restore", None),
    "_session_reasoning_overrides": _spec("conversation", "reasoning_override", None),
    "_session_service_tier_overrides": _spec("conversation", "service_tier_override", _UNSET_TIER),
    "_last_resolved_model": _spec("conversation", "last_resolved_model", str),
    "_queued_events": _spec("conversation", "queued_events", list),
    "_held_queues": _spec("conversation", "held_queue", list),
    "_pending_turn_sidecar_notes": _spec("conversation", "sidecar_notes", list),
    "_session_ephemeral_pin": _spec("conversation", "ephemeral_pin", None),
    "_session_vc_last": _spec("conversation", "vc_last", None),
    "_pending_approvals": _spec("persistent", "approvals", None),
    "_update_prompt_pending": _spec("persistent", "update_prompt_pending", bool),
    "_pending_native_image_paths_by_session": _spec("persistent", "native_image_paths", list),
    "_pending_messages": _spec("persistent", "pending_command_text", None),
}


def _legacy_property(make_view: Callable[[Any], MutableMapping], doc: str) -> property:
    """Dict-shaped @property over a live view; the setter takes a plain dict (test pattern
    ``runner._X = {...}``): reset the field on every session, then apply the entries."""

    def fset(self: Any, mapping: Optional[dict[Any, Any]]) -> None:
        view = make_view(self)
        view.clear()
        view.update(mapping or {})

    return property(make_view, fset, lambda self: make_view(self).clear(), doc=doc)


def legacy_dict_property(attr_name: str) -> property:
    """Legacy dict-shaped @property for one migrated attribute."""
    spec = LEGACY_FIELD_SPECS[attr_name]
    return _legacy_property(
        lambda self: SessionFieldView(self, spec),
        f"Legacy dict view over SessionState.{spec.scope}.{spec.name} (for pre-SessionState tests).",
    )
