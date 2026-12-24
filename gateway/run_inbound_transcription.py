"""Voice-clip transcription for inbound messages (moved out of ``gateway/run_inbound.py``)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from contextvars import ContextVar
from typing import Any, Optional

from gateway import inbound_record
from gateway.run_common import _UNSET
from gateway.run_inbound_media import audio_marker, rehome_inbound_media, unavailable_attachment
from terminal_backends.credential_files import to_agent_visible_cache_path

# Log-record parity with the origin module.
logger = logging.getLogger("gateway.run")

# Fork: chat id for the per-clip STT outcome lines (``stt: chat=<c> transcribed N chars in Ts`` /
# ``stt FAILED: chat=<c> after Ts: <why>``), set by the inbound callers around transcription so the
# lines pair with the ``[voice Ns]`` inbound line for log readers. Re-exported by ``gateway.run``.
_STT_LOG_CHAT: ContextVar[str] = ContextVar("_STT_LOG_CHAT", default="unknown")
# Mutable cell shared with the shielded STT task: the handler flips ``stopped`` when /stop (or
# /new, /reset) cancels it mid-transcription, so the task's outcome lines say "after /stop".
_STT_STOP_CELL: ContextVar[Optional[dict[str, bool]]] = ContextVar("_STT_STOP_CELL", default=None)
# t_239103a9: per-clip STT results (``{"path", "transcript", "provider"}``) for the event being transcribed, so
# its inbound_record carries the STT output itself, never the composed turn text. A list shared by reference with
# the shielded STT task (its context is a copy made at creation).
_STT_CLIPS: ContextVar[Optional[list[dict[str, Any]]]] = ContextVar("_STT_CLIPS", default=None)

# Backoff before each re-attempt of a clip whose STT failed TRANSIENTLY (service not up yet after a
# gateway restart, connection refused/reset, timeout, HTTP 429/5xx, model still loading): attempts =
# len + 1. Invalid data, a missing file, an empty transcript and a disabled STT are never retried.
_STT_RETRY_DELAYS_S: tuple[float, ...] = (2.0, 5.0)
_STT_TRANSIENT_RE = re.compile(
    r"connection (?:error|refused|reset|aborted)|request timeout|timed out|\btimeout\b"
    r"|\bhttp(?: error)?:? (?:429|5\d\d)\b|error code: (?:429|5\d\d)\b|temporarily unavailable"
    r"|service unavailable|bad gateway|not ready|overloaded|model failed to load|(?:still|is) loading",
    re.IGNORECASE,
)


def _stt_error_is_transient(error: Any) -> bool:
    return bool(_STT_TRANSIENT_RE.search(str(error or "")))


# An adapter whose attachment download failed may leave the platform's remote URL in ``media_urls``.
# That is a download failure, not a speech-service failure: never hand it to STT, never describe it as
# a local file the agent can open.
_REMOTE_MEDIA_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_DOWNLOAD_FAILED_NOTE = ("[voice message could not be transcribed: the audio could not be downloaded from the "
                         "chat platform. Do not guess at its content; tell the user and ask them to resend it.]")


def _is_remote_media_ref(path: Any) -> bool:
    return bool(_REMOTE_MEDIA_RE.match(str(path or "")))


def _voice_corr(event: Any) -> str:
    """Opaque per-message correlation id for the ``voice_diag`` lines: a hash, never the raw ids."""
    src = getattr(event, "source", None)
    mid = getattr(event, "message_id", None)
    if not mid:
        return f"v-anon{id(event) & 0xffffff:06x}"
    raw = f"{getattr(getattr(src, 'platform', None), 'value', '')}|{getattr(src, 'chat_id', '')}|{mid}"
    return "v-" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:12]


def _voice_diag(stage: str, event: Any, **fields: Any) -> None:
    """One metadata-only INFO line per voice stage (intake -> transcribed -> model_input), correlated by
    ``corr``. Carries counts, outcome and retry class only: never content, paths, URLs or keys.
    A missing ``transcribed`` line after an ``intake`` line means the stage never finished."""
    replay = bool(getattr(getattr(event, "source", None), "_restart_followup_session", None))
    extra = " ".join(f"{k}={v}" for k, v in fields.items())
    logger.info("voice_diag: stage=%s corr=%s restart_replay=%s %s", stage, _voice_corr(event),
                "yes" if replay else "no", extra)


def _voice_diag_summary(clips: list[dict[str, Any]], n: int, stt_enabled: bool) -> dict[str, Any]:
    ok = sum(1 for c in clips if isinstance(c.get("transcript"), str) and c["transcript"].strip())
    classes = sorted({str(c.get("retry_class") or "none") for c in clips}) or ["none"]
    if not stt_enabled:
        outcome = "disabled"
    elif not clips:
        outcome = "not_run"
    else:
        outcome = "transcribed" if ok == n else ("partial" if ok else "failed")
    return {"clips": n, "ok": ok, "outcome": outcome, "retry_class": ",".join(classes),
            "attempts": sum(int(c.get("attempts") or 0) for c in clips)}


def _stt_after_stop() -> bool:
    cell = _STT_STOP_CELL.get()
    return bool(cell and cell.get("stopped"))


def _stt_log_failed(why: str, started: float) -> None:
    label = "stt FAILED (after /stop)" if _stt_after_stop() else "stt FAILED"
    logger.info("%s: chat=%s after %.1fs: %s", label, _STT_LOG_CHAT.get(), time.monotonic() - started, why)


def _dedupe_audio_paths(audio_paths: list[str]) -> list[str]:
    """Order-preserving dedupe by path, then by content: one clip can reach a turn through two
    routes (Telegram's current voice + ``reply_to_message.voice``) under two cache paths, and
    each would be transcribed and billed. Only same-size files are hashed; an unreadable path
    keeps path identity so a failed probe never drops a distinct clip."""
    paths = list(dict.fromkeys(audio_paths))
    by_size: dict[int, list[str]] = {}
    for path in paths:
        try:
            by_size.setdefault(os.path.getsize(path), []).append(path)
        except OSError:
            pass
    duplicates: set[str] = set()
    for group in by_size.values():
        seen: set[bytes] = set()
        for path in group if len(group) > 1 else ():
            try:
                with open(path, "rb") as fh:
                    digest = hashlib.file_digest(fh, "sha256").digest()
            except OSError:
                continue
            if digest in seen:
                logger.debug("Skipping duplicate audio attachment before STT: %s", path)
                duplicates.add(path)
            seen.add(digest)
    return [path for path in paths if path not in duplicates]


def stt_enabled_for_turn(runner) -> bool:
    """Whether the turn transcribes inbound voice: ``GatewayConfig.stt_enabled``, which also honours
    the legacy ``gateway.json`` ``stt_enabled`` key. The spoken-wake-word gate reads the same value."""
    return getattr(getattr(runner, "config", None), "stt_enabled", True)


# Transcript TEXT the adapters' spoken-wake-word gate already paid for, by profile and clip content:
# native admission re-captures the clip under a new path and keeps no adapter attributes, so the turn
# finds it by bytes and builds its note from its own path. Profiles never share an entry (their STT
# provider and language can differ for the same forwarded clip).
_GATE_TRANSCRIPTS: OrderedDict[tuple[str, bytes], str] = OrderedDict()
_GATE_TRANSCRIPTS_MAX = 32
_GATE_TRANSCRIPTS_LOCK = threading.Lock()


def _clip_digest(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as fh:
            return hashlib.file_digest(fh, "sha256").digest()
    except OSError:
        return None


def _gate_key(path: str) -> Optional[tuple[str, bytes]]:
    from hermes_constants import hermes_home_key
    digest = _clip_digest(path)
    return None if digest is None else (hermes_home_key(), digest)


def remember_gate_transcript(path: str, transcript: str) -> None:
    if (key := _gate_key(path)) is None:
        return
    with _GATE_TRANSCRIPTS_LOCK:
        _GATE_TRANSCRIPTS[key] = transcript
        while len(_GATE_TRANSCRIPTS) > _GATE_TRANSCRIPTS_MAX:
            _GATE_TRANSCRIPTS.popitem(last=False)


def _take_gate_transcript(path: str) -> Optional[str]:
    if not _GATE_TRANSCRIPTS or (key := _gate_key(path)) is None:
        return None
    with _GATE_TRANSCRIPTS_LOCK:
        return _GATE_TRANSCRIPTS.pop(key, None)


# Clips a busy follow-up already transcribed before native admission, by the MESSAGE that carried
# them (profile, platform, chat, message id) and clip content → (transcript, whether the chat was
# shown its echo). The FIFO turn restores a fresh event (a re-captured clip, no
# ``_gateway_pending_stt_*``) but keeps the chat and message id, so it reuses that transcript and
# skips a shown echo (#152457). The same clip forwarded into another chat is another message: it is
# transcribed and echoed there as usual and never consumes this one's record.
_HANDED_OFF: OrderedDict[tuple, tuple[str, bool]] = OrderedDict()


def _echo_key(event, path: str) -> Optional[tuple]:
    source = getattr(event, "source", None)
    message_id = getattr(event, "message_id", None)
    if source is None or not message_id or (key := _gate_key(path)) is None:
        return None  # no message identity: never hand a transcript or an echo to another turn
    platform = getattr(getattr(source, "platform", None), "value", None)
    return (key[0], platform, str(source.chat_id), str(message_id), key[1])


def hand_prepared_voice_to_turn(event) -> None:
    """Hand a busy follow-up's per-clip transcripts (``_gateway_pending_stt_clips``) to the turn
    native admission restores for the same message, noting whether the chat was shown each."""
    clip_memo = getattr(event, "_gateway_pending_stt_clips", None) or {}
    done = [(path, transcript) for path, (transcript, _note) in clip_memo.items() if transcript is not None]
    # Transcript indices whose busy echo the platform accepted (``done`` follows the transcripts' order).
    shown = getattr(event, "_gateway_pending_stt_shown", None) or ()
    records = [(key, (transcript, index in shown)) for index, (path, transcript) in enumerate(done)
               if (key := _echo_key(event, path)) is not None]
    with _GATE_TRANSCRIPTS_LOCK:
        for key, record in records:
            _HANDED_OFF[key] = record
            while len(_HANDED_OFF) > _GATE_TRANSCRIPTS_MAX:
                _HANDED_OFF.popitem(last=False)


def take_handed_off_clips(event, paths: list[str]) -> dict[str, tuple[str, bool]]:
    """The *paths* of *event* its busy pass already transcribed → ``(transcript, echo shown)``
    (consumed: one turn reuses them)."""
    if not _HANDED_OFF:
        return {}
    keys = {path: _echo_key(event, path) for path in paths}
    found = {}
    with _GATE_TRANSCRIPTS_LOCK:
        for path, key in keys.items():
            if key is not None and key in _HANDED_OFF:
                found[path] = _HANDED_OFF[key]
        for path in found:
            _HANDED_OFF.pop(keys[path], None)
    return found


def transcript_note(transcript: str, path: str) -> str:
    """The turn's note for a transcribed clip at *path* (the clip the turn holds, never the gate's).
    A plain quoted line: a "The user sent a voice message..." wrapper read as a meta-instruction and
    made the LLM comment on voice mode instead. The path follows on its own line, as every failure
    branch keeps it: ``content`` is the only record of where the audio lives, in
    ``_build_media_placeholder``'s marker grammar so a consumer parsing media markers finds it."""
    return audio_marker(transcript, GatewayInboundTranscriptionMixin._agent_audio_path(path))


