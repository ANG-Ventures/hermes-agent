"""Carry user follow-ups across a gateway restart instead of dropping them (fork).

Incident 2026-09-23 03:59-04:31 (Apollo). An in-band restart deferred ``stop()``
for the full 1800 s after-turn cap. While ``_draining`` was set, every session
whose turn finished dequeued the user's queued follow-up and then hit::

    Discarding pending follow-up for session <key> during gateway restart

four times. The user had been told "queued for the next turn after it comes
back"; nothing carried the text across the restart, so four sessions went
silent until he re-sent by hand.

This module is the durable carrier: one JSON file per follow-up under
``<home>/gateway/restart_followups/``, written by the draining process and
loaded by the next boot and acknowledged only after adapter acceptance, which
feeds each record into the existing startup-restore inbound queue. A failed
boot or interrupted replay leaves unaccepted records on disk. Best-effort: a
spool failure is logged LOUDLY by the caller, never raised into the turn.

Writers are at-least-once; the boot read (``take_followups``) dedupes Telegram
records by message and media and replays them in message order (see
``_dedupe_and_order``).

Named limit: if every restart spool write of a parked Telegram voice/audio note
fails (disk error), the note is kept only in the history-only shutdown flush
file and is not replayed as a turn; the Telegram adapter logs a WARNING
(``PHASE=restart_voice_kept_in_flush``) naming the chat and message id. There
is no retry beyond the shutdown writers that already exist.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:  # POSIX; without it rotation falls back to the unlocked recheck
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_SPOOL_RELATIVE = ("gateway", "restart_followups")
# A follow-up older than this at boot is stale: the user has long since moved
# on (or re-sent it), and replaying it would answer a question nobody is
# waiting on. Kept, not deleted, so an operator can still inspect it.
MAX_REPLAY_AGE_S = 6 * 3600.0


def spool_dir(home: Optional[Path] = None) -> Path:
    if home is None:
        from gateway.fork_ext.unclean_restart_notice import _process_home

        home = _process_home()
    return Path(home).joinpath(*_SPOOL_RELATIVE)


# MessageEvent fields deliberately NOT carried across a restart. Everything
# else on the dataclass is persisted by ``event_fields`` and restored by
# ``event_kwargs``, so a replayed event keeps its identity (Argus r6: a plugin
# injection with allow_gateway_control=False came back as a user slash
# command; internal continuations came back user-authored; photos came back
# as caption-only text).
NOT_CARRIED_FIELDS = {
    "text": "stored as the record's top-level text",
    "source": "stored as the record's top-level source",
    "raw_message": "platform SDK object; dies with the process",
    "suppress_public_echo": "bound to an open platform interaction that dies with the process",
    "deferred_reply_text": "bound to an open platform interaction that dies with the process",
}


# SessionSource admission signals that ``SessionSource.to_dict`` deliberately
# does NOT serialise (t_43e058b7). Without them a follow-up admitted only by an
# adapter-granted flag (``{PLATFORM}_ALLOW_BOTS`` -> ``is_bot``,
# ``DISCORD_ALLOWED_ROLES`` -> ``role_authorized``, the authenticated relay ->
# ``delivered_via_upstream_relay``) is refused as "Unauthorized user" on replay.
#
# Trust model. ``to_dict`` stays wire-safe (a peer or a persisted session row
# must never be able to assert these). The restart spool instead records the
# transport's verdict in a separate ``admission`` block and binds the WHOLE
# record with an HMAC keyed by a per-home secret (``SPOOL_KEY_NAME``, 0600,
# created by the gateway itself). On load:
#   * MAC verifies  -> the admission flags are restored exactly as parked;
#     the live policy is still re-evaluated by the normal intake, so a gate
#     closed during the restart still refuses: ``is_bot`` needs a live
#     ``{PLATFORM}_ALLOW_BOTS``; on a replay (``_restart_followup_session``)
#     ``role_authorized`` needs a live role allowlist (authz_mixin);
#     ``delivered_via_upstream_relay`` is delivered only through the live
#     relay adapter (``_adapter_for_source``). Per-member role revocation during the restart is
#     NOT re-verified: that needs a Discord member fetch the replay lacks.
#   * MAC missing / wrong (hand-written, edited, copied from another home, or
#     written by a pre-fix build) -> NO trust flag is restored; only the
#     fail-closed ``profile_route_rejected`` is honoured, since it can only
#     tighten. A forged record therefore gains nothing it could not get by
#     omitting the block.
# Anyone able to read the key can already edit this home's .env/config and
# grant themselves access directly, so the key adds no new trust root.
# A replay the intake still refuses is reported as ``restart_followup_lost``
# by the runner, never silently acknowledged.
TRUST_GRANTING_ADMISSION_FIELDS = ("is_bot", "role_authorized", "delivered_via_upstream_relay")
FAIL_CLOSED_ADMISSION_FIELDS = ("profile_route_rejected",)
ADMISSION_FIELDS = TRUST_GRANTING_ADMISSION_FIELDS + FAIL_CLOSED_ADMISSION_FIELDS
SPOOL_KEY_NAME = "restart_followups.key"


def admission_fields(source: Any) -> Dict[str, bool]:
    """The SessionSource admission flags, as strict bools (``is True``)."""
    return {name: getattr(source, name, False) is True for name in ADMISSION_FIELDS}


SPOOL_KEY_MIN_BYTES = 32


def _read_spool_key(path: Path) -> Tuple[Optional[bytes], bool]:
    """``(key, present)``. A present key that is empty, torn, non-hex or
    shorter than ``SPOOL_KEY_MIN_BYTES`` is INVALID and returns ``(None,
    True)``: an empty key would let anyone forge ``HMAC(b"", body)``."""
    try:
        raw = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None, False
    except Exception:
        logger.warning("restart follow-up spool key unreadable: %s", path, exc_info=True)
        return None, True
    try:
        key = bytes.fromhex(raw)
    except ValueError:
        key = b""
    if len(key) < SPOOL_KEY_MIN_BYTES:
        logger.error(
            "PHASE=restart_followup_key_invalid path=%s: spool key is empty/short/"
            "not hex; no spooled admission flag will be trusted until it is replaced",
            path,
        )
        return None, True
    return key, True


@contextlib.contextmanager
def _key_rotation_lock(path: Path):
    """Exclusive cross-process lock for rotating an invalid spool key."""
    fd = os.open(str(path.with_name(f".{SPOOL_KEY_NAME}.lock")), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # closing the descriptor releases the flock


def _spool_key(home: Optional[Path] = None, *, create: bool) -> Optional[bytes]:
    """The per-home spool MAC key, or None (fail closed: nothing is trusted).

    Creation is atomic: the key is written + fsynced to a private temp file and
    ``os.link``-ed into place, so a reader never sees a partial key. With
    ``create=True`` a present-but-INVALID key (torn by a pre-fix build, edited)
    is replaced atomically by a fresh one; records MAC'd under it were never
    trusted anyway. With ``create=False`` (boot load) an invalid key is only
    reported and everything fails closed.
    """
    path = spool_dir(home).parent / SPOOL_KEY_NAME
    key, present = _read_spool_key(path)
    if key is not None or not create:
        return key
    tmp = path.with_name(f".{SPOOL_KEY_NAME}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(secrets.token_hex(SPOOL_KEY_MIN_BYTES))
            fh.flush()
            os.fsync(fh.fileno())
        if present:
            # Heal an invalid key, serialized and rechecked under a lock: two
            # writers that both saw the invalid key must not both rotate it,
            # or the later rotation voids records the earlier one signed.
            with _key_rotation_lock(path):
                if _read_spool_key(path)[0] is None:
                    os.replace(tmp, path)
                    logger.warning("PHASE=restart_followup_key_replaced path=%s", path)
        else:
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass  # a concurrent writer won; use theirs
    except Exception:
        logger.warning("restart follow-up spool key could not be created: %s", path, exc_info=True)
        return None
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return _read_spool_key(path)[0]


def _record_mac(key: bytes, record: Dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "mac" and not k.startswith("_")}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def restored_admission(record: Dict[str, Any]) -> Dict[str, bool]:
    """Admission flags a loaded record may apply to its rebuilt SessionSource."""
    claimed = record.get("admission")
    if not isinstance(claimed, dict):
        return {}
    if record.get("_admission_verified") is True:
        return {name: claimed.get(name) is True for name in ADMISSION_FIELDS}
    if any(claimed.get(name) is True for name in TRUST_GRANTING_ADMISSION_FIELDS):
        logger.warning(
            "PHASE=restart_followup_untrusted session=%s: admission flags are not "
            "vouched for by this home's spool key; replaying WITHOUT them",
            record.get("session_key"),
        )
    return {name: True for name in FAIL_CLOSED_ADMISSION_FIELDS if claimed.get(name) is True}


def restored_transport_profile(record: Dict[str, Any]) -> Optional[str]:
    """The receiving bot's profile a loaded record may pin on its rebuilt source.

    ``None`` for a record written before the field existed (it replays as
    before) and for one this home's spool key does not vouch for: the name
    selects which bot's allowlist admits the replay, so an unverified one is
    not honoured.
    """
    name = record.get("transport_profile")
    if not isinstance(name, str) or not name.strip():
        return None
    if record.get("_admission_verified") is not True:
        logger.warning(
            "PHASE=restart_followup_untrusted session=%s: transport_profile %r is not "
            "vouched for by this home's spool key; replaying WITHOUT it",
            record.get("session_key"),
            name,
        )
        return None
    return name.strip()


def event_fields(event: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Serialise every carried MessageEvent field.

    Returns ``(fields, None)`` or ``(None, field_name)`` naming the first field
    that cannot be stored durably; the caller must then refuse to spool the
    event (and log it) rather than replay a different event.
    """
    import dataclasses
    from datetime import datetime

    out: Dict[str, Any] = {}
    for f in dataclasses.fields(event):
        if f.name in NOT_CARRIED_FIELDS:
            continue
        value = getattr(event, f.name, None)
        if f.name == "message_type":
            value = getattr(value, "value", value)
        elif isinstance(value, datetime):
            value = value.isoformat()
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            return None, f.name
        out[f.name] = value
    return out, None


