"""Relay media client — gateway↔connector media plane (Phase 2). EXPERIMENTAL.

The relay wire carries media BY REFERENCE: inbound ``media_urls`` name connector
re-hosts (``{connector}/relay/media/{id}``) and an outbound ``send_media`` op names
a ``source_url`` the connector resolves back to bytes. ``download(url)`` GETs a
re-hosted attachment to a local temp file (vision/file tools consume LOCAL paths,
like every native adapter); ``upload(path)`` POSTs local bytes to ``/relay/media``
and returns the reference for a subsequent ``send_media`` op. Both present the
per-gateway signed bearer the WS upgrade uses; stdlib ``urllib`` in a thread executor.
"""

from __future__ import annotations

import asyncio
import email.message
import email.utils
import hashlib
import http.client
import json
import logging
import mimetypes
import os
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Optional

from gateway.platforms.event import clean_attachment_filename
from gateway.relay.auth import make_upgrade_token
from hermes_cli.urllib_security import open_credentialed_url, require_tls_or_loopback

logger = logging.getLogger(__name__)

# Mirrors the connector's MEDIA_MAX_BYTES (mediaStore.ts): fail fast here
# instead of round-tripping to a connector 413.
MEDIA_MAX_BYTES = 25 * 1024 * 1024
_MAX_FILENAME_BYTES = 255
_MAX_EXTENSION_BYTES = 64

_REQUEST_TIMEOUT_S = 30.0

# Upload retry: the delays BEFORE each extra attempt (3 attempts in all). A transient
# hop failure (an egress proxy's own 403, a reset, a connector store outage) usually
# clears within seconds, and a dropped attachment is worse than a short wait. Worst
# case per file is 3 x _REQUEST_TIMEOUT_S + 7s, well inside cron's per-attachment
# media-send timeout (300s default).
_UPLOAD_RETRY_DELAYS_S = (2.0, 5.0)
# Statuses worth another attempt. The connector itself never answers 403 on
# POST /relay/media (401 bad bearer, 413 too large, 400 client fault, 503 store
# down), so a 403 is an intermediary refusing on its own. 401/400/413/415 are final.
_UPLOAD_RETRY_STATUSES = frozenset({403, 408, 429, 500, 502, 503, 504})

#: A file a Discord holder keeps for us: how long one try may take in all (25 MB at 1.7 Mbit/s), however steadily it
#: trickles, and for how long the files of one message are tried again. ``_REQUEST_TIMEOUT_S`` is for one network read.
FILE_TRY_S = 120.0
FILE_WAIT_S = 300.0
_FILE_AGAIN_S = (0.5, 1.0, 2.0, 5.0)  # the last one from then on
#: Files from a holder are fetched on threads of their own: slow ones must not use up the process's shared threads,
#: which the task that reads the link waits for too.
_FILE_THREADS = ThreadPoolExecutor(8, thread_name_prefix="relay-file")

# Discord's CDN (and other public hosts) 403 urllib's default UA, which
# silently killed every CDN pass-through download. Always send a descriptive UA.
_MEDIA_USER_AGENT = "HermesAgent-Relay/1.0 (+https://github.com/NousResearch/hermes-agent)"


def media_base_url(relay_dial_url: str) -> str:
    """Map the ``ws(s)://…/relay`` dial URL to the ``http(s)://…`` connector base.

    Every connector HTTP route carries a bearer, so a plaintext base off loopback
    raises ``ValueError`` (``require_tls_or_loopback``)."""
    raw = (relay_dial_url or "").strip().rstrip("/")
    if raw.startswith("ws://"):
        raw = "http://" + raw[len("ws://") :]
    elif raw.startswith("wss://"):
        raw = "https://" + raw[len("wss://") :]
    raw = raw.removesuffix("/relay")
    return require_tls_or_loopback(raw)


def file_sha256(path: str | Path) -> Optional[str]:
    """Blocking. What a file that travels beside a sealed link is named by, in a line of that link. None when it
    cannot be read or is over ``MEDIA_MAX_BYTES``: no side takes such a file."""
    try:
        with open(path, "rb") as file:
            data = file.read(MEDIA_MAX_BYTES + 1)
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest() if len(data) <= MEDIA_MAX_BYTES else None