class ClipMemo(dict):
    """``path -> (transcript, note)``, the shape every reader of ``_gateway_pending_stt_clips`` shares, plus
    ``records``: the fork's per-clip STT record (provider, retry class) a later pass reports again."""

    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.records: dict[str, dict[str, Any]] = {}


class GatewayInboundTranscriptionMixin:
    """STT enrichment and the once-only echo of pending voice transcripts."""

    async def _enrich_message_with_transcription(
        self, user_text: str, audio_paths: list[str], clip_memo: Optional[dict] = None, *,
        notes_out: Optional[dict[str, str]] = None,
    ) -> tuple[str, list[str]]:
        """Transcribe voice clips with the configured STT provider and prepend the transcripts →
        ``(enriched_text, successful_transcripts)``; the transcripts (input order; empty if every clip
        failed or STT is disabled) let callers echo them back before the agent loop. ``notes_out``
        collects each clip's note as it finishes, so a caller that stops waiting keeps the partials.
        ``clip_memo`` (path → ``_transcribe_one_clip`` result) skips clips an earlier pass already
        transcribed."""
        from gateway.run import _probe_audio_duration
        audio_paths = await asyncio.to_thread(_dedupe_audio_paths, audio_paths)
        if not stt_enabled_for_turn(self):
            for _ in audio_paths:
                _stt_log_failed("stt disabled in config", time.monotonic())
            notes = []
            for path in audio_paths:
                if _is_remote_media_ref(path):
                    notes.append(_DOWNLOAD_FAILED_NOTE)
                    continue
                abs_path = os.path.abspath(path)
                duration_str = await _probe_audio_duration(abs_path)
                suffix = f" (duration: {duration_str})" if duration_str else ""
                location = abs_path if self._agent_audio_path(path) else "unavailable in this sandbox"
                notes.append(f"[The user sent a voice message: {location}{suffix}]")
            return (self._prepend_media_prefix("\n\n".join(notes), user_text) if notes else user_text), []

        try:
            from speech.transcription.transcriber import (
                transcribe_audio, transcribe_audio_local_fallback
            )
        except ModuleNotFoundError as e:
            logger.error("Transcription module unavailable: %s", e)
            for _ in audio_paths:
                _stt_log_failed(f"transcription module unavailable: {e}", time.monotonic())
            return self._prepend_media_prefix("[voice message could not be transcribed]", user_text), []

        if clip_memo is None:
            clip_memo = ClipMemo()
        enriched_parts = []
        successful_transcripts: list[str] = []
        for path in audio_paths:
            _stt_started = time.monotonic()
            clips = _STT_CLIPS.get()
            if path not in clip_memo:
                # The adapter's spoken-mention gate may already have transcribed (and paid for) this clip.
                if gated := await asyncio.to_thread(_take_gate_transcript, path):
                    clip_memo[path] = (gated, transcript_note(gated, path))
            if path in clip_memo:
                transcript, note = clip_memo[path]
                record = getattr(clip_memo, "records", {}).get(path)
                if record is None and transcript is not None:  # transcribed before this event existed
                    record = {"path": path, "transcript": transcript, "provider": None}
                if transcript is not None:
                    successful_transcripts.append(transcript)
                if clips is not None and record and all(c.get("path") != path for c in clips):
                    clips.append(record)
                enriched_parts.append(note)
                if notes_out is not None:
                    notes_out[path] = note
                continue
            try:
                # A hung STT call must leave a start line at INFO (upstream); the clip's path stays at DEBUG,
                # INFO is metadata only (fork).
                logger.info("Transcribing user voice (chat=%s)", _STT_LOG_CHAT.get())
                logger.debug("Transcribing clip %s", path)
                transcript, note = await self._transcribe_one_clip(
                    path, transcribe_audio, transcribe_audio_local_fallback,
                )
                clip_memo[path] = (transcript, note)
                record = next((c for c in reversed(clips or []) if c.get("path") == path), None)
                if record is not None and isinstance(clip_memo, ClipMemo):
                    clip_memo.records[path] = record
                if transcript is not None:
                    successful_transcripts.append(transcript)
                    # INFO carries size + latency only: the words are the user's speech (passwords,
                    # PII) and INFO logs are long-lived (fork, Backfill C3).
                    logger.info(
                        "%s: chat=%s transcribed %d chars in %.1fs",
                        "stt ok (completed after /stop)" if _stt_after_stop() else "stt",
                        _STT_LOG_CHAT.get(), len(transcript), time.monotonic() - _stt_started,
                    )
            except Exception as e:
                logger.error("Transcription error: %s", type(e).__name__)
                _stt_log_failed(f"{type(e).__name__}: {e}".replace(path, "<audio>")[:200], _stt_started)
                note = self._untranscribed_audio_note(path)
                if clips is not None:
                    clips.append({"path": path, "transcript": None, "provider": None,
                                  "retry_class": "error", "attempts": 1})
            enriched_parts.append(note)
            if notes_out is not None:
                notes_out[path] = note

        if enriched_parts:
            user_text = self._prepend_media_prefix("\n\n".join(enriched_parts), user_text)
        return user_text, successful_transcripts

    async def _enrich_inbound_voice(
        self, event, source, message_text: str, audio_paths: list[str],
        *, session_id: Optional[str] = None, owner_key: Optional[str] = None,
    ) -> str:
        """The turn's own STT pass. ``session_id``/``owner_key``: where a /stop mid-STT persists the note
        (``_stt_surviving_stop``)."""
        handed = await asyncio.to_thread(take_handed_off_clips, event, audio_paths)  # paid when it arrived busy
        shown = {path for path, (_transcript, was_shown) in handed.items() if was_shown}
        memo = ClipMemo({path: (transcript, transcript_note(transcript, path))
                         for path, (transcript, _s) in handed.items()})
        _stt_chat_token = _STT_LOG_CHAT.set(str(getattr(source, "chat_id", None) or "unknown"))
        _clips: list[dict[str, Any]] = []
        _clips_token = _STT_CLIPS.set(_clips)
        _n = len(dict.fromkeys(audio_paths))
        _voice_diag("intake", event, clips=_n, via="turn")
        try:
            message_text, _successful_transcripts = await self._stt_surviving_stop(
                event, message_text, audio_paths, session_id, owner_key, clip_memo=memo,
            )
        except asyncio.CancelledError:
            _voice_diag("transcribed", event, clips=_n, outcome="stopped_handed_off")
            raise
        finally:
            _STT_CLIPS.reset(_clips_token)
            _STT_LOG_CHAT.reset(_stt_chat_token)
        event._voice_diag = _voice_diag_summary(_clips, _n, stt_enabled_for_turn(self))
        _voice_diag("transcribed", event, **event._voice_diag)
        inbound_record.attach_transcript(event, audio_paths, _clips)
        inbound_record.attach_own_transcripts(event, _clips)
        if handed:  # ``memo`` holds each clip once (enrichment dedupes repeated paths and bytes)
            _successful_transcripts = [transcript for path, (transcript, _note) in memo.items()
                                       if transcript is not None and path not in shown]
        # Echo each successful transcript back immediately when configured so users can verify STT
        # quality in real time. On transcription failure do NOT send a hardcoded notice: that
        # bypassed the LLM and produced two replies; enrichment leaves one neutral marker instead.
        # Through the once-helper (fork, FleetReview #101): it records the echoed count on the event,
        # so a pending/busy path that later echoes the same event's transcripts sends only the unsent tail.
        if _successful_transcripts and self._should_echo_stt_transcripts():
            _echo_adapter = self._delivery_adapter_for(source)
            if _echo_adapter:
                _echo_meta = self._thread_metadata_for_source(source, self._reply_anchor_for_event(event))
                await self._echo_pending_stt_transcripts_once(
                    event, _echo_adapter, source, _successful_transcripts, metadata=_echo_meta,
                )
        return message_text

    def _busy_interrupt_text(self, event) -> Optional[str]:
        """What ``agent.interrupt()`` carries for a busy follow-up: its caption, else the media
        placeholder. Never the transcript: awaiting STT first held the running turn and the busy
        ack for the clip's whole transcription (#143961). The queued event keeps its audio, so the
        follow-up turn transcribes (and echoes) it once."""
        from gateway.run import _build_media_placeholder
        if not getattr(event, "media_urls", None):
            return event.text
        with self._profile_scope_for_source(event.source):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
            text = event.text or _build_media_placeholder(event)
            for path in event.media_urls:
                if not to_agent_visible_cache_path(path, host_spill=True):
                    text = unavailable_attachment(text, path)
            return text

    def _pending_event_audio_paths(self, event) -> list[str]:
        """Return STT-eligible paths from a pending voice message."""
        from gateway.run import _event_media_is_stt_input
        return [
            path for i, path in enumerate(getattr(event, "media_urls", None) or [])
            if _event_media_is_stt_input(event, i)
        ]

    async def _transcribe_pending_audio_event_once(
        self, event, user_text: Optional[str] = None, *, persist_session_id: Optional[str] = None,
        persist_owner_key: Optional[str] = None,
    ) -> tuple[str | None, list[str]]:
        """Transcribe a pending audio event once and cache the result on the event: the interrupt
        monitor and the pending-drain path both need it — one STT call and one echo per message.
        ``persist_session_id``: the event is already off the queue, so a cancel must not lose it;
        STT survives the cancel and the note is persisted there (``_stt_surviving_stop``).
        ``user_text`` is a deliberate override of the caption; ``None`` reads ``event.text`` live."""
        if hasattr(event, "_gateway_pending_stt_text"):
            return event._gateway_pending_stt_text, list(getattr(event, "_gateway_pending_stt_transcripts", []) or [])
        audio_paths = self._pending_event_audio_paths(event)
        if not audio_paths:
            return user_text if user_text is not None else (getattr(event, "text", None) or None), []
        text = user_text if user_text is not None else (getattr(event, "text", "") or "")
        _stt_chat_token = _STT_LOG_CHAT.set(
            str(getattr(getattr(event, "source", None), "chat_id", None) or "unknown")
        )
        _clips: list[dict[str, Any]] = []
        _clips_token = _STT_CLIPS.set(_clips)
        _n = len(dict.fromkeys(audio_paths))
        _voice_diag("intake", event, clips=_n, via="pending")
        # Per-clip results outlive the merged-event cache below (a merge drops only that), so every
        # re-run — this loop's or the drain path's — transcribes just the newly merged clips.
        clip_memo = getattr(event, "_gateway_pending_stt_clips", None)
        if clip_memo is None:  # a restored turn that lands on a busy session again reuses its hand-off
            handed = await asyncio.to_thread(take_handed_off_clips, event, audio_paths)
            clip_memo = event._gateway_pending_stt_clips = ClipMemo(
                {path: (tx, transcript_note(tx, path)) for path, (tx, _shown) in handed.items()})
        try:
            while True:
                if persist_session_id:
                    enriched_text, successful_transcripts = await self._stt_surviving_stop(
                        event, text, audio_paths, persist_session_id, persist_owner_key, clip_memo=clip_memo,
                    )
                else:
                    enriched_text, successful_transcripts = await self._enrich_message_with_transcription(
                        text, audio_paths, clip_memo)
                # A voice note merged in during the await dropped a cache that did not exist yet; re-run
                # on the merged media rather than publish a transcript that silently omits the new note.
                if self._pending_event_audio_paths(event) == audio_paths:
                    break
                audio_paths = self._pending_event_audio_paths(event)
                text = user_text if user_text is not None else (getattr(event, "text", "") or "")
                _n = len(dict.fromkeys(audio_paths))
        except asyncio.CancelledError:
            _voice_diag("transcribed", event, clips=_n, outcome="stopped_handed_off" if persist_session_id
                        else "cancelled")
            raise
        finally:
            _STT_CLIPS.reset(_clips_token)
            _STT_LOG_CHAT.reset(_stt_chat_token)
        event._voice_diag = _voice_diag_summary(_clips, _n, stt_enabled_for_turn(self))
        _voice_diag("transcribed", event, **event._voice_diag)
        inbound_record.attach_transcript(event, audio_paths, _clips)
        inbound_record.attach_own_transcripts(event, _clips)
        event._gateway_pending_stt_text = enriched_text
        event._gateway_pending_stt_transcripts = list(successful_transcripts)
        return enriched_text, successful_transcripts

    async def _echo_pending_stt_transcripts_once(
        self, event, adapter, source, transcripts: list[str], *, metadata=None,
        log_context: str = "Transcript",
    ) -> None:
        """Echo pending-event STT transcripts to the chat at most once. Tracked as a COUNT (not a
        set — identical transcripts are distinct deliveries): ``merge_pending_message_event`` can
        append a second voice note and invalidate the cache; the re-run returns earlier transcripts
        as a prefix, so only the unsent tail is echoed."""
        if not transcripts or not self._should_echo_stt_transcripts() or adapter is None:
            return
        already_echoed = int(getattr(event, "_gateway_pending_stt_echoed", 0) or 0)
        tail = transcripts[already_echoed:]
        event._gateway_pending_stt_echoed = max(already_echoed, len(transcripts))  # claimed before the await
        event._gateway_pending_stt_echo_sent = True
        # A refused echo (flood control, dead transport) was never shown: record each accepted one, so
        # the turn native admission restores echoes exactly the clips still owed. Every clip is tried:
        # a steered message has no later turn to make up a skipped echo.
        shown = event._gateway_pending_stt_shown = set(getattr(event, "_gateway_pending_stt_shown", None) or ())
        for index, transcript in enumerate(tail, start=already_echoed):
            if await self._echo_stt_transcripts(
                adapter, source, [transcript], metadata=metadata, log_context=log_context,
            ):
                shown.add(index)

    async def _transcribe_and_echo_pending_voice(
        self, event, adapter, source, text: str, *, log_context: str, metadata=_UNSET,
        persist_session_id: Optional[str] = None, persist_owner_key: Optional[str] = None,
    ) -> tuple[str, list[str]]:
        """Transcribe a pending voice event and echo transcripts once → ``(enriched_text,
        transcripts)`` for ``agent.interrupt()`` or the pending-drain flow; ``(text, [])`` when there
        is no STT-eligible media (caller owns the ``_build_media_placeholder`` fallback).
        ``text`` is only that fallback: the caption is read live from ``event.text`` so one merged in
        during the STT await is kept.
        ``persist_session_id``: see ``_transcribe_pending_audio_event_once`` (dequeued events only)."""
        if not self._pending_event_audio_paths(event):
            return text, []
        try:
            async with self._async_profile_scope_for_source(event.source or source):  # ty: ignore[missing-attribute]  # GatewayRunner mixin
                rehome_inbound_media(event)
                text = event.text or ''
                enriched_text, transcripts = await self._transcribe_pending_audio_event_once(
                    event, persist_session_id=persist_session_id, persist_owner_key=persist_owner_key,
                )
            if metadata is _UNSET:
                metadata = self._thread_metadata_for_source(source, self._reply_anchor_for_event(event))
            await self._echo_pending_stt_transcripts_once(
                event, adapter, source, transcripts, metadata=metadata, log_context=log_context
            )
            _diag = getattr(event, "_voice_diag", None) or {}
            _voice_diag("handoff", event, clips=_diag.get("clips", "?"), outcome=_diag.get("outcome", "unknown"),
                        via="pending")
            return enriched_text or text, transcripts
        except Exception as trans_exc:
            logger.warning("%s transcription failed: %s", log_context, type(trans_exc).__name__)
            _voice_diag("handoff", event, outcome="error", via="pending", error_class=type(trans_exc).__name__)
            return text, []

    _EMPTY_TEXT_PLACEHOLDER = "(The user sent a message with no text content)"

    @classmethod
    def _prepend_media_prefix(cls, prefix: str, user_text: str) -> str:
        """``prefix`` + the user's text; the Discord empty-content placeholder is dropped as redundant."""
        if user_text and user_text.strip() != cls._EMPTY_TEXT_PLACEHOLDER:
            return f"{prefix}\n\n{user_text}"
        return prefix

    @staticmethod
    def _agent_audio_path(path: str) -> str | None:
        return to_agent_visible_cache_path(os.path.abspath(path), host_spill=True)

    @classmethod
    def _untranscribed_audio_note(cls, path: str) -> str:
        """One minimal neutral marker for every STT failure. Never mention "no STT provider" or setup
        steps — persisted in history they make the model keep volunteering STT-setup advice."""
        if _is_remote_media_ref(path):
            return _DOWNLOAD_FAILED_NOTE
        return audio_marker(None, cls._agent_audio_path(path))

    @classmethod
    def _stt_unavailable_note(cls, path: str, attempts: int) -> str:
        """Terminal note after every transient retry failed: says so, so the model tells the user
        instead of acting on a neutral marker or the empty-content placeholder."""
        agent_path = cls._agent_audio_path(path)
        location = f"available at: {agent_path}" if agent_path else "unavailable in this sandbox"
        return (f"[voice message could not be transcribed: the speech-to-text service was unavailable "
                f"after {attempts} attempts; the audio is {location}. Do not guess at its "
                "content; tell the user it could not be transcribed and ask them to resend or type it.]")

    async def _transcribe_one_clip(self, path: str, transcribe_audio, transcribe_audio_local_fallback) -> tuple[Optional[str], str]:
        return await transcribe_one_clip(path, transcribe_audio, transcribe_audio_local_fallback)


