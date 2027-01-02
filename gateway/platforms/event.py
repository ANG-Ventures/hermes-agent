"""Inbound message event types shared by every gateway platform adapter.

A leaf module: adapters, helpers and the runner import it, so it must not import from
gateway.platforms.*.
"""

import asyncio
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from itertools import count
from typing import Any, Dict, List, Optional, cast

from gateway import inbound_record, written
from gateway.session import SessionSource

logger = logging.getLogger(__name__)

next_arrival = count(1).__next__  # the order in which this process got what people said

_UNSET_SOURCE: SessionSource = cast(SessionSource, None)

# Desktop attachment reference tags prepended by buildContextText before the
# user's visible text (e.g. "@image:/tmp/foo.png\n\n/moa ask something").
# Strip these when detecting slash commands so a media-ref prefix does not hide
# a slash token from MessageEvent.is_command() / get_command().
# The pattern matches to end-of-line (not just whitespace-bounded) to handle
# Windows paths that may contain spaces (e.g. "C:\Users\John Doe\image.png").
_ATTACHMENT_REF_RE = re.compile(r"^(?:@(?:image|file|url):[^\n]+\n?)+", re.IGNORECASE)

_MAX_FILENAME_CHARS = 255


def clean_attachment_filename(name: object) -> str:
    """An untrusted attachment filename reduced to a display-safe basename; ``""`` when unusable.

    Directory parts (either separator), control and format characters (CR/LF, NUL, bidi
    overrides) are dropped and the length is capped with the extension kept. Never a storage
    path: callers keep their own random cache names."""
    if not isinstance(name, str):
        return ""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if unicodedata.category(ch) not in {"Cc", "Cf"}).strip()
    if base in {"", ".", ".."}:
        return ""
    if len(base) > _MAX_FILENAME_CHARS:
        stem, dot, ext = base.rpartition(".")
        keep = f"{dot}{ext}" if stem and len(ext) <= 16 else ""
        base = base[: _MAX_FILENAME_CHARS - len(keep)] + keep
    return base


# The producers ``MessageEvent.turn_origin`` can name: each one only Hermes itself runs.
# "process_notification": a background process's completion, watch match or liveness tick.
# "delegation_result": an async delegation's result re-entering its parent session.
# "kanban_wake": a Kanban card's terminal event waking the session subscribed to it.
TURN_ORIGINS = frozenset({"process_notification", "delegation_result", "kanban_wake"})


class MessageType(Enum):
    """Types of incoming messages."""
    TEXT = "text"
    LOCATION = "location"
    PHOTO = "photo"
    VIDEO = "video"
    AUDIO = "audio"
    VOICE = "voice"
    DOCUMENT = "document"
    STICKER = "sticker"
    COMMAND = "command"  # /command style


def closing_turn(exc: BaseException | None, owner: asyncio.Task | None) -> bool:
    """GC is closing the coroutine: a GeneratorExit, or an error a cleanup raised while one propagated
    (a ContextVar reset run from the closing thread's context raises ValueError)."""
    if isinstance(exc, GeneratorExit):
        return True
    # An inner generator can fail during its own close while the turn is still running.
    try:
        if owner is not None and asyncio.current_task() is owner:
            return False
    except RuntimeError:  # finalizer thread has no running loop
        pass
    seen = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, GeneratorExit):
            return True
        seen.add(id(exc))
        exc = exc.__context__
    return False


def abandon_processing(adapter: Any, event: Any) -> None:
    """Drop a turn marker from a finalizer. Never resolve plugins or run async hooks here."""
    if event is not None and (cleanup := getattr(type(adapter), "on_processing_abandoned", None)):
        cleanup(adapter, event)


class ProcessingOutcome(Enum):
    """Result classification for message-processing lifecycle hooks."""
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"