class RelayMediaClient:
    """Authenticated client for the connector's ``/relay/media`` routes."""

    def __init__(self, base_url: str, gateway_id: Optional[str], secret: Optional[str],
                 takes_files: Optional[Callable[[], bool]] = None) -> None:
        #: Behind a Discord holder: whether its link is up, and it checks files. Without the link, nothing says who
        #: listens at the address.
        self._takes_files = takes_files
        self._base_url = base_url.rstrip("/")
        self._gateway_id = gateway_id or ""
        self._secret = secret or ""
        self._warned_foreign_rehosts: set[tuple] = set()

    @property
    def enabled(self) -> bool:
        """True when the client can authenticate (per-gateway creds present)."""
        return bool(self._base_url and self._gateway_id and self._secret)

    def _bearer(self) -> str:
        return make_upgrade_token(self._gateway_id, self._secret)

    def is_relay_media_url(self, url: str) -> bool:
        """Is ``url`` a connector re-host reference (needs our bearer to GET)?

        Only a URL on the connector's own origin (scheme, host, effective port) under
        its ``{base path}/relay/media/`` gets the bearer: inbound ``media_urls`` are
        platform-influenced, so a bare path-substring match would hand the bearer to
        any host that names that path. Userinfo is refused outright so a parser
        differential (``https://evil\\@connector/…``) cannot split host and target.
        """
        from hermes_cli.urllib_security import dials_loopback, url_origin

        try:
            candidate = urllib.parse.urlsplit(url or "")
            base = urllib.parse.urlsplit(self._base_url)
            origin, base_origin = url_origin(url), url_origin(self._base_url)
        except ValueError:
            return False
        if "@" in candidate.netloc or "\\" in candidate.netloc or origin[0] not in ("http", "https"):
            return False
        if not origin[1] or origin != base_origin:
            return False
        # Plaintext only to a host the credentialed opener dials directly (``127.0.0.1.``
        # matches the origin but keeps the installed proxy, which would see the bearer).
        if origin[0] == "http" and not dials_loopback(url):
            return False
        # A normalizing proxy in front of a multi-tenant connector would resolve `..`
        # (also `%2e%2e`, `..%5c`) out of this base path with this tenant's bearer.
        if ".." in urllib.parse.unquote(candidate.path).replace("\\", "/").split("/"):
            return False
        return candidate.path.startswith(f"{base.path.rstrip('/')}/relay/media/")

    def _warn_foreign_rehost(self, url: str) -> None:
        """Say once per origin when a re-host-shaped URL gets no bearer.

        The connector mints re-hosts from its ``PUBLIC_BASE_URL``, which a deployment can
        set apart from the ``GATEWAY_RELAY_URL`` this client is built from; those downloads
        then 401 and the attachment is lost, so name both origins instead of failing quietly.
        """
        from hermes_cli.urllib_security import url_origin

        try:
            parts = urllib.parse.urlsplit(url)
            origin = url_origin(url)
            if origin == url_origin(self._base_url):
                return
        except ValueError:
            return
        if "/relay/media/" not in parts.path or origin in self._warned_foreign_rehosts:
            return
        self._warned_foreign_rehosts.add(origin)
        logger.warning(
            "relay media: %s://%s serves a /relay/media/ path but is not on the relay origin %s, "
            "so it is fetched without the gateway bearer; if it is the connector, its "
            "PUBLIC_BASE_URL must share GATEWAY_RELAY_URL's origin", parts.scheme, parts.netloc, self._base_url,
        )

    async def upload(
        self, file_path: str, *, mime: Optional[str] = None, filename: Optional[str] = None
    ) -> Optional[str]:
        """POST local file bytes to ``/relay/media``; return the reference URL or None on any failure."""
        return (await self.upload_with_error(file_path, mime=mime, filename=filename))[0]

    async def upload_with_error(
        self, file_path: str, *, mime: Optional[str] = None, filename: Optional[str] = None
    ) -> tuple[Optional[str], str]:
        """``upload`` that also says why it failed: ``(reference, "")`` or ``(None, reason)``.

        Transient failures (transport errors, ``_UPLOAD_RETRY_STATUSES``) are retried
        after ``_UPLOAD_RETRY_DELAYS_S``; a final relay answer is not.
        """
        if not self.enabled:
            return None, "relay media client has no credentials"
        path = Path(file_path)
        try:
            data = await asyncio.get_running_loop().run_in_executor(None, path.read_bytes)
        except OSError:
            logger.warning("relay media upload: cannot read %s", file_path)
            return None, "attachment file is unreadable"
        if not data or len(data) > MEDIA_MAX_BYTES:
            logger.warning(
                "relay media upload: %s size %d outside (0, %d]", file_path, len(data), MEDIA_MAX_BYTES
            )
            return None, f"attachment size {len(data)} outside (0, {MEDIA_MAX_BYTES}]"
        content_type = (
            mime or mimetypes.guess_type(filename or path.name)[0] or "application/octet-stream"
        )
        name = (filename or path.name)[:255]
        url = f"{self._base_url}/relay/media"

        def _post() -> tuple[Optional[str], str, bool]:
            """One attempt: ``(reference, failure reason, worth retrying)``."""
            if self._takes_files is not None and not self._takes_files():
                return None, "the link to the Discord holder is down", True
            bearer = self._bearer()  # minted per attempt: never retry with a token that aged during backoff
            headers = {
                "User-Agent": _MEDIA_USER_AGENT,
                "Authorization": f"Bearer {bearer}",
                "Content-Type": content_type,
                "X-Media-Filename": _filename_to_header(name),
            }
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with open_credentialed_url(req, timeout=_REQUEST_TIMEOUT_S) as resp:
                    media_id = json.loads(resp.read().decode("utf-8")).get("id")
                    if media_id:
                        return f"{self._base_url}/relay/media/{media_id}", "", False
                    return None, "connector answered without a media id", False
            except urllib.error.HTTPError as exc:
                from gateway.relay.http_diagnostics import describe_http_error, read_error_body

                # The exact bearer and secret are scrubbed even if a hop echoes them bare.
                described = describe_http_error(exc, read_error_body(exc), secrets=(bearer, self._secret or ""))
                return None, described, exc.code in _UPLOAD_RETRY_STATUSES
            except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
                return None, f"transport error: {getattr(exc, 'reason', None) or exc}", True
            except ValueError as exc:
                return None, f"unreadable connector response: {exc}", False

        loop = asyncio.get_running_loop()
        attempts = len(_UPLOAD_RETRY_DELAYS_S) + 1
        attempt, reason = 0, ""
        while attempt < attempts:
            attempt += 1
            ref, reason, retryable = await loop.run_in_executor(None, _post)
            if ref:
                if attempt > 1:
                    logger.info("relay media upload of %s succeeded on attempt %d", name, attempt)
                return ref, ""
            if not retryable or attempt == attempts:
                break
            delay = _UPLOAD_RETRY_DELAYS_S[attempt - 1]
            logger.warning(
                "relay media upload of %s failed (attempt %d/%d): %s; retrying in %.0fs",
                name, attempt, attempts, reason, delay,
            )
            await asyncio.sleep(delay)
        logger.warning("relay media upload of %s failed (attempt %d/%d): %s", name, attempt, attempts, reason)
        return None, reason

    async def download(self, url: str, *, suggested_name: Optional[str] = None) -> Optional[str]:
        """GET an attachment to a local temp file; return its path or None on any failure."""
        result = await self.download_with_name(url, suggested_name=suggested_name)
        return result[0] if result else None

    async def download_with_name(
        self, url: str, *, suggested_name: Optional[str] = None, sha256: Optional[str] = None,
        mime: Optional[str] = None,
    ) -> Optional[tuple[str, str]]:
        """GET an attachment to a local temp file; return ``(path, original_name)`` or None.

        ``original_name`` is ``suggested_name`` when given, else the response's
        ``Content-Disposition`` filename, cleaned for display; ``""`` when neither names it.
        The file is always a random ``relay_media_*`` temp name (the name only picks the
        extension), so identical names never collide.
        The bearer is presented only for connector re-host URLs; public URLs
        (e.g. a Discord CDN pass-through) are fetched without it.

        *sha256* is what a sealed link says of the file, with its *mime*: other bytes are refused, and neither the
        name nor the type is then read from the answer, which anyone on the way can have written.
        """
        return (await self._download_try(url, suggested_name, sha256, mime))[0]

    async def download_from_holder(
        self, url: str, *, suggested_name: Optional[str], sha256: str, mime: Optional[str],
        link_up: Callable[[], bool], until: float,
    ) -> Optional[tuple[str, str]]:
        """``download_with_name`` of a file a Discord holder keeps until its message is acknowledged: tried again up to
        *until* (``time.monotonic``), each try ended after ``FILE_TRY_S``. None when the holder has it no more, answered
        with other bytes, or that time is over. Raises ``ConnectionError`` once the message's link is gone (*link_up*): the
        holder gives the message again on the next one, and the file with it."""
        tries = 0
        while True:
            if (left := until - time.monotonic()) <= 0:
                logger.error("relay media: %s was not fetched in the time its message has: given up", url)
                return None
            got, again = await self._download_try(url, suggested_name, sha256, mime, within_s=min(FILE_TRY_S, left))
            if got is not None or not again:
                return got
            if not link_up():
                raise ConnectionError("the link went while a file of the message was fetched")
            wait = _FILE_AGAIN_S[min(tries, len(_FILE_AGAIN_S) - 1)]
            tries += 1
            if time.monotonic() + wait >= until:
                logger.error("relay media: %s was not fetched in %d tries: given up", url, tries)
                return None
            await asyncio.sleep(wait)

    async def _download_try(
        self, url: str, suggested_name: Optional[str], sha256: Optional[str], mime: Optional[str],
        within_s: Optional[float] = None,
    ) -> tuple[Optional[tuple[str, str]], bool]:
        """One GET, ended after *within_s* when that is given: the file, and whether another try may do better."""
        if not url:
            return None, False
        needs_auth = self.is_relay_media_url(url)
        if not needs_auth:
            self._warn_foreign_rehost(url)
        if needs_auth and not self.enabled:
            return None, False
        headers = {"User-Agent": _MEDIA_USER_AGENT}
        if needs_auth:
            headers["Authorization"] = f"Bearer {self._bearer()}"

        gone = threading.Event()

        def _get() -> tuple[Optional[tuple[str, str]], bool]:
            ends = time.monotonic() + within_s if within_s is not None else None
            if gone.is_set():
                return None, False
            try:
                # Inside the try: a malformed URL (`https://[::1/…`) raises ValueError here.
                req = urllib.request.Request(url, headers=headers)
                timeout = _REQUEST_TIMEOUT_S if within_s is None else min(_REQUEST_TIMEOUT_S, within_s)
                with open_credentialed_url(req, timeout=timeout) as resp:
                    length = resp.headers.get("Content-Length")
                    declared = int(length) if length else None
                    if declared is not None and declared > MEDIA_MAX_BYTES:
                        logger.warning("relay media download too large: %s", url)
                        return None, False
                    data = resp.read(MEDIA_MAX_BYTES + 1) if ends is None else _read_until(resp, ends, gone)
                    # A bounded read returns a short fixed-length body without raising.
                    if declared is not None and len(data) != declared:
                        logger.warning("relay media download incomplete: %s", url)
                        return None, True
                    if not data or len(data) > MEDIA_MAX_BYTES:
                        return None, False
                    if sha256 and hashlib.sha256(data).hexdigest() != sha256:
                        logger.error("relay media: what %s answered is not the file the holder named on the link: "
                                     "refused. A program between the two may have written it", url)
                        return None, False
                    # Extension matters: vision/file tools sniff by extension.
                    # Prefer suggested/content-disposition name, then mime, then .bin.
                    name = clean_attachment_filename(suggested_name) or ("" if sha256 else _content_disposition_filename(
                        resp.headers.get("Content-Disposition") or ""
                    ))
                    ext = Path(name).suffix if name else ""
                    if not ext.isascii() or not ext[1:].isalnum() or len(ext) > 16:
                        ext = ""
                    if not ext:
                        kind = (mime if sha256 else resp.headers.get("Content-Type")) or ""
                        ext = mimetypes.guess_extension(kind.split(";")[0]) or ".bin"
                    fd, tmp_path = tempfile.mkstemp(prefix="relay_media_", suffix=ext)
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                    return (tmp_path, name), False
            except urllib.error.HTTPError as exc:
                logger.warning("relay media download failed for %s: %s", url, exc)
                return None, exc.code in _UPLOAD_RETRY_STATUSES or exc.code == 401  # a bearer that aged on the way
            except (urllib.error.URLError, http.client.HTTPException, ValueError, OSError) as exc:
                logger.warning("relay media download failed for %s: %s", url, exc)
                return None, not isinstance(exc, ValueError)

        try:
            return await asyncio.get_running_loop().run_in_executor(None if within_s is None else _FILE_THREADS, _get)
        except asyncio.CancelledError:
            gone.set()  # its thread would hold up the end of the process
            raise