# init=False MessageEvent flags that ARE carried: set on the rebuilt event by ``restore_carried_flags``.
CARRIED_FLAGS = ("_leftover_steer", "_absorbed_person_input")


def restore_carried_flags(event: Any, fields: Any) -> None:
    """Set each ``CARRIED_FLAGS`` flag the spooled ``fields`` hold as True on the rebuilt ``event``."""
    if not isinstance(fields, dict):
        return
    for name in CARRIED_FLAGS:
        if fields.get(name) is True:
            setattr(event, name, True)


def event_kwargs(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Inverse of ``event_fields``: MessageEvent constructor kwargs."""
    import dataclasses
    from datetime import datetime

    from gateway.platforms.base import MessageEvent, MessageType

    # init=False fields (e.g. upstream's ``_gateway_accepted`` intake flag) are process-local
    # state, not constructor kwargs: passing one raises TypeError and drops the replay.
    known = {f.name for f in dataclasses.fields(MessageEvent) if f.init} - set(NOT_CARRIED_FIELDS)
    kwargs: Dict[str, Any] = {}
    for name, value in fields.items():
        if name in CARRIED_FLAGS:
            continue   # restored by restore_carried_flags after construction
        if name not in known:
            logger.warning("restart follow-up field %r is unknown to this build; dropped", name)
            continue
        if name == "message_type":
            value = MessageType(value)
        elif name == "timestamp" and isinstance(value, str):
            value = datetime.fromisoformat(value)
        kwargs[name] = value
    return kwargs


def spool_followup(
    session_key: str,
    text: str,
    source: Dict[str, Any],
    *,
    reason: str = "restart",
    home: Optional[Path] = None,
    now: Optional[float] = None,
    event: Optional[Dict[str, Any]] = None,
    admission: Optional[Dict[str, bool]] = None,
    transport_profile: Optional[str] = None,
) -> Optional[Path]:
    """Durably record ONE follow-up. Returns the file path, or None on failure.

    ``event`` is the ``event_fields`` dict of the parked MessageEvent; without
    it the record replays as a plain user text message (version 1 shape).
    ``admission`` is ``admission_fields(source)``; it is stored MAC-bound (see
    the trust model above) and only restored when the MAC verifies.
    ``transport_profile`` names the bot that RECEIVED the follow-up (multiplex
    ``bot_profile``); the runtime profile in ``source`` does not say which bot
    answers. Stored MAC-bound like ``admission`` (it picks the authorizing
    allowlist) and read back by :func:`restored_transport_profile`.
    """
    if not session_key or not isinstance(text, str):
        return None
    has_media = bool(isinstance(event, dict) and event.get("media_urls"))
    if not text.strip() and not has_media:
        return None
    if not isinstance(source, dict) or not source.get("platform") or not source.get("chat_id"):
        return None
    ts = time.time() if now is None else float(now)
    record = {
        "version": 2 if event is not None else 1,
        "session_key": session_key,
        "text": text,
        "source": source,
        "reason": reason,
        "ts": ts,
        "pid": os.getpid(),
    }
    if event is not None:
        record["event"] = event
    if isinstance(transport_profile, str) and transport_profile.strip():
        record["transport_profile"] = transport_profile.strip()
    if admission or "transport_profile" in record:
        if admission:
            record["admission"] = {k: admission.get(k) is True for k in ADMISSION_FIELDS}
        key = _spool_key(home, create=True)
        if key is not None:
            record["mac"] = _record_mac(key, record)
    try:
        directory = spool_dir(home)
        directory.mkdir(parents=True, exist_ok=True)
        # Time-ordered name so boot replays in arrival order (FIFO per chat).
        name = f"{int(ts * 1e6):020d}-{uuid.uuid4().hex[:8]}.json"
        final = directory / name
        tmp = directory / (name + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(record, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)
        return final
    except Exception:
        logger.debug("restart follow-up spool write failed", exc_info=True)
        return None


def take_followups(
    home: Optional[Path] = None, *, now: Optional[float] = None
) -> Tuple[List[Dict[str, Any]], int]:
    """Load follow-ups (oldest first) without deleting unaccepted messages.

    Returns ``(records, stale_count)``. Each record carries an internal
    ``_spool_path`` for acknowledgement after adapter acceptance. Stale /
    malformed files are left on disk (renamed ``*.stale`` / ``*.bad``).
    """
    records: List[Dict[str, Any]] = []
    stale = 0
    try:
        directory = spool_dir(home)
        files = sorted(directory.glob("*.json"))
    except Exception:
        return records, stale
    current = time.time() if now is None else float(now)
    key = _spool_key(home, create=False)
    for path in files:
        try:
            record = json.loads(path.read_text(encoding="utf-8-sig"))
            if (
                not isinstance(record, dict)
                or not record.get("session_key")
                or not isinstance(record.get("text"), str)
                or not isinstance(record.get("source"), dict)
            ):
                path.rename(path.with_suffix(".bad"))
                continue
            age = current - float(record.get("ts", 0.0))
            # A /queue item held by /stop never auto-runs (it is restored to the held store), so
            # downtime cannot make it stale (spec 2026-10-12 D22).
            if age > MAX_REPLAY_AGE_S and record.get("reason") != "queue_held":
                stale += 1
                path.rename(path.with_suffix(".stale"))
                continue
            mac = record.get("mac")
            record["_admission_verified"] = bool(
                key is not None
                and isinstance(mac, str)
                and hmac.compare_digest(mac, _record_mac(key, record))
            )
            record["_spool_path"] = str(path)
            records.append(record)
        except Exception:
            logger.debug("restart follow-up spool read failed for %s", path, exc_info=True)
    return _dedupe_and_order(records), stale


# ── boot replay: idempotent and in message order ──────────────────────────────
#
# The shutdown writers are AT-LEAST-ONCE: several shutdown paths (the runner's early queue
# sweep, the Telegram adapter teardown, the base adapter sink, the late sweep) may each write
# the same parked event, and a later event may carry an earlier one merged behind it. The
# writers do not coordinate; the boot read makes the replay exactly-once and ordered instead:
#
#   * Two records of one message (same platform, chat and ``message_id``): the LATEST write is
#     kept (merges only add to a parked event, so the latest write holds every merged follow-up),
#     the rest are acknowledged.
#   * A media entry (cached path) already in an earlier kept record of the chat is removed from
#     the later record; a record left with no text and no media is acknowledged and skipped.
#   * Per chat, records are replayed by the message's own time (Telegram's message date), then
#     message id (Telegram dates have one-second resolution), then file name.
#
# Scope: Telegram records whose event carries a ``message_id``. Every other record (other
# platforms, internal wakes, version-1 text records, ids absent) keeps its file-order position
# and is never dropped here, exactly as before. The named limit (every write failed) is in the
# module docstring.

_DEDUPED_PLATFORMS = ("telegram",)


def _replay_identity(record: Dict[str, Any]) -> Optional[Tuple[str, str, str, str]]:
    """``(platform, chat_id, message_id, lane)`` for a record boot replay may dedupe and reorder,
    else None (the record keeps main's behaviour). ``lane`` keeps /stop-held items apart."""
    event = record.get("event")
    source = record.get("source")
    if not isinstance(event, dict) or not isinstance(source, dict):
        return None
    platform = str(source.get("platform") or "")
    message_id = event.get("message_id")
    if platform not in _DEDUPED_PLATFORMS or message_id in (None, "") or not source.get("chat_id"):
        return None
    lane = "held" if record.get("reason") == "queue_held" else "turn"
    return platform, str(source["chat_id"]), str(message_id), lane


def _message_time(record: Dict[str, Any]) -> Optional[float]:
    from datetime import datetime, timezone

    value = (record.get("event") or {}).get("timestamp")
    try:
        stamp = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    if stamp is None:
        return None
    if stamp.tzinfo is None:   # a naive stamp is this host's local time
        stamp = stamp.astimezone()
    return stamp.astimezone(timezone.utc).timestamp()


def _id_order(message_id: str) -> Tuple[int, Any]:
    return (0, int(message_id)) if message_id.isdigit() else (1, message_id)


def _strip_seen_media(record: Dict[str, Any], seen: set) -> int:
    """Remove media entries already replayed by an earlier kept record of the chat; returns how
    many were removed. Parallel per-media lists are trimmed with ``media_urls``."""
    event = record["event"]
    urls = event.get("media_urls")
    if not isinstance(urls, list) or not urls:
        return 0
    keep = [i for i, url in enumerate(urls) if not (isinstance(url, str) and url in seen)]
    removed = len(urls) - len(keep)
    if removed:
        for name in ("media_urls", "media_types", "media_text_inlined"):
            values = event.get(name)
            if isinstance(values, list) and len(values) == len(urls):
                event[name] = [values[i] for i in keep]
        if not event["media_urls"] and event.get("message_type") in ("voice", "audio"):
            event["message_type"] = "text"
    seen.update(u for u in event.get("media_urls") or () if isinstance(u, str))
    return removed


def _dedupe_and_order(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    idents: Dict[int, Tuple[str, str, str, str]] = {}
    sort_keys: Dict[int, Tuple[Any, ...]] = {}
    by_chat: Dict[Tuple[str, str], List[int]] = {}
    for index, record in enumerate(records):
        ident = _replay_identity(record)
        when = _message_time(record)
        if ident is None or when is None:
            continue
        idents[id(record)] = ident
        sort_keys[id(record)] = (when, _id_order(ident[2]), Path(record["_spool_path"]).name)
        by_chat.setdefault(ident[:2], []).append(index)
    if not by_chat:
        return records
    _by_id = {id(r): r for r in records}
    ordered = list(records)
    for positions in by_chat.values():
        chat_records = sorted((records[i] for i in positions), key=lambda r: sort_keys[id(r)])
        for position, record in zip(positions, chat_records):
            ordered[position] = record
    def _write_rank(record: Dict[str, Any]) -> Tuple[Any, ...]:
        event = record.get("event") or {}
        return (float(record.get("ts", 0.0) or 0.0), len(event.get("media_urls") or ()),
                len(str(record.get("text") or "")), Path(record["_spool_path"]).name)

    keeper: Dict[Tuple[str, str, str, str], int] = {}
    for record in ordered:
        ident = idents.get(id(record))
        if ident is not None and (ident not in keeper
                                  or _write_rank(record) > _write_rank(_by_id[keeper[ident]])):
            keeper[ident] = id(record)
    out: List[Dict[str, Any]] = []
    kept: set = set()
    media_seen: Dict[Tuple[str, str], set] = {}
    for record in ordered:
        ident = idents.get(id(record))
        if ident is None:
            out.append(record)
            continue
        platform, chat_id, message_id, _lane = ident
        if ident in kept or keeper.get(ident) != id(record):
            logger.info("PHASE=restart_followup_duplicate platform=%s chat=%s message_id=%s: "
                        "a later write of the same message is kept; acknowledged", platform, chat_id, message_id)
            acknowledge_followup(record["_spool_path"])
            continue
        removed = _strip_seen_media(record, media_seen.setdefault((platform, chat_id), set()))
        if removed:
            logger.info("PHASE=restart_followup_media_deduped platform=%s chat=%s message_id=%s removed=%d: "
                        "media already replayed by an earlier record", platform, chat_id, message_id, removed)
            event = record["event"]
            if not str(record.get("text") or "").strip() and not event.get("media_urls"):
                logger.info("PHASE=restart_followup_duplicate platform=%s chat=%s message_id=%s: "
                            "nothing left after media dedupe; acknowledged", platform, chat_id, message_id)
                kept.add(ident)
                acknowledge_followup(record["_spool_path"])
                continue
        kept.add(ident)
        out.append(record)
    return out


def acknowledge_followup(path: str) -> bool:
    """Remove a spooled record only after its adapter accepted the replay."""
    try:
        Path(path).unlink()
        return True
    except OSError:
        logger.warning("restart follow-up acknowledgement failed for %s", path, exc_info=True)
        return False


def report_refused_followup(source: Any, reason: str) -> None:
    """A replayed restart follow-up refused at intake is LOST, never silent.

    Its spool file was acknowledged when the adapter accepted the replay, so this
    log line is the only remaining trace (t_43e058b7). No-op for a source that is
    not a replay (``_restart_followup_session`` is set only by the boot loader).
    """
    session = getattr(source, "_restart_followup_session", None)
    if not session:
        return
    logger.error(
        "PHASE=restart_followup_lost session=%s reason=%s platform=%s chat=%s "
        "user=%s: replayed follow-up refused at intake; it is DROPPED",
        session,
        reason,
        getattr(getattr(source, "platform", None), "value", "unknown"),
        getattr(source, "chat_id", None),
        getattr(source, "user_id", None),
    )
