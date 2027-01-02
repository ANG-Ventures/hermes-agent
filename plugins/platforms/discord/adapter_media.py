"""Discord native media uploads and delivery fallbacks."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent.i18n import t
from gateway.platforms._shared import answer_lost, merge_undelivered, request_never_left, undelivered_error
from gateway.platforms.base import SendResult

logger = logging.getLogger("plugins.platforms.discord.adapter")

# Default Discord attachment cap for DMs / channels without a guild boost
# context. 20 MiB since the Sep 3 2026 API change (10 MiB before); guild
# channels expose a boost-raised limit via ``guild.filesize_limit``, but
# discord.py's fallback constant can lag the platform default, so the
# effective limit is never taken below this floor. See issue #50846 and
# https://docs.discord.com/developers/change-log (Sep 3, 2026).
_DISCORD_DEFAULT_UPLOAD_LIMIT_BYTES = 20 * 1024 * 1024
# A long reply file stays under the smallest attachment cap Discord has had (8 MiB), so it never trips
# the per-channel upload preflight; a bigger reply goes out as several files.
_DISCORD_REPLY_FILE_MAX_BYTES = 7 * 1024 * 1024


def files_not_the_senders(message: Any, replied_to: Any, snapshot_files: list, replied_files: list) -> list:
    """Attachments that are not the sender's text: a file on someone else's replied-to message, or on a
    forwarded one (a snapshot names no author). They are cached with a path note, never inlined."""
    replied_author_id = getattr(getattr(replied_to, "author", None), "id", None)
    return snapshot_files + ([] if replied_author_id == message.author.id else replied_files)


def replied_files_for_turn(client: Any, replied_to: Any) -> tuple[list, bool]:
    """The replied-to message's files this turn takes in, and whether this bot sent that message.
    The bot's own audio (its voice note) is what it already said: never the user's speech and never
    the reply's type, or a typed reply to it is transcribed back as the user's words (#150824)."""
    files = list(getattr(replied_to, "attachments", None) or [])
    own_id = getattr(getattr(client, "user", None), "id", None)
    if own_id is None or getattr(getattr(replied_to, "author", None), "id", None) != own_id:
        return files, False
    return [f for f in files if not (f.content_type or "").startswith("audio/")], True


_OPUS_GRANULE_RATE = 48000  # Ogg/Opus granule positions always count 48 kHz samples (RFC 7845 §4)


def _ogg_opus_duration(data: bytes) -> Optional[float]:
    """Playback seconds of an Ogg/Opus stream (last page's granule position minus the OpusHead
    pre-skip), or None when ``data`` is not Ogg/Opus. Dependency-free: Discord needs the real
    length for the voice-message scrubber, and a byte-size guess is wrong for every bitrate."""
    if data[:4] != b"OggS" or len(data) < 27:
        return None
    head = 27 + data[26]  # first packet follows the page header and its segment table
    if data[head:head + 8] != b"OpusHead" or len(data) < head + 12:
        return None
    pre_skip = int.from_bytes(data[head + 10:head + 12], "little")
    granule, pos = None, 0
    # Walk page headers by their segment tables: an "OggS" byte run inside packet data is not a page.
    while data[pos:pos + 4] == b"OggS" and pos + 27 <= len(data):
        body_start = pos + 27 + data[pos + 26]
        if body_start > len(data):
            break
        page_granule = int.from_bytes(data[pos + 6:pos + 14], "little", signed=True)
        if page_granule != -1:  # -1: no packet ends on this page
            granule = page_granule
        pos = body_start + sum(data[pos + 27:body_start])
    if granule is None:
        return None
    secs = (granule - pre_skip) / _OPUS_GRANULE_RATE
    return secs if secs > 0 else None


def _without(errors: dict[str, str], urls: list[str]) -> dict[str, str]:
    return {url: error for url, error in errors.items() if url not in urls}


class DiscordMediaMixin:
    name: str
    warning_notifications_enabled: Any
    _is_forum_parent: Any
    _forum_post_file: Any
    _resolve_channel: Any
    REPLY_FILE_MAX_BYTES = _DISCORD_REPLY_FILE_MAX_BYTES

    async def _collect_turn_media(self, message: Any, others: list, files_only: list) -> tuple:
        """``_collect_attachment_media`` of the sender's own attachments, then of *others* (forwarded or replied
        to), plus how many of ``media_urls`` are the sender's own (t_73b5f25b)."""
        collect = self._collect_attachment_media  # ty: ignore[missing-attribute]  # DiscordAdapter's
        urls, types, inlined, injection = await collect(list(message.attachments))
        own = len(urls)
        if others:
            more = await collect(others, files_only)
            urls, types, inlined = urls + more[0], types + more[1], inlined + more[2]
            injection = "\n\n".join(filter(None, (injection, more[3]))) or None
        return urls, types, inlined, injection, own

    def reply_message_count(self, content: str, metadata: Optional[dict[str, Any]] = None) -> int:
        """Messages ``send(content)`` would post (its 2,000-char split of the formatted text)."""
        formatted = self.format_message(content)
        return 1 if len(formatted) <= self.MAX_MESSAGE_LENGTH else len(self.truncate_message(formatted, self.MAX_MESSAGE_LENGTH))

    async def send_reply_document(
        self, chat_id: str, file_path: str, caption: Optional[str] = None, file_name: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Remove a bare caption unless the commentary fallback needs the forum starter."""
        result = await self._send_local_file(chat_id, file_path, caption, file_name=file_name,
                                             not_found="File not found", kind="reply file", metadata=metadata)
        if not result.success and result.message_id:  # accepted without the attachment (#66797)
            thread_id = (result.raw_response or {}).get("thread_id")
            if thread_id and metadata and metadata.get("_interim_send"):
                # Commentary reuses this per-send copy, not the next message's metadata.
                metadata["thread_id"] = thread_id
                return result
            await self.delete_message(chat_id, str(result.message_id))
            result.message_id = None
        return result

    async def delete_message(self, chat_id: str, message_id: str) -> bool:
        """Delete a message the bot posted; False when Discord refuses (missing permission, gone)."""
        from plugins.platforms.discord.adapter import _prompt_target_id
        if not self._client:
            return False
        try:
            channel = await self._resolve_channel(_prompt_target_id(chat_id, None))
            if channel is None:
                return False
            await channel.get_partial_message(int(message_id)).delete()
            return True
        except Exception as e:  # health: allow BLE001 -- best-effort delete: every failure is a logged False
            logger.debug("[%s] Could not delete Discord message %s: %s", self.name, message_id, e)
            return False

    @staticmethod
    def _discord_upload_limit_bytes(channel: Any) -> int:
        """Return the effective Discord attachment size limit for *channel*.

        Prefer the guild's boost-aware ``filesize_limit`` when present; fall
        back to the platform default for DMs / group DMs without a guild.
        The guild value is floored at the platform default: discord.py's
        unboosted-tier constant can lag a platform-wide raise (10 MiB in
        2.7.1 vs the 20 MiB default since Sep 3 2026), and under-reporting
        makes the preflight reject files Discord would accept.
        """
        guild = getattr(channel, "guild", None)
        if guild is not None:
            limit = getattr(guild, "filesize_limit", None)
            if isinstance(limit, int) and limit > 0:
                return max(limit, _DISCORD_DEFAULT_UPLOAD_LIMIT_BYTES)
        return _DISCORD_DEFAULT_UPLOAD_LIMIT_BYTES

    async def _reject_oversized_upload(
        self, channel: Any, file_path: str, filename: str, *, caption: Optional[str] = None,
    ) -> Optional[SendResult]:
        """Preflight ``file_path`` against the channel's upload cap (#50846): a doomed
        ``413`` round-trip is skipped and the user gets a notice naming the size and the
        limit. Returns the failed result, or ``None`` when the file may be uploaded."""
        try:
            file_size = os.path.getsize(file_path)
        except OSError as exc:
            return SendResult(success=False, error=f"Cannot stat file {filename}: {exc}")
        limit = self._discord_upload_limit_bytes(channel)
        if file_size <= limit:
            return None
        size_mb = file_size / (1024 * 1024)
        limit_mb = limit / (1024 * 1024)
        error = f"File too large for Discord upload: {filename} is {size_mb:.1f} MB (limit {limit_mb:.0f} MB)"
        logger.warning("[%s] %s", self.name, error)
        notice = t(
            "platform.discord.media.upload_too_large",
            filename=filename, size_mb=f"{size_mb:.1f}", limit_mb=f"{limit_mb:.0f}")
        told = False
        try:
            shown = self.warning_notifications_enabled()
            if shown:
                # Legacy: the notice is posted in-channel only (forum parents get no bare notice).
                if not self._is_forum_parent(channel):
                    await channel.send(content=notice)
                    told = True
            elif caption:
                # Hidden: the requested caption still travels, on the channel's native shape.
                if self._is_forum_parent(channel):
                    await self._send_to_forum(channel, caption)
                else:
                    await channel.send(content=caption)
        except Exception:
            logger.debug("[%s] Failed to send oversized-file notice for %s", self.name, filename, exc_info=True)
        return SendResult(success=False, error=error, raw_response={"failure_notice_sent": True} if told else None)

    async def _upload_channel(self, chat_id: str, metadata: Optional[dict[str, Any]]) -> Any:
        """The channel of an upload. A lookup with no answer is raised as another error: no file was posted yet. Its
        text leaves out the cause (logged with it): a session host takes "timed out" for a lost answer to the file."""
        from plugins.platforms.discord.adapter import _prompt_target_id

        try:
            return await self._resolve_channel(_prompt_target_id(chat_id, metadata))
        except Exception as e:
            if answer_lost(e) or request_never_left(e):
                raise RuntimeError(f"channel {chat_id} could not be looked up") from e
            raise

    async def _send_file_attachment(
        self, chat_id: str, file_path: str, caption: Optional[str] = None,
        file_name: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send a local file as a Discord attachment (forum channels get a new thread). Path-based
        ``discord.File`` only: the open-handle form can race the multipart encoder after an image
        batch and yield zero attachments — a silent drop for video/document MEDIA tags.

        See #66797.
        """
        from plugins.platforms.discord.adapter import discord

        if not self._client:
            return SendResult(success=False, error="Not connected")
        if not os.path.isfile(file_path):
            return SendResult(success=False, error=f"File not found: {file_path}")
        channel = await self._upload_channel(chat_id, metadata)
        if not channel:
            return SendResult(success=False, error=f"Channel {chat_id} not found")
        filename = file_name or os.path.basename(file_path)
        rejected = await self._reject_oversized_upload(channel, file_path, filename, caption=caption)
        if rejected is not None:
            return rejected
        logger.info(
            "[%s] Sending file attachment %s (%s) to %s", self.name, filename,
            os.path.splitext(filename)[1].lower() or "no-ext", chat_id,
        )
        # Path-based File (discord.py owns open/close); ``files=[...]`` over deprecated ``file=``.
        discord_file = discord.File(file_path, filename=filename)
        if self._is_forum_parent(channel):
            result = await self._forum_post_file(
                channel, content=(caption or "").strip(), files=[discord_file],
            )
            return result
        msg = await channel.send(content=caption if caption else None, files=[discord_file])
        attachments = getattr(msg, "attachments", None) or []
        if not attachments:
            # Discord accepted the message but attached nothing: fail loud instead of a silent drop.
            # Discord accepted the message but attached nothing — the failure mode reported in #66797 (MEDIA
            # video stripped from text, no attachment, no prior log line).
            logger.warning(
                "[%s] Discord returned message %s with no attachments for %s", self.name,
                getattr(msg, "id", "?"), filename,
            )
            return SendResult(
                success=False,
                error=f"Discord accepted the message but attached no files ({filename})",
                message_id=str(getattr(msg, "id", "") or "") or None,
            )
        return SendResult(success=True, message_id=str(msg.id))


    async def _post_images(self, channel: Any, content: Optional[str], files: list) -> Optional[str]:
        """Post one message with ``files``. ``None`` when it arrived, the error of a refused forum post, "" when Discord
        gave no answer: the images may be in the chat, so the caller must not upload them again. Raises otherwise."""
        try:
            if self._is_forum_parent(channel):
                result = await self._forum_post_file(channel, content=(content or "").strip(), files=files)
                return undelivered_error(result)
            await channel.send(content=content, files=files)
        except Exception as e:
            if not answer_lost(e):
                raise
            logger.warning("[%s] No answer to an upload of %d image(s); not sending them again", self.name, len(files))
            return ""
        return None

    def _after_post(self, undelivered: dict[str, str], missed: Optional[str], posted: list[str],
                    oversized: list[str]) -> dict[str, str]:
        """``undelivered`` after a post of the images ``posted`` with the skip notices for ``oversized``."""
        if missed is not None:
            return {**undelivered, **dict.fromkeys(posted, missed)}
        return _without(undelivered, oversized) if self.warning_notifications_enabled() else undelivered

    async def send_multiple_images(
        self, chat_id: str, images: list[tuple[str, str]],
        metadata: Optional[dict[str, Any]] = None, human_delay: float = 0.0,
    ) -> SendResult:
        """Send images as one Discord message (<=10 attachments): URLs are downloaded and uploaded
        inline (bare links don't render); on chunk failure the remainder uses the per-image loop."""
        from plugins.platforms.discord.adapter import _prompt_target_id, _image_ext_from_content_type, _read_url_image_with_redirect_guard, is_safe_url

        if not self._client:
            return SendResult(success=False, error="Not connected")
        if not images:
            return SendResult(success=False, error="no images to send")
        try:
            import discord as _discord_mod
            import io as _io
            from urllib.parse import unquote as _unquote
        except Exception:  # pragma: no cover
            return await super().send_multiple_images(chat_id, images, metadata, human_delay)
        try:
            channel = await self._resolve_channel(_prompt_target_id(chat_id, metadata))
            if not channel:
                logger.warning("[%s] Channel %s not found for multi-image send", self.name, chat_id)
                return SendResult(success=False, error=f"Channel {chat_id} not found")
        except Exception as e:
            logger.warning("[%s] Failed to resolve channel for multi-image send: %s", self.name, e)
            return await super().send_multiple_images(chat_id, images, metadata, human_delay)
        CHUNK = 10
        chunks = [images[i:i + CHUNK] for i in range(0, len(images), CHUNK)]
        undelivered: dict[str, str] = {}  # as the base method reports it
        delivered = told = False  # told: a skip notice or link reached the chat (no second notice)
        for chunk_idx, chunk in enumerate(chunks):
            if human_delay > 0 and chunk_idx > 0:
                await asyncio.sleep(human_delay)
            files: list[Any] = []
            captions: list[str] = []
            skip_notices: list[str] = []
            posted: list[str] = []  # the URL of each of ``files``
            oversized: list[str] = []  # the URL of each of ``skip_notices``
            aiohttp_session = None
            try:
                for image_url, alt_text in chunk:
                    if alt_text:
                        captions.append(alt_text)
                    if image_url.startswith("file://"):
                        local_path = _unquote(image_url[7:])
                        if not os.path.exists(local_path):
                            logger.warning("[%s] Skipping missing image: %s", self.name, local_path)
                            undelivered[image_url] = "Image file not found"
                            continue
                        # Same preflight as _send_file_attachment (#50846): an oversized
                        # local image would 413 the whole chunk and drop its siblings
                        # into the fallback path.
                        try:
                            _img_size = os.path.getsize(local_path)
                        except OSError as stat_err:
                            logger.warning(
                                "[%s] Skipping unreadable image %s: %s",
                                self.name, local_path, stat_err,
                            )
                            undelivered[image_url] = f"Cannot read image: {stat_err}"
                            continue
                        _img_limit = self._discord_upload_limit_bytes(channel)
                        if _img_size > _img_limit:
                            logger.warning(
                                "[%s] Skipping oversized image in batch: %s is %.1f MB (limit %.0f MB)",
                                self.name, os.path.basename(local_path),
                                _img_size / (1024 * 1024), _img_limit / (1024 * 1024),
                            )
                            skip_notices.append(t(
                                "platform.discord.media.image_skipped_too_large",
                                filename=os.path.basename(local_path),
                                size_mb=f"{_img_size / (1024 * 1024):.1f}",
                                limit_mb=f"{_img_limit / (1024 * 1024):.0f}"))
                            oversized.append(image_url)
                            undelivered[image_url] = "Image too large for Discord"
                            continue
                        files.append(_discord_mod.File(local_path, filename=os.path.basename(local_path)))
                        posted.append(image_url)
                    else:
                        if not is_safe_url(image_url):
                            logger.warning("[%s] Blocked unsafe image URL in batch", self.name)
                            continue
                        # Download to BytesIO so it renders inline
                        try:
                            import aiohttp as _aiohttp
                            from gateway.platforms.base import resolve_proxy_url, proxy_kwargs_for_aiohttp
                            _proxy = resolve_proxy_url(platform_env_var="DISCORD_PROXY")
                            _sess_kw, _req_kw = proxy_kwargs_for_aiohttp(_proxy)
                            if aiohttp_session is None:
                                from utils.url_safety import create_ssrf_safe_aiohttp_session
                                aiohttp_session = create_ssrf_safe_aiohttp_session(**_sess_kw)
                            status, data, headers = await _read_url_image_with_redirect_guard(
                                aiohttp_session, image_url,
                                timeout=_aiohttp.ClientTimeout(total=30), request_kwargs=_req_kw,
                            )
                            if status != 200:
                                logger.warning(
                                    "[%s] Failed to download image (HTTP %d) in batch: %s",
                                    self.name, status, image_url[:80],
                                )
                                continue
                            ext = _image_ext_from_content_type(headers.get("content-type", "image/png"))
                            files.append(_discord_mod.File(_io.BytesIO(data), filename=f"image_{len(files)}.{ext}"))
                            posted.append(image_url)
                        except Exception as dl_err:
                            logger.warning("[%s] Download failed for %s: %s", self.name, image_url[:80], dl_err)
                            continue
                if not files:
                    # Everything in this chunk was skipped. Still surface any
                    # oversized-file notices so the drop is not silent.
                    shown = self.warning_notifications_enabled()
                    if not shown and captions:
                        if self._is_forum_parent(channel):
                            await self._send_to_forum(channel, captions[0])
                        else:
                            await channel.send(content=captions[0])
                    if skip_notices and shown and not self._is_forum_parent(channel):
                        try:
                            await channel.send(content="\n".join(skip_notices))
                            told = True
                            undelivered = _without(undelivered, oversized)
                        except Exception:
                            logger.debug(
                                "[%s] Failed to send oversized-image notices",
                                self.name, exc_info=True,
                            )
                    continue
                # Use the first caption if any (Discord only has one message body for the group)
                content = captions[0] if captions else None
                if skip_notices:
                    content = self.warning_text("\n".join(([content] if content else []) + skip_notices), content)
                logger.info(
                    "[%s] Sending %d image(s) as single Discord message (chunk %d/%d)",
                    self.name, len(files), chunk_idx + 1, len(chunks),
                )
                missed = await self._post_images(channel, content, files)
                delivered = delivered or missed is None
                undelivered = self._after_post(undelivered, missed, posted, oversized)
            except Exception as e:
                logger.warning(
                    "[%s] Multi-image Discord send failed (chunk %d/%d), falling back to per-image: %s",
                    self.name, chunk_idx + 1, len(chunks), e, exc_info=True,
                )
                fallback = await super().send_multiple_images(chat_id, chunk, metadata, human_delay=human_delay)
                delivered, told = delivered or fallback.success, told or fallback.link_fallback
                merge_undelivered(undelivered, chunk, fallback)
            finally:
                if aiohttp_session is not None:
                    try:
                        await aiohttp_session.close()
                    except Exception:
                        pass
        return SendResult(success=delivered, error=None if delivered else "all images failed to send",
                          link_fallback=told and not delivered,
                          raw_response={"undelivered_images": undelivered} if undelivered else None)


    async def send_voice(
        self, chat_id: str, audio_path: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
        is_voice: Optional[bool] = None, **kwargs,
    ) -> SendResult:
        """Deliver audio. ``is_voice=False`` is the media dispatch's plain audio attachment (sound
        effect, music, an mp3 without ``[[audio_as_voice]]``): it goes out as a regular file under
        its real name, which Discord renders with an inline player. Voice intent (``True`` from
        ``[[audio_as_voice]]``, or no flag: auto-TTS and voice replies) becomes a native voice
        message, which Discord only plays as Ogg/Opus."""
        if is_voice is False:
            return await self._send_local_file(
                chat_id, audio_path, caption, not_found="Audio file not found", kind="audio",
                metadata=metadata,
            )
        from plugins.platforms.discord.adapter import discord

        try:
            import io
            channel = await self._upload_channel(chat_id, metadata)
            if not channel:
                return SendResult(success=False, error=f"Channel {chat_id} not found")
            if not os.path.exists(audio_path):
                return SendResult(success=False, error=f"Audio file not found: {audio_path}")
            filename = os.path.basename(audio_path)
            rejected = await self._reject_oversized_upload(channel, audio_path, filename, caption=caption)
            if rejected is not None:
                return rejected
            reference = self._reply_reference_for_send(reply_to, channel)
            # Forum channels reject POST /messages (native voice path too); create a thread post instead.
            if self._is_forum_parent(channel):
                file_data = await asyncio.to_thread(Path(audio_path).read_bytes)
                forum_file = discord.File(io.BytesIO(file_data), filename=filename)
                return await self._forum_post_file(
                    channel, content=(caption or "").strip(), file=forum_file,
                )
            voice = await self._ogg_opus_voice_payload(audio_path)
            if voice is not None:
                try:
                    return await self._post_voice_message(channel, *voice, reply_to=reply_to, reference=reference)
                except Exception as voice_err:
                    if answer_lost(voice_err):
                        raise  # it may be in the chat: as a file it would be there twice
                    logger.debug("Voice message flag failed, falling back to file: %s", voice_err)
            else:
                logger.warning(
                    "[%s] %s is not Ogg/Opus and could not be transcoded (install ffmpeg for voice "
                    "messages); sending it as an audio attachment", self.name, filename)
            file_data = await asyncio.to_thread(Path(audio_path).read_bytes)
            file = discord.File(io.BytesIO(file_data), filename=filename)
            try:
                msg = await channel.send(file=file, reference=reference)
            except Exception as send_err:
                if reference is not None and self._is_reply_reference_rejected(send_err):
                    msg = await channel.send(file=file, reference=None)
                else:
                    raise
            return SendResult(success=True, message_id=str(msg.id))
        except Exception as e:  # pragma: no cover - defensive logging
            logger.error("[%s] Failed to send audio: %s", self.name, e, exc_info=True)
            if answer_lost(e):
                return SendResult(success=False, error=str(e) or "timed out", raw_response={"delivery_uncertain": True})
            return SendResult(success=False, error=str(e))

    @staticmethod
    async def _ogg_opus_voice_payload(audio_path: str) -> Optional[tuple[bytes, float]]:
        """``(ogg_opus_bytes, duration_secs)`` for a voice message: the file itself when it already
        is Ogg/Opus, else an ffmpeg transcode; None when neither yields Ogg/Opus."""
        from gateway.platforms.base import transcode_to_ogg_opus

        data = await asyncio.to_thread(Path(audio_path).read_bytes)
        duration = _ogg_opus_duration(data)
        if duration is not None:
            return data, duration
        converted = await asyncio.to_thread(transcode_to_ogg_opus, audio_path, bitrate="48k", timeout=30)
        if not converted:
            return None
        try:
            data = await asyncio.to_thread(Path(converted).read_bytes)
        finally:
            with contextlib.suppress(OSError):
                os.unlink(converted)
        duration = _ogg_opus_duration(data)
        return (data, duration) if duration is not None else None

    async def _post_voice_message(
        self, channel: Any, data: bytes, duration_secs: float, *, reply_to: Optional[str], reference: Any,
    ) -> SendResult:
        """POST a native voice message (flags=8192) with Ogg/Opus ``data`` via the raw API."""
        from plugins.platforms.discord.adapter import discord

        payload_data: dict[str, Any] = {
            "flags": 8192,
            "attachments": [{
                "id": "0", "filename": "voice-message.ogg", "duration_secs": round(duration_secs, 2),
                "waveform": base64.b64encode(bytes([128] * 256)).decode(),
            }],
        }
        if reference is not None:
            payload_data["message_reference"] = {"message_id": str(reply_to), "fail_if_not_exists": False}
        form = [
            {"name": "payload_json", "value": json.dumps(payload_data)},
            {"name": "files[0]", "value": data, "filename": "voice-message.ogg", "content_type": "audio/ogg"},
        ]
        msg_data = await self._client.http.request(
            discord.http.Route("POST", "/channels/{channel_id}/messages", channel_id=channel.id),
            form=form,
        )
        return SendResult(success=True, message_id=str(msg_data["id"]))


    async def _send_local_file(self, chat_id, path, caption, *, file_name=None, not_found: str, kind: str, metadata=None):
        """A failed attachment is a failed delivery, never a successful text notice."""
        try:
            return await self._send_file_attachment(chat_id, path, caption, file_name=file_name, metadata=metadata)
        except FileNotFoundError:
            return SendResult(success=False, error=f"{not_found}: {path}")
        except Exception as e:  # pragma: no cover - defensive logging
            logger.error("[%s] Failed to send %s: %s", self.name, kind, e, exc_info=True)
            if answer_lost(e):  # the file may be in the chat
                return SendResult(success=False, error=str(e) or "timed out", raw_response={"delivery_uncertain": True})
            return SendResult(success=False, error=str(e) or type(e).__name__)


    async def send_image_file(
        self, chat_id: str, image_path: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send a local image file natively as a Discord file attachment."""
        return await self._send_local_file(
            chat_id, image_path, caption, not_found="Image file not found", kind="local image",
            metadata=metadata,
        )


    async def _send_url_media(
        self, chat_id: str, url: str, caption: Optional[str], *, kind: str,
        filename_for, fallback, metadata: Optional[dict], error_metadata: Optional[dict],
    ) -> SendResult:
        """Download ``url`` and post it as a native attachment (Discord renders those inline).
        ``fallback(metadata)`` is the base-adapter URL send (``error_metadata`` after download failure)."""
        from plugins.platforms.discord.adapter import _prompt_target_id, _read_url_image_with_redirect_guard, discord, is_safe_url

        if not self._client:
            return SendResult(success=False, error="Not connected")
        if not is_safe_url(url):
            logger.warning("[%s] Blocked unsafe %s URL during Discord send_%s", self.name, kind, kind)
            return await fallback(metadata)
        try:
            import aiohttp
            channel = await self._resolve_channel(_prompt_target_id(chat_id, metadata))
            if not channel:
                return SendResult(success=False, error=f"Channel {chat_id} not found")
            from gateway.platforms.base import resolve_proxy_url, proxy_kwargs_for_aiohttp
            _sess_kw, _req_kw = proxy_kwargs_for_aiohttp(resolve_proxy_url(platform_env_var="DISCORD_PROXY"))
            from utils.url_safety import create_ssrf_safe_aiohttp_session
            async with create_ssrf_safe_aiohttp_session(**_sess_kw) as session:
                status, data, headers = await _read_url_image_with_redirect_guard(
                    session, url, timeout=aiohttp.ClientTimeout(total=30), request_kwargs=_req_kw,
                )
                if status != 200:
                    raise Exception(f"Failed to download {kind}: HTTP {status}")
                import io
                file = discord.File(io.BytesIO(data), filename=filename_for(headers))
                if self._is_forum_parent(channel):
                    return await self._forum_post_file(channel, content=(caption or "").strip(), file=file)
                try:
                    msg = await channel.send(content=caption if caption else None, file=file)
                except Exception as e:  # health: allow BLE001 -- raised again unless the answer was lost
                    if not answer_lost(e):
                        raise
                    logger.warning("[%s] No answer to an upload of an %s; its link is not sent after it", self.name, kind)
                    return SendResult(success=False, error=str(e) or "timed out", raw_response={"delivery_uncertain": True})
                return SendResult(success=True, message_id=str(msg.id))
        except ImportError:
            logger.warning("[%s] aiohttp not installed, falling back to URL. Run: pip install aiohttp", self.name, exc_info=True)
            return await fallback(error_metadata)
        except Exception as e:  # pragma: no cover - defensive logging
            logger.error("[%s] Failed to send %s attachment, falling back to URL: %s", self.name, kind, e, exc_info=True)
            return await fallback(error_metadata)


    async def send_image(
        self, chat_id: str, image_url: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send an image natively as a Discord file attachment."""
        from plugins.platforms.discord.adapter import _prompt_target_id, _image_ext_from_content_type

        return await self._send_url_media(
            chat_id, image_url, caption, kind="image",
            filename_for=lambda h: f"image.{_image_ext_from_content_type(h.get('content-type', 'image/png'))}",
            fallback=lambda md: super(DiscordMediaMixin, self).send_image(chat_id, image_url, caption, reply_to, metadata=md),
            metadata=metadata, error_metadata=metadata,
        )


    async def send_animation(
        self, chat_id: str, animation_url: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send an animated GIF natively as a Discord file attachment."""
        return await self._send_url_media(
            chat_id, animation_url, caption, kind="animation", filename_for=lambda _h: "animation.gif",
            fallback=lambda md: super(DiscordMediaMixin, self).send_animation(chat_id, animation_url, caption, reply_to, metadata=md),
            metadata=metadata, error_metadata=metadata,
        )


    async def send_video(
        self, chat_id: str, video_path: str, caption: Optional[str] = None,
        reply_to: Optional[str] = None, metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send a local video file natively as a Discord attachment."""
        return await self._send_local_file(
            chat_id, video_path, caption, not_found="Video file not found", kind="local video",
            metadata=metadata,
        )


    async def send_document(
        self, chat_id: str, file_path: str, caption: Optional[str] = None,
        file_name: Optional[str] = None, reply_to: Optional[str] = None,
        metadata: Optional[dict[str, Any]] = None,
    ) -> SendResult:
        """Send an arbitrary file natively as a Discord attachment."""
        return await self._send_local_file(
            chat_id, file_path, caption, file_name=file_name, not_found="File not found", kind="document",
            metadata=metadata,
        )