def _read_until(resp: Any, ends: float, gone: threading.Event) -> bytes:
    """Blocking. The body of *resp*, or a ``TimeoutError`` at *ends*, however many bytes still come, or once nobody
    waits for it (*gone*)."""
    data = bytearray()
    while len(data) <= MEDIA_MAX_BYTES:
        if gone.is_set() or time.monotonic() >= ends:
            raise TimeoutError(f"still not whole, with {len(data)} bytes read")
        chunk = resp.read1(1 << 16)
        if not chunk:
            break
        data += chunk
    return bytes(data)


def to_holder(transport: Any) -> bool:
    """Whether *transport* is the link to a Discord holder (``link_seal``)."""
    return getattr(transport, "to_holder", False) is True


async def not_taken(transport: Any, wait_s: float) -> str:
    """Why the holder of *transport* is given no file, once its link is up or *wait_s* is over; "" when it may be.
    Beside a link that is down, whoever took the holder's port would be given it: the client asks that at each try."""
    await transport.wait_platform_ready(transport._identities[0][0], wait_s)
    if transport.link_proven() and not transport.takes_files():
        return ("the Discord holder is of an older version than this gateway and does not check the files it is given: "
                "update the two together")
    return ""


def client_of(transport: Any) -> Optional[RelayMediaClient]:
    """The client for the connector of *transport*: the dial URL and the credentials of the link in use, not those of
    the settings, which may name another address by now. None when unavailable (media lanes then degrade to their
    pre-media fallbacks)."""
    try:
        from gateway.relay import relay_connection_auth, relay_url

        link = getattr(transport, "endpoint", None)
        # A link dialled with no credentials may have been given some since.
        url, gateway_id, secret = link if isinstance(link, tuple) and all(link) else (
            relay_url(), *relay_connection_auth())
        if not url:
            return None
        client = RelayMediaClient(media_base_url(url), gateway_id, secret,
                                  transport.takes_files if to_holder(transport) else None)
        return client if client.enabled else None
    except Exception:
        logger.debug("relay media client init failed", exc_info=True)
        return None