@dataclass
class MessageEvent:
    """Incoming message from a platform — the normalized shape all adapters produce."""
    text: str
    message_type: MessageType = MessageType.TEXT
    # Author, mirrored from ``source`` for per-message prompt builders; None for non-IM sources.
    user_id: Optional[str] = None
    user_name: Optional[str] = None
    # None only in isolated unit tests; production always sets it. Typing it Optional
    # exposes ~60 unguarded ``.source.<attr>`` reads, so that is a separate change.
    source: SessionSource = _UNSET_SOURCE
    raw_message: Any = None
    message_id: Optional[str] = None
    # What the platform names this delivery by, from an adapter that sets no ``message_id``; beside one, which version
    # of that message it is (Slack: as sent, or which edit). Only to know the same one again (``gateway.typed_restart_approval``,
    # ``gateway.fabric_turn``): never a message to reply or react to.
    delivery_id: Optional[str] = field(default=None, kw_only=True)
    # Delivery-ledger identity for the final send, when it differs from ``message_id``. A queued
    # (/queue) chain answers the LAST message of the chain, so its final send has to be ledgered
    # under that message's id. Keyed on the opening event's id instead, two chained turns carrying
    # the same text collide on one obligation id and the earlier turn's row is overwritten (a
    # refused first reply then reads as delivered). Reply routing is unaffected: the reply anchor
    # still comes from this event.
    ledger_message_id: Optional[str] = None
    # Reply anchor for the final send when the answer is to a DIFFERENT message than the one that
    # opened the turn: a successful busy redirect turns the running turn onto the redirecting
    # message, so its reply must quote that message (#115001). ``_reply_anchor_for_event``
    # honours this over ``message_id``; None = derive from the event as usual.
    reply_anchor_override: Optional[str] = None
    # Platform update id (Telegram ``update_id``): ``/restart`` records it so the new gateway
    # advances past it even if PTB's shutdown ACK times out.
    platform_update_id: Optional[int] = None
    # Media attachments: local file paths (for vision tool access)
    media_urls: list[str] = field(default_factory=list)
    media_types: list[str] = field(default_factory=list)
    # Per-attachment text-inlining contract; None = legacy "text/* already inlined into ``text``".
    media_text_inlined: list[Optional[bool]] = field(default_factory=list)
    reply_to_message_id: Optional[str] = None
    reply_to_text: Optional[str] = None  # Text of the replied-to message (for context injection)
    reply_to_author_id: Optional[str] = None
    reply_to_author_name: Optional[str] = None
    reply_to_is_own_message: bool = False  # True when the user replied to this bot/assistant's message
    # Structured interactive-prompt reply (relay only): {prompt_id, option_id, label?,
    # prompt_message_id?}; routed to the approval/slash-confirm/clarify resolvers BEFORE dispatch.
    prompt_response: Optional[dict[str, Any]] = None
    # Auto-loaded skill(s) for topic/channel bindings; a single name or ordered list.
    auto_skill: Optional[str | list[str]] = None
    # Per-channel ephemeral system prompt; applied at API call time, never persisted to transcript.
    channel_prompt: Optional[str] = None
    # History-backfilled channel context (missed under require_mention); kept out of ``text`` so
    # run.py's sender-prefix logic sees only the trigger message.
    channel_context: Optional[str] = None
    # Set for synthetic events (e.g. background-process notifications) that must bypass user authorization.
    internal: bool = False
    # Free-form per-event metadata (e.g. ``whatsapp_from_owner=True``); plugins must ``.get()``.
    metadata: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)
    # May this event resolve gateway commands / control prompts? Proactive plugin events set False
    # so untrusted payload text stays conversational. New fields append after it (positional compat).
    allow_gateway_control: bool = True
    # Was this message addressed to this bot? False lets a bare silence marker stand (the adapter
    # knows the message was meant for someone else); None means unknown and keeps the visible
    # fallback, like True.
    reply_expected: Optional[bool] = None
    # Set for synthetic turns that carry no channel inputs of their own (goal continuation,
    # heartbeat due-prompts, /goal resume) so the turn reuses the session's pinned channel
    # prompt/parent instead of overwriting it with this event's own None (#126109). Independent
    # of ``internal``: these events still go through user authorization. Appended after
    # ``reply_expected`` for positional compat (see the field-order rule above).
    inherit_channel_pin: bool = False
    _goal_round: Optional[str] = field(default=None, kw_only=True, repr=False, compare=False)
    # The /goal prompt a person's message was merged behind, so it can be cut once that goal ended
    # (goal_chain.shed_goal_prompt).
    _goal_prompt: Optional[str] = field(default=None, kw_only=True, repr=False, compare=False)
    # None for direct adapter events; admitted batches carry only the human part (empty for automation).
    _goal_reply: tuple[tuple[int, str], ...] | None = field(default=None, init=False, repr=False, compare=False)
    # Identity of one edit of a message (Telegram: its ``update_id``). An edit re-sends its message's own
    # ``message_id`` with new text, so native admission keys it apart from the original send.
    # Appended for positional compat (see the field-order rule above).
    edit_revision: Optional[str] = None
    # Original filename per attachment, parallel to ``media_urls`` like ``media_types`` ("" =
    # unknown). For adapters whose ``media_urls`` are random cache names (relay); the name is
    # display data only, never a path. Appended for positional compat.
    media_filenames: list[str] = field(default_factory=list)
    # Fork: native slash-interaction echo handoff. Set True by an adapter that owns an OPEN,
    # already-deferred platform interaction it answers itself (Discord native slash commands); the
    # inline command-dispatch paths then hand the reply back through ``deferred_reply_text`` instead
    # of publishing a second public message. Adapters that never defer leave it False.
    suppress_public_echo: bool = False
    deferred_reply_text: Optional[str] = None
    # Fork (t_17ba87a6): what kind of self-injected wake this is (``gateway.wake_kind``: kanban,
    # goal, loop, ...), named by its PRODUCER; detail rides ``metadata`` (wake_sub/wake_name/card_id).
    # The progress header reads it instead of guessing from the text. None = a human turn.
    wake_kind: Optional[str] = None
    # Absorbed another message (inbound_record.mark_merged): a field, so copies keep it (t_bd8162f6).
    inbound_merged: bool = field(default=False, compare=False)

    # Platform invoke stamps for the /stop stage line (t_41843f70): {"at": monotonic at the
    # adapter's invoke, "auth": s, "defer": s}. Diagnostics only; None when the adapter sets none.
    invoke_timing: Optional[dict[str, float]] = field(default=None, init=False, repr=False, compare=False)
    # Realtime-voice supervisor consult flags (stamped by gateway/run_voice.py and
    # gateway/run_turn_persistence.py, read by the adapter delivery path). Real fields, not ad-hoc
    # attributes: a plugin ``pre_gateway_dispatch`` rewrite goes through ``dataclasses.replace``
    # and must carry them.
    # The turn is the voice model's restated task, not user words. Unless mirrored, its reply
    # stays in the voice channel, so the bound text channel shows no typing indicator for it.
    voice_consult: bool = False
    voice_text_mirror: bool = False  # consult reply also posts to the bound text channel
    # The voice model spoke the reply (its own summary): adapters neither read it aloud again
    # (classic auto-TTS would talk over that summary) nor post it unless mirrored.
    voice_reply_consumed: bool = False
    # Its place in the order this process got its messages. Commands of one chat can run side by side, each in its own
    # task; a copy keeps it.
    arrival: int = field(default_factory=next_arrival, kw_only=True, repr=False, compare=False)

    # Process-local admission receipt, never routing metadata or execution acknowledgement.
    _gateway_accepted: bool = field(default=False, init=False, repr=False, compare=False)
    # Idle wake hooks require a concrete execution receipt (never ingress metadata).
    _goal_idle_wake: bool = field(default=False, init=False, repr=False, compare=False)
    # Goal retry ownership transfers only when the runner reaches execution, not adapter spawn.
    _goal_execution_started: bool = field(default=False, init=False, repr=False, compare=False)
    # Armed by /queue run (queue_mgmt.restage_held): this event was staged by a release and is being
    # dispatched by the adapter drain, so the FIFO orphan rescue must not reorder behind it.
    _queue_released: bool = field(default=False, init=False, repr=False, compare=False)
    # A person's leftover steer (requeued at turn end or held by /stop): it runs with its text as-is.
    # Carried across a restart in the spool record (restart_followups.CARRIED_FLAGS, t_1eb0a176).
    _leftover_steer: bool = field(default=False, init=False, repr=False, compare=False)
    # The internal wakes whose text that steer also holds: their release rows say so when the event is dropped.
    _steered_wakes: tuple = field(default=(), init=False, repr=False, compare=False)
    # An internal item that absorbed a person's message (goal_chain.note_absorbed_person_input):
    # a person item for pick, hold and release (queue_mgmt.is_person_item). Carried like _leftover_steer.
    _absorbed_person_input: bool = field(default=False, init=False, repr=False, compare=False)
    # A process that died had this message in work (``gateway.drain_notice``): the model is told so. Carried too.
    _maybe_answered: bool = field(default=False, init=False, repr=False, compare=False)
    # The restart follow-up files whose messages this event holds: its own, and those of messages merged into it.
    # Not annotated, so not a field: the paths mean nothing to the next process and are never stored.
    _followup_files = ()
    # ``(reason, text, time it sorts by)`` as ``queue_mgmt.save_queue`` has it on disk: held by /stop, or changed by /queue edit.
    _queue_saved = None
    _queue_edited = False  # /queue edit changed the text and it is not on disk yet
    # The files of the platform updates it is made of (``gateway.update_files``), in the same way.
    _update_files = ()
    _spooled_updates = ()  # ids of those it was made of before the restart spool took it over
    # Set when ``admit_internal_event`` hands its producer a receipt before any drain began. The
    # producer will not retry, so a restart drain runs this event instead of refusing it at the
    # drain gate or discarding it as a queued follow-up (#138123).
    _admitted_before_drain: bool = field(default=False, init=False, repr=False, compare=False)
    # A durable row an external drain would have kept queued: claimed before it began, so its turn runs.
    _claimed_before_external_drain: bool = field(default=False, init=False, repr=False, compare=False)
    # The chat route a durable turn's no-waiter reply is owed to (``session_ingress.deliver_settled``).
    _reply_route: Optional[str] = field(default=None, init=False, repr=False, compare=False)
    # A drained admission's admitting raw message, for its adapter's per-row reply scope
    # (``session_ingress._adapter_turn``); process-local, None for any row without one.
    _admission_raw: Any = field(default=None, init=False, repr=False, compare=False)
    # Distinguish restored native input from viewer and synthetic turns without a raw message.
    _restored_native_input: bool = field(default=False, init=False, repr=False, compare=False)
    # Run-owned final presentation snapshot; never deserialized from ingress metadata.
    _notification_reply_muted: Optional[bool] = field(default=None, init=False, repr=False, compare=False)
    # The producer of this turn's input when Hermes produced it itself (``TURN_ORIGINS``), set by that
    # producer (``set_turn_origin``) and carried by its committed admission; never ingress metadata.
    _turn_origin: Optional[str] = field(default=None, init=False, repr=False, compare=False)
    # Mutable client label override when ``session.steer`` / ``session.redirect`` / ``prompt.steer_queued``
    # joins a running turn; ``surface_turn_client()`` prefers it over the opening admission's stamp.
    _turn_client: Optional[dict[str, Any]] = field(default=None, init=False, repr=False, compare=False)
    # The validated external targets a webhook route delivers this turn's reply to, set by the webhook
    # adapter and by restoring its committed admission (``set_webhook_delivery_platforms``); ``None``
    # for any other turn. Run-owned: never ingress metadata and never part of the admission envelope.
    _webhook_delivery_platforms: Optional[tuple[str, ...]] = field(
        default=None, init=False, repr=False, compare=False)
    # ``(chat id, request id)`` an earlier build keyed this webhook delivery's receipt by (its unsigned
    # id header), set by the webhook adapter; only a lookup key (``webhook_ingress._pre_upgrade_retry``).
    _webhook_pre_upgrade_key: Optional[tuple[str, str]] = field(default=None, init=False, repr=False, compare=False)
    # When this process received the event (``timestamp`` may be the platform's clock). ``/mute``
    # judges a message by when it arrived, not when a text batch flushed it (``gateway.chat_mute``).
    # Init fields (keyword-only) so a ``dataclasses.replace`` copy (plugin rewrite, envelope) keeps it.
    _received_at: float = field(default_factory=time.time, kw_only=True, repr=False, compare=False)
    # A turn the gateway already accepted (queued, or produced by a slash command): ``/mute`` never
    # re-judges it on replay, so a ``/queue`` sent while muted still runs.
    _mute_exempt: bool = field(default=False, kw_only=True, repr=False, compare=False)
    # The runner's private-reply verdict on the turn a synthetic or chain-opening event stands for
    # (``base_delivery_ledger.reply_is_private``); None asks the adapter. An init field, so a copy
    # (``dataclasses.replace``) keeps it.
    _reply_private: Optional[bool] = field(default=None, kw_only=True, repr=False, compare=False)
    # What its sender said in this message, for session_model's consent (``inbound_record.Said``, t_73b5f25b). An
    # init field, so every copy (``dataclasses.replace``, a restart replay) keeps it.
    _said: Optional[tuple] = field(default=None, kw_only=True, repr=False, compare=False)
    # The platform messages this event is made of (``inbound_record.Sent``); None: itself alone, not noted yet.
    _made_of: Optional[tuple] = field(default=None, kw_only=True, repr=False, compare=False)
    # ``inbound_merged``, yet ``_said`` still holds each message's own words in order (``join_message``), so consent
    # reads them one by one (``inbound_record.words_mixed``).
    _said_apart: bool = field(default=False, kw_only=True, repr=False, compare=False)
    # Who wrote which part of ``text`` (``gateway/written.py``). An init field for the same reason.
    _written: Optional[tuple] = field(default=None, kw_only=True, repr=False, compare=False)
    # ``(id, name)`` of each sender once several messages merged into this one (``inbound_record.mark_merged``).
    _senders: Optional[tuple] = field(default=None, kw_only=True, repr=False, compare=False)
    # False: from a stored row or a connector's frame that does not say its text is as its platform message, or messages
    # (``_made_of``), said it, or its text was replaced by ``/queue edit`` (``inbound_record.one_message``, ``as_sent``).
    _one_message: bool = field(default=True, kw_only=True, repr=False, compare=False)
    # ``inbound_record.chat_message`` of each unread steer this event's text joins, None for one that names none
    # (``leftover_contributions``). None: no steer became this event, which is then asked itself.
    _contributions: Optional[tuple] = field(default=None, kw_only=True, repr=False, compare=False)
    # ``(senders, text)`` of each unread steer this event's text joins (``inbound_record.leftover_writers``).
    _parts: Optional[tuple] = field(default=None, kw_only=True, repr=False, compare=False)
    # Whether the gateway put a ``[Name]`` in front of the text its turn runs with; None before that step.
    _sender_labelled: Optional[bool] = field(default=None, init=False, repr=False, compare=False)
    # The sender used the platform's own reply on ``reply_to_message_id`` (a Discord forward names its message too).
    # Set only by an adapter whose questions such a reply closes (``base_asks.reply_reached_turn``).
    native_reply: Optional[bool] = field(default=None, kw_only=True, repr=False, compare=False)
    # Restart recovery skips this turn (``GatewayBusySessionMixin._rotate_durable_active_turn``).
    _no_restart_resume: bool = field(default=False, init=False, repr=False, compare=False)
    _interrupt_accepted: bool = field(default=False, init=False, repr=False, compare=False)
    _adapter_drains_after: bool = field(default=False, init=False, repr=False, compare=False)
    # Adapter tick owner for completion if setup ends before session resolution.
    _loop_session_id: Optional[str] = field(default=None, init=False, repr=False, compare=False)
    _claimed_owner: Optional[tuple[str, Any]] = field(default=None, init=False, repr=False, compare=False)
    _turn_marker_handoff: bool = field(default=False, init=False, repr=False, compare=False)
    _stop_revoked_confirm_keys: set[str] = field(default_factory=set, init=False, repr=False, compare=False)

    def set_turn_origin(self, origin: Any) -> None:
        """Name the Hermes producer of this event's input; any value outside ``TURN_ORIGINS`` is none."""
        self._turn_origin = origin if origin in TURN_ORIGINS else None

    def turn_origin(self) -> Optional[str]:
        """The producer ``set_turn_origin`` named for this event, or for the event a plugin rewrote
        into it; ``None`` when no producer named one. ``internal`` (execution trust) plays no part."""
        event: Optional[MessageEvent] = self
        while event is not None:
            if event._turn_origin is not None:
                return event._turn_origin
            event = getattr(event, "_rewritten_from", None)
        return None

    def set_webhook_delivery_platforms(self, deliver: Any) -> None:
        """Record where the webhook route that produced this event delivers its reply: a target
        name or a list of them. Names are stripped, lower-cased and kept once each, in order; empty
        names and ``"log"`` (no external target) are dropped, so a log-only route records ``()``.
        ``None`` (or any value that is not a string or a list of strings) records nothing."""
        if isinstance(deliver, str):
            names: Any = (deliver,)
        elif isinstance(deliver, (list, tuple)) and all(isinstance(name, str) for name in deliver):
            names = deliver
        else:
            self._webhook_delivery_platforms = None
            return
        cleaned = (name.strip().lower() for name in names)
        self._webhook_delivery_platforms = tuple(dict.fromkeys(
            name for name in cleaned if name and name != "log"))

    def webhook_delivery_platforms(self) -> Optional[tuple[str, ...]]:
        """The targets ``set_webhook_delivery_platforms`` recorded for this event, or for the event a
        plugin rewrote into it; ``None`` when this is not a webhook turn."""
        event: Optional[MessageEvent] = self
        while event is not None:
            if event._webhook_delivery_platforms is not None:
                return event._webhook_delivery_platforms
            event = getattr(event, "_rewritten_from", None)
        return None

    def clear_turn_origin(self) -> None:
        """A person's input joined this turn (an accepted steer or redirect): it no longer runs only
        what a Hermes producer started, so ``turn_origin`` is ``None`` from now on, for this event and
        every event it was rewritten from. Execution trust and what the model sees are untouched."""
        event: Optional[MessageEvent] = self
        while event is not None:
            event._turn_origin = None
            event = getattr(event, "_rewritten_from", None)

    def set_turn_client(self, client: Any) -> None:
        """Record the client label that steered/redirected into this turn on this event and every
        event it was rewritten from. ``None`` or an invalid label leaves any recorded client alone."""
        from gateway.session_client import client_problem, normalized_client
        if client is None or client_problem(client) is not None:
            return
        label = normalized_client(client)
        event: Optional[MessageEvent] = self
        while event is not None:
            event._turn_client = dict(label)
            event = getattr(event, "_rewritten_from", None)

    def turn_client(self) -> Optional[dict[str, Any]]:
        """The client label override ``set_turn_client`` recorded for this event (or an event it was
        rewritten from), as a copy, else ``None``."""
        event: Optional[MessageEvent] = self
        while event is not None:
            if event._turn_client is not None:
                return dict(event._turn_client)
            event = getattr(event, "_rewritten_from", None)
        return None

    def record_sender(self, **sent: Any) -> None:
        """The adapter's account of who sent this message (``inbound_record.event_record``), for its transcript row."""
        self.metadata = {**self.metadata, inbound_record.KEY: inbound_record.event_record(self, **sent)}

    def record_said(self, typed: Any, own_media: Any = (), *, forwarded: Any = False) -> None:
        """The adapter's note of what this message's sender said in it (``inbound_record.said``). *typed* may be a
        function that reads it. A failure here records nothing (no consent) and never costs the message."""
        self._said = self._written = None
        try:
            typed = typed() if callable(typed) else typed
            self._said = inbound_record.said(typed, own_media, forwarded=forwarded)
            self._written = written.recorded(self.text, None if forwarded else typed, self.source)
        except Exception as exc:  # health: allow BLE001 -- any recording failure must let the message through; no traceback, it can quote the text
            logger.warning("sender's words not recorded for message %s: %s", self.message_id, type(exc).__name__)

    def join_message(self, other: "MessageEvent", *, leads: bool) -> None:
        """``inbound_record.mark_merged`` for a join that keeps what each sender said and wrote in the order of the
        joined text: *other*'s first when it *leads*. Call it before the texts are joined."""
        first, second = (other, self) if leads else (self, other)
        said = (*(first._said or ()), *(second._said or ()))   # each message's own words; a forward has none
        parts = written.merged(first, (second,))
        inbound_record.mark_merged(self, other)
        if leads and self._made_of:
            own = len(self._made_of) - len(inbound_record.sent(other))
            self._made_of = (*self._made_of[own:], *self._made_of[:own])
        self._said, self._written, self._said_apart = said, parts, True

    def accept_interrupt(self) -> None:
        """The runner's stop/reset handler ran (past admission and slash access): the receiving adapter
        may cancel the session's turn. Marks every event this one was rewritten from, since the adapter
        checks the event it dispatched, not a ``pre_gateway_dispatch`` rewrite's copy."""
        event: Optional[MessageEvent] = self
        while event is not None:
            event._interrupt_accepted = True
            event = getattr(event, "_rewritten_from", None)

    def absorb_reply_expected(self, other: "MessageEvent") -> None:
        """One turn now answers *other* too: an addressed message wins, then an unknown one."""
        if self.reply_expected is not True and other.reply_expected is not False:
            self.reply_expected = other.reply_expected

    def _burst_sender(self) -> Optional[tuple[str, ...]]:
        source = self.source  # duck-typed sources (relay, tests) may omit fields: getattr throughout
        if source is None:
            return None
        platform = getattr(source, "platform", None)
        platform = str(getattr(platform, "value", platform) or "").lower()
        sender = getattr(source, "user_id_alt", None) or getattr(source, "user_id", None)
        if sender:
            return (platform, str(sender))
        if getattr(source, "chat_type", None) in {"dm", "private"} and getattr(source, "chat_id", None):
            return (platform, "dm", str(source.chat_id))
        return None

    def same_burst_sender(self, other: "MessageEvent") -> bool:
        """True when both events came from one known sender, so a busy burst may join them."""
        mine = self._burst_sender()
        return mine is not None and mine == other._burst_sender()

    def _replies_to_message(self) -> bool:
        # The quote is what reaches the model; an id alone (a Matrix thread's falling-back
        # in_reply_to, a Telegram quote nothing could recover) carries no reply context.
        return bool(self.reply_to_text)

    def reply_context(self) -> tuple:
        return (self.reply_to_message_id, self.reply_to_text, self.reply_to_author_id,
                self.reply_to_author_name, bool(self.reply_to_is_own_message), self.native_reply)

    def reply_context_conflicts(self, other: "MessageEvent") -> bool:
        """True when both events reply to a message and their reply contexts differ. A merged
        event has room for only one reply context."""
        return (self._replies_to_message() and other._replies_to_message()
                and self.reply_context() != other.reply_context())

    def absorb_reply_context(self, other: "MessageEvent") -> None:
        """One turn now answers *other* too: take its reply context if this event has none."""
        if self._replies_to_message() or not other._replies_to_message():
            return
        (self.reply_to_message_id, self.reply_to_text, self.reply_to_author_id,
         self.reply_to_author_name, self.reply_to_is_own_message, self.native_reply) = other.reply_context()

    def absorb_debounced_text(self, other: "MessageEvent") -> None:
        """This held (debounced) turn now carries *other*'s text as well."""
        if other.text:
            self.text = f"{self.text}\n{other.text}" if self.text else other.text
        self.allow_gateway_control = self.allow_gateway_control and other.allow_gateway_control
        self.absorb_reply_expected(other)
        self.absorb_reply_context(other)  # reply_to_* stays the quote; answers anchor on message_id
        if (latest_message_id := getattr(other, "message_id", None)) is not None:
            self.message_id = str(latest_message_id)

    def absorb_turn_input(self, other: "MessageEvent") -> None:
        """One turn now carries *other*'s input too. A turn merged from two senders has no single
        actor: ``user_id`` "" exports none, so a narrowed approval binds to approvers and admins only
        instead of to the first sender while it carries the second sender's text. Literal text from
        either input (``allow_gateway_control`` off) keeps the merged turn literal."""
        self.absorb_reply_expected(other)
        self.allow_gateway_control = self.allow_gateway_control and other.allow_gateway_control
        if self.sender_id() != other.sender_id():
            self.user_id = self.user_name = ""
        self._absorb_voice_consult(other)

    def _absorb_voice_consult(self, other: "MessageEvent") -> None:
        """A realtime voice consult and a typed message share one turn: it keeps BOTH contracts.
        It still completes the consult (``voice_consult``: the voice model speaks the summary) and
        still posts its reply as text (``voice_text_mirror``), so the typed half's answer never
        vanishes into voice-only delivery."""
        if self.voice_consult != other.voice_consult:
            self.voice_consult = self.voice_text_mirror = True
        else:
            self.voice_text_mirror = self.voice_text_mirror or other.voice_text_mirror

    def forget_pending_stt(self) -> None:
        """Drop the transcript the gateway derived from this event's voice notes (the event changed,
        so it is rebuilt). The echo ledger is kept, or the notes echo twice."""
        for attr in ("_gateway_pending_stt_text", "_gateway_pending_stt_transcripts"):
            if hasattr(self, attr):
                delattr(self, attr)

    def sender_id(self) -> Optional[str]:
        """Who sent this input: ``user_id``, else the source's (a shared observed-group source has
        no user, so its author rides only on the event)."""
        return self.user_id if self.user_id is not None else getattr(self.source, "user_id", None)

    def extend_media(self, other: "MessageEvent") -> None:
        """Append *other*'s attachments (urls, types and original names) to this event's. Names are
        padded with ``""`` on either side so each stays on its own attachment; events without names
        (native adapters keep the name in the cache path) leave ``media_filenames`` untouched."""
        if self.media_filenames or other.media_filenames:
            def pad(msg: "MessageEvent") -> list[str]:
                return (list(msg.media_filenames) + [""] * len(msg.media_urls))[: len(msg.media_urls)]
            self.media_filenames = pad(self) + pad(other)
        self.media_urls.extend(other.media_urls)
        self.media_types.extend(other.media_types)

    def _command_text(self) -> str:
        """Return the message text with leading Desktop attachment refs stripped.

        Desktop's buildContextText prepends ``@image:<path>``, ``@file:<path>``,
        or ``@url:<url>`` tags before the user's visible text.  Stripping these
        lets is_command / get_command / get_command_args work correctly even
        when the payload is prefixed with one or more media refs.
        """
        return _ATTACHMENT_REF_RE.sub("", (self.text or "").lstrip()).lstrip()

    def is_command(self) -> bool:
        """Check if this is a command message (e.g., /new, /reset)."""
        return self.allow_gateway_control and self._command_text().startswith("/")

    def get_command(self) -> Optional[str]:
        """Extract command name if this is a command message."""
        if not self.is_command():
            return None
        raw = self._command_text().split(maxsplit=1)[0][1:].lower().split("@", 1)[0]
        # Reject file paths: valid command names never contain /
        return None if "/" in raw else raw

    def get_command_args(self) -> str:
        """Get the arguments after a command."""
        if not self.is_command():
            return self.text
        parts = self._command_text().lstrip().split(maxsplit=1)
        args = parts[1] if len(parts) > 1 else ""
        # iOS auto-corrects -- to — (em dash) and - to – (en dash)
        return args.replace("\u2014\u2014", "--").replace("\u2014", "--").replace("\u2013", "-")


