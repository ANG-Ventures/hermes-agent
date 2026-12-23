"""Voice-clip transcription for inbound messages (moved out of ``gateway/run_inbound.py``)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from contextvars import ContextVar
from typing import Any, Optional

from gateway import inbound_record
from gateway.run_common import _UNSET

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
    import hashlib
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
        ``clip_memo`` (path → transcript, note, STT clip record) skips clips an earlier pass already
        transcribed."""
        from gateway.run import _probe_audio_duration
        audio_paths = list(dict.fromkeys(audio_paths))
        if not getattr(self.config, "stt_enabled", True):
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
                notes.append(f"[The user sent a voice message: {abs_path}{suffix}]")
            return (self._prepend_media_prefix("\n\n".join(notes), user_text) if notes else user_text), []

        try:
            from tools.transcription_tools import (
                transcribe_audio, transcribe_audio_local_fallback
            )
        except ModuleNotFoundError as e:
            logger.error("Transcription module unavailable: %s", e)
            for _ in audio_paths:
                _stt_log_failed(f"transcription module unavailable: {e}", time.monotonic())
            return self._prepend_media_prefix("[voice message could not be transcribed]", user_text), []

        enriched_parts = []
        successful_transcripts: list[str] = []
        for path in audio_paths:
            _stt_started = time.monotonic()
            clips = _STT_CLIPS.get()
            if clip_memo is not None and path in clip_memo:
                transcript, note, record = clip_memo[path]
                if transcript is not None:
                    successful_transcripts.append(transcript)
                if clips is not None and record and all(c.get("path") != path for c in clips):
                    clips.append(record)
                enriched_parts.append(note)
                if notes_out is not None:
                    notes_out[path] = note
                continue
            try:
                logger.debug("Transcribing user voice: %s", path)
                transcript, note = await self._transcribe_one_clip(
                    path, transcribe_audio, transcribe_audio_local_fallback,
                )
                if clip_memo is not None:
                    record = next((c for c in reversed(clips or []) if c.get("path") == path), None)
                    clip_memo[path] = (transcript, note, record)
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
        if clip_memo is None:
            clip_memo = event._gateway_pending_stt_clips = {}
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
        event._voice_diag = _voice_diag_summary(_clips, _n, getattr(self.config, "stt_enabled", True))
        _voice_diag("transcribed", event, **event._voice_diag)
        inbound_record.attach_transcript(event, audio_paths, _clips)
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
        event._gateway_pending_stt_echoed = max(already_echoed, len(transcripts))
        event._gateway_pending_stt_echo_sent = True
        await self._echo_stt_transcripts(
            adapter, source, transcripts[already_echoed:], metadata=metadata, log_context=log_context,
        )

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
    def _untranscribed_audio_note(path: str) -> str:
        """One minimal neutral marker for every STT failure. Never mention "no STT provider" or setup
        steps — persisted in history they make the model keep volunteering STT-setup advice."""
        if _is_remote_media_ref(path):
            return _DOWNLOAD_FAILED_NOTE
        from tools.credential_files import to_agent_visible_cache_path
        agent_path = to_agent_visible_cache_path(os.path.abspath(path))
        return f"[voice message could not be transcribed automatically; the audio is available at: {agent_path}]"

    @staticmethod
    def _stt_unavailable_note(path: str, attempts: int) -> str:
        """Terminal note after every transient retry failed: says so, so the model tells the user
        instead of acting on a neutral marker or the empty-content placeholder."""
        from tools.credential_files import to_agent_visible_cache_path
        agent_path = to_agent_visible_cache_path(os.path.abspath(path))
        return (f"[voice message could not be transcribed: the speech-to-text service was unavailable "
                f"after {attempts} attempts; the audio is available at: {agent_path}. Do not guess at its "
                "content; tell the user it could not be transcribed and ask them to resend or type it.]")

    async def _transcribe_one_clip(
        self, path: str, transcribe_audio, transcribe_audio_local_fallback, *, started: Optional[float] = None,
    ) -> tuple[Optional[str], str]:
        """``(transcript_or_None, note)`` for one clip via configured STT with local fallback.
        Every failure logs one ``stt FAILED`` INFO line keyed on ``_STT_LOG_CHAT`` (fork)."""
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
                return None, self._stt_unavailable_note(path, attempts)
            _stt_log_failed(error[:200], started)
            if missing:
                return None, ("[voice message could not be transcribed: the audio file is missing. "
                              "Do not guess at its content; ask the user to resend it.]")
            return None, self._untranscribed_audio_note(path)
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
        # Plain quoted line: a "The user sent a voice message..." wrapper read as a meta-instruction
        # and made the LLM comment on voice mode instead.
        return transcript, f'"{transcript}"'