def _filename_to_header(name: str) -> str:
    """*name* as an ``X-Media-Filename`` value ``http.client`` can send: it writes latin-1 only.

    A latin-1 name keeps the bytes every deployed connector already gets; any other goes as UTF-8."""
    try:
        name.encode("latin-1")
    except UnicodeEncodeError:
        return name.encode("utf-8", "replace").decode("latin-1")
    return name


def document_name(path: str) -> str:
    """The name a document at *path* is shown under; the connector's stored copy may carry a cut one.

    Bytes that are not UTF-8 on disk are lone surrogates here, which no platform accepts."""
    return clean_attachment_filename(path).encode("utf-8", "replace").decode("utf-8")


def filename_from_header(value: Optional[str]) -> str:
    """The name in an ``X-Media-Filename`` header as aiohttp hands it over; ``""`` if none is usable.

    aiohttp reads headers as UTF-8 and leaves a latin-1 name's bytes as lone surrogates, which macOS refuses
    in a path (Errno 92). It fits a file system's 255 bytes, its extension kept: the connectors store the file by it."""
    raw = (value or "").encode("utf-8", "surrogateescape")
    try:
        name = raw.decode("utf-8")
    except UnicodeDecodeError:
        name = raw.decode("latin-1")
    stem, ext = os.path.splitext(clean_attachment_filename(name))
    if len(ext.encode()) > _MAX_EXTENSION_BYTES:
        stem, ext = stem + ext, ""
    return stem.encode()[:_MAX_FILENAME_BYTES - len(ext.encode())].decode("utf-8", "ignore") + ext


def _content_disposition_filename(header: str) -> str:
    """The filename a ``Content-Disposition`` header names, cleaned for display; ``""`` if none.

    RFC 6266: an RFC 5987 ``filename*`` (``UTF-8''r%C3%A9sum%C3%A9.pdf``) wins over the plain
    ``filename``; quoted values and escapes are handled by the stdlib MIME parser."""
    if not header:
        return ""
    msg = email.message.Message()
    try:
        msg["Content-Disposition"] = header
        params = msg.get_params(header="content-disposition") or []
    except (ValueError, TypeError, IndexError):
        return ""
    plain, extended = "", ""
    for key, value in params[1:]:
        if key.lower() != "filename":
            continue
        if isinstance(value, tuple):
            extended = extended or email.utils.collapse_rfc2231_value(value)
        else:
            plain = plain or email.utils.unquote(value)
    return clean_attachment_filename(extended or plain)


__all__ = ["MEDIA_MAX_BYTES", "RelayMediaClient", "client_of", "document_name", "file_sha256",
           "filename_from_header", "media_base_url", "not_taken", "to_holder"]