def idle_command_word(text: Optional[str], allow_gateway_control: bool = True) -> Optional[str]:
    """What the idle dispatch makes of *text* (it reads ``MessageEvent.get_command``, as this does). None: it
    starts a turn with this text. A word: it does not; it runs, replies or rewrites (built-in, alias, quick command,
    plugin, skill, unknown-command reply). Queue-side code asks this one function; the word is for the log."""
    return MessageEvent(text=text or "", allow_gateway_control=allow_gateway_control).get_command() or None


class TextReply(str):
    """Handler reply sent as the text it is: the send path attaches no file or image it names. For a
    reply quoting text whose writer may not have files of this machine sent. A ``str``, like
    ``EphemeralReply``, so everything that treats handler results as text still does."""


def shared_sender_suffix(event: MessageEvent) -> str:
    """Batch-key suffix naming the sender: two members addressing the bot inside one batch window
    of a shared session are two requests with two actors, never one merged turn under the first
    sender. Observed-group events keep the sender on ``event.user_id`` while the shared source has
    none, so the event's own user wins."""
    actor = getattr(event, "user_id", None) or getattr(event.source, "user_id", None)
    return f":from:{actor}" if actor else ""


TextBatchKey = str | tuple[str, str]


def text_batch_slot(pending: dict[TextBatchKey, MessageEvent], key: str, event: MessageEvent) -> TextBatchKey:
    """Keep adapter keys and sender overflow slots in disjoint namespaces."""
    sender = shared_sender_suffix(event)
    alternate = (key, sender)
    if alternate in pending:
        return alternate
    held = pending.get(key)
    return alternate if held is not None and shared_sender_suffix(held) != sender else key