async def transcribe_one_clip(
    path: str, transcribe_audio=None, transcribe_audio_local_fallback=None, *, started: Optional[float] = None,
) -> tuple[Optional[str], str]:
    """``(transcript_or_None, note)`` for one clip via configured STT with local fallback. Also the
    adapters' group mention gate (``gateway.platforms.helpers.spoken_mention_clips``).
    Every failure logs one ``stt FAILED`` INFO line keyed on ``_STT_LOG_CHAT`` (fork)."""
    if transcribe_audio is None or transcribe_audio_local_fallback is None:
        from speech.transcription.transcriber import transcribe_audio, transcribe_audio_local_fallback
    if started is None:
        started = time.monotonic()
    if _is_remote_media_ref(path):
        if (clips := _STT_CLIPS.get()) is not None:
            clips.append({"path": path, "transcript": None, "provider": None,
                          "retry_class": "download_failed", "attempts": 0})
        _stt_log_failed("audio was not downloaded (remote reference); STT not called", started)
        return None, _DOWNLOAD_FAILED_NOTE
    attempts = len(_STT_RETRY_DELAYS_S) + 1
    transient = missing = raised = False
    for attempt in range(1, attempts + 1):
        try:
            try:
                result = await asyncio.to_thread(transcribe_audio, path, None, "gateway")
                transient = False
            except (ConnectionError, TimeoutError) as exc:  # interrupted mid-request
                result = {"success": False, "transcript": "", "error": f"{type(exc).__name__}: {exc}"}
                transient = True
            if not result.get("success"):
                fallback = await asyncio.to_thread(transcribe_audio_local_fallback, path)
                if fallback.get("success"):
                    logger.info("Configured STT failed; recovered with local STT (chat=%s)", _STT_LOG_CHAT.get())
                    result = fallback
        except Exception as exc:
            # Any other exception ends the clip, but on THIS attempt: the record carries the real count.
            logger.error("Transcription error: %s", type(exc).__name__)
            result = {"success": False, "transcript": "", "error": f"{type(exc).__name__}: {exc}"}
            transient, raised = False, True
            break
        if result.get("success"):
            break
        # Missing file first, and match transient wording on the error with the path cut out:
        # "Audio file not found: .../timeout.ogg" is a missing file, not a timeout.
        error = str(result.get("error") or "")
        missing = error.startswith("Audio file not found")
        # A typed provider classification takes precedence over legacy wording.
        flag = result.get("transient")
        if not transient:
            transient = flag if isinstance(flag, bool) else (
                not missing and _stt_error_is_transient(error.replace(os.path.abspath(path), "").replace(path, ""))
            )
        transient = transient and not missing
        if not transient or attempt == attempts:
            break
        logger.info("stt retry: chat=%s attempt %d/%d after %.1fs: %s", _STT_LOG_CHAT.get(), attempt + 1,
                    attempts, time.monotonic() - started,
                    str(result.get("error")).replace(path, "<audio>")[:200])
        await asyncio.sleep(_STT_RETRY_DELAYS_S[attempt - 1])
    error = "" if result.get("success") else str(result.get("error", "unknown error"))
    if result.get("success"):
        retry_class = "none" if attempt == 1 else "transient_recovered"
        if not (result.get("transcript") or "").strip():
            retry_class = "empty"
    else:
        retry_class = ("error" if raised else "transient_exhausted" if transient
                       else "missing" if missing else "invalid")
    clips = _STT_CLIPS.get()
    if clips is not None:
        clips.append({"path": path, "transcript": result.get("transcript") if result.get("success") else None,
                      "provider": result.get("provider"), "retry_class": retry_class, "attempts": attempt})
    if not result["success"]:
        # Metadata only: the error text can name the cached audio path.
        error = error.replace(os.path.abspath(path), "<audio>").replace(path, "<audio>")
        if transient:
            _stt_log_failed(f"gave up after {attempts} attempts: {error}"[:200], started)
            return None, GatewayInboundTranscriptionMixin._stt_unavailable_note(path, attempts)
        _stt_log_failed(error[:200], started)
        if missing:
            return None, ("[voice message could not be transcribed: the audio file is missing. "
                          "Do not guess at its content; ask the user to resend it.]")
        return None, GatewayInboundTranscriptionMixin._untranscribed_audio_note(path)
    transcript = result["transcript"]
    # STT may return success=True with an empty/whitespace transcript (silence, cut-off);
    # empty quotes make the agent reply to nothing and can loop, so emit a sentinel note.
    # See #41603.
    if not (transcript or "").strip():
        _stt_log_failed("empty transcript (silence/inaudible)", started)
        return None, (
            "[The user sent a voice message but it came through "
            "empty or inaudible — speech-to-text returned no "
            "words. Do not guess at the content; ask the user "
            "to resend or type it out.]"
        )
    return transcript, transcript_note(transcript, path)
