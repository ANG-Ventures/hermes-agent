"""Carry user follow-ups across a gateway restart instead of dropping them (fork).

Incident 2026-09-23 03:59-04:31 (Apollo). An in-band restart deferred ``stop()``
for the full 1800 s after-turn cap. While ``_draining`` was set, every session
whose turn finished dequeued the user's queued follow-up and then hit::

    Discarding pending follow-up for session <key> during gateway restart

four times. The user had been told "queued for the next turn after it comes
back"; nothing carried the text across the restart, so four sessions went
silent until he re-sent by hand.

This module is the durable carrier: one JSON file per follow-up under
``<home>/gateway/restart_followups/``, written by the draining process, loaded
by the next boot into the existing startup-restore inbound queue and deleted
only when the follow-up is answered (``gateway.drain_notice``). A prompt that
/stop holds or /queue edit changed is here as well, from then on
(``gateway.queue_mgmt.save_queue``): a hard kill would lose both. While a process
works on one, its name says so (``mark_in_work``): a process that dies leaves it
to the next one, which offers it again. Best-effort: a spool failure is logged
LOUDLY by the caller, never raised into the turn.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Collection, Dict, List, Optional, Tuple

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
# A ``.stale`` / ``.bad`` file, and a ``.tmp`` a killed write left, is deleted after this long.
SET_ASIDE_KEEP_S = 7 * 86400.0
# Most messages ``gateway.drain_notice`` may keep without a word (``kept``): per chat, and in all.
MAX_KEPT_PER_CHAT = 32
MAX_KEPT = 500
# A follow-up handed over this often, each time by a process that then died, may be what kills it: no more.
MAX_OFFERS = 5
_IN_WORK = re.compile(r"\.work-([0-9a-f]+)-(\d+)\.json$")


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
    "arrival": "the order of one process; the next one counts anew",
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
        if not f.init and f.name not in CARRIED_FLAGS:
            continue  # process-local state ``event_kwargs`` never restores; some of it is not JSON
        value = getattr(event, f.name, None)
        if f.name == "message_type":
            value = getattr(value, "value", value)
        elif isinstance(value, datetime):
            value = value.isoformat()
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            return None, f.name
        # A copy: it is written later, and a photo that joins the event meanwhile has a file of its own.
        out[f.name] = list(value) if isinstance(value, list) else value
    if joined := getattr(event, JOINED_IDS, ()):  # not a dataclass field
        out[JOINED_IDS] = list(joined)
    return out, None


# init=False MessageEvent flags that ARE carried: set on the rebuilt event by ``restore_carried_flags``.
CARRIED_FLAGS = ("_leftover_steer", "_absorbed_person_input", "_maybe_answered")
JOINED_IDS = "merged_message_ids"  # the platform ids of all the messages it was joined from (``mark_merged``)


def restore_carried_flags(event: Any, fields: Any) -> None:
    """Set each ``CARRIED_FLAGS`` flag the spooled ``fields`` hold as True on the rebuilt ``event``, and its
    ``JOINED_IDS``."""
    if not isinstance(fields, dict):
        return
    for name in CARRIED_FLAGS:
        if fields.get(name) is True:
            setattr(event, name, True)
    if fields.get(JOINED_IDS):
        setattr(event, JOINED_IDS, tuple(fields[JOINED_IDS]))


def event_kwargs(fields: Dict[str, Any]) -> Dict[str, Any]:
    """Inverse of ``event_fields``: MessageEvent constructor kwargs."""
    import dataclasses
    from datetime import datetime

    from gateway.inbound_record import spooled_file
    from gateway.platforms.base import MessageEvent, MessageType

    # init=False fields (e.g. upstream's ``_gateway_accepted`` intake flag) are process-local
    # state, not constructor kwargs: passing one raises TypeError and drops the replay.
    known = {f.name for f in dataclasses.fields(MessageEvent) if f.init} - set(NOT_CARRIED_FIELDS)
    kwargs: Dict[str, Any] = {}
    for name, value in fields.items():
        if name in CARRIED_FLAGS or name == JOINED_IDS:
            continue   # restored by restore_carried_flags after construction
        if name not in known:
            logger.warning("restart follow-up field %r is unknown to this build; dropped", name)
            continue
        if name == "message_type":
            value = MessageType(value)
        elif name == "timestamp" and isinstance(value, str):
            value = datetime.fromisoformat(value)
        elif name == "media_urls" and isinstance(value, list):
            value = [spooled_file(path) for path in value]
        kwargs[name] = value
    if fields and "_contributions" not in fields:   # an earlier build's: it does not say whether a steer became it
        kwargs["_one_message"] = False
    return kwargs


class _Spool:
    """The folder, its key and the names of its kept files, each read once for all that one write stores: the
    messages of a backlog are only in memory until it is done."""

    def __init__(self, home: Optional[Path]) -> None:
        self.home = home

    @functools.cached_property
    def directory(self) -> Path:
        directory = spool_dir(self.home)
        directory.mkdir(parents=True, exist_ok=True)
        try:
            directory.chmod(0o700)  # message text
        except OSError as exc:  # another owner, or a mount without modes: the files are 0600 all the same
            logger.warning("restart follow-up folder keeps its mode (%s): %s", type(exc).__name__, directory)
        return directory

    @functools.cached_property
    def key(self) -> Optional[bytes]:
        return _spool_key(self.home, create=True)

    @functools.cached_property
    def names(self) -> List[str]:
        return [p.name for p in self.directory.glob("*.kept-*.json")]


def _followup_name(ts: float, chat: str = "") -> str:
    """Time-ordered, so that a boot replays in arrival order (FIFO per chat)."""
    return f"{int(ts * 1e6):020d}-{uuid.uuid4().hex[:8]}{chat}.json"


def followup_path(ts: float) -> Path:
    """Where a follow-up of that time will be, for a caller that must name the file before it is written."""
    return spool_dir() / _followup_name(ts)


def _prepare(
    spool: _Spool,
    session_key: str,
    text: str,
    source: Dict[str, Any],
    *,
    reason: str = "restart",
    now: Optional[float] = None,
    event: Any = None,
    admission: Optional[Dict[str, bool]] = None,
    transport_profile: Optional[str] = None,
    kept: bool = False,
    replaces: Collection[str] = (),
    updates: Collection[str] = (),
    path: Optional[Path] = None,
) -> Optional[Tuple[Path, Dict[str, Any]]]:
    """``(file path, record)`` for one follow-up, not written yet; None when it must not be stored.

    ``kept`` marks a message its sender is told nothing about: refused (None) over
    ``MAX_KEPT_PER_CHAT`` / ``MAX_KEPT``. ``replaces`` are the files this one takes over from,
    ``updates`` the ids of the update files (``gateway.update_files``) whose messages it holds.
    ``path``: the file's, when the caller named it ahead (``followup_path``).

    ``event`` is the ``event_fields`` dict of the parked MessageEvent, or a call that makes ``(text, event)``
    of ``text`` as they may be stored (on the writing thread); without it the record replays as a plain user
    text message (version 1 shape).
    ``admission`` is ``admission_fields(source)``; it is stored MAC-bound (see
    the trust model above) and only restored when the MAC verifies.
    ``transport_profile`` names the bot that RECEIVED the follow-up (multiplex
    ``bot_profile``); the runtime profile in ``source`` does not say which bot
    answers. Stored MAC-bound like ``admission`` (it picks the authorizing
    allowlist) and read back by :func:`restored_transport_profile`.
    """
    if not session_key or not isinstance(text, str):
        return None
    if callable(event):
        text, event = event(text)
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
    if updates:
        record["updates"] = list(updates)
    if replaces:  # a process killed before it deletes those files must not leave the message twice
        record["replaces"] = [Path(p).name.split(".")[0] for p in replaces]
    if isinstance(transport_profile, str) and transport_profile.strip():
        record["transport_profile"] = transport_profile.strip()
    if admission or "transport_profile" in record:
        if admission:
            record["admission"] = {k: admission.get(k) is True for k in ADMISSION_FIELDS}
        if spool.key is not None:
            record["mac"] = _record_mac(spool.key, record)
    try:
        chat = ""
        if kept:
            # The file name says which chat it is for, so that counting reads no file.
            chat = f".kept-{hashlib.sha256(session_key.encode('utf-8')).hexdigest()[:12]}"
            others = [n for n in spool.names if str(spool.directory / n) not in replaces]
            if len(others) >= MAX_KEPT or sum(f"{chat}." in n for n in others) >= MAX_KEPT_PER_CHAT:
                logger.warning("PHASE=restart_followup_limit session=%s kept=%d", session_key, len(others))
                return None
        name = path.name if path is not None else _followup_name(ts, chat)
        if kept:
            spool.names.append(name)
        return spool.directory / name, record
    except Exception:
        logger.debug("restart follow-up spool write failed", exc_info=True)
        return None


def _write(final: Path, content: Any) -> Optional[Path]:
    """The whole file is on disk under its name, or nothing is (None)."""
    tmp = final.with_name(final.name + ".tmp")
    try:
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:  # windows-footgun: ok
            json.dump(content, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)
        return final
    except Exception:
        logger.debug("restart follow-up spool write failed", exc_info=True)
        with contextlib.suppress(OSError):
            tmp.unlink()
        return None


def spool_followup(*args: Any, home: Optional[Path] = None, **kwargs: Any) -> Optional[Path]:
    """Durably record ONE follow-up (the arguments: ``_prepare``). Returns the file path, or None on failure."""
    prepared = _prepare(_Spool(home), *args, **kwargs)
    return _write(*prepared) if prepared is not None else None


def spool_batch(calls: List[Dict[str, Any]]) -> List[Optional[Path]]:
    """``spool_followup(**call)`` for each of ``calls``. All of them first go to disk in ONE file: a process
    killed while it writes the single ones has lost none, the next one finishes them (``_finish_batches``)."""
    spool = _Spool(None)
    prepared = [_prepare(spool, **call) for call in calls]
    ready = {final.name: record for final, record in filter(None, prepared)}
    ahead = _write(spool.directory / f"{uuid.uuid4().hex}.batch", ready) if len(ready) > 1 else None
    paths = [_write(*one) if one is not None else None for one in prepared]
    if ahead is not None:
        acknowledge_followup(str(ahead))
    return paths


def _finish_batches(directory: Path) -> None:
    """Write the single files a killed process did not get to. Its batch file goes before any of them is
    handed over, so one that is missing was never written."""
    for ahead in directory.glob("*.batch"):
        try:
            records = json.loads(ahead.read_text(encoding="utf-8-sig"))
            records = {Path(name).name: record for name, record in records.items()}
            missing = [name for name in records if not (directory / name).exists()]
            for name in missing:  # the one it was killed at
                (directory / f"{name}.tmp").unlink(missing_ok=True)
            if None not in [_write(directory / name, records[name]) for name in missing]:
                acknowledge_followup(str(ahead))
            logger.warning("PHASE=restart_followup_batch_finished count=%d of=%d", len(missing), len(records))
        except (OSError, ValueError, AttributeError, TypeError):
            logger.warning("restart follow-up batch %s not readable", ahead.name, exc_info=True)
            set_aside(ahead, ".batch.bad")


def mark_in_work(path: str, boot: str) -> str:
    """Rename a record this process (``boot``) hands over, counting the times that was done. Returns the
    new path. A later process that finds it knows that it was taken, and that nobody finished it."""
    old = Path(path)
    taken = _IN_WORK.search(old.name)
    if taken is not None and taken[1] == boot:
        return path
    stem, times = (old.name[:taken.start()], int(taken[2])) if taken else (old.name[:-len(".json")], 0)
    new = old.with_name(f"{stem}.work-{boot}-{times + 1}.json")
    os.replace(old, new)
    return str(new)


def set_aside(path: Any, suffix: str) -> None:
    """Take a record out of the replay but leave it for an operator, for ``SET_ASIDE_KEEP_S``."""
    aside = Path(path).with_suffix(suffix)
    os.replace(path, aside)
    os.utime(aside)  # kept from now, not from when it was written


def delete_old_set_aside(home: Optional[Path] = None, *, now: Optional[float] = None) -> int:
    """Delete the files past ``SET_ASIDE_KEEP_S`` that no replay will read, of messages stored without a word
    (``kept``): every other one stays for an operator, as before. Returns how many."""
    limit = (time.time() if now is None else float(now)) - SET_ASIDE_KEEP_S
    deleted = 0
    for pattern in ("*.kept-*.stale", "*.kept-*.bad", "*.kept-*.tmp", "*.batch.bad", "*.batch.tmp"):
        for path in spool_dir(home).glob(pattern):
            with contextlib.suppress(OSError):
                if path.stat().st_mtime < limit:
                    path.unlink()
                    deleted += 1
    return deleted


def take_followups(
    home: Optional[Path] = None, *, now: Optional[float] = None,
    missed: Optional[Callable[[Dict[str, Any]], bool]] = None, skip: Collection[str] = (),
    only: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Load follow-ups (oldest first) without deleting unaccepted messages.

    Returns ``(records, stale_count)``. Each record carries an internal
    ``_spool_path`` for its later deletion, and ``_offered``: how often a process
    that died took it. Stale / malformed files are left on disk (renamed ``*.stale`` /
    ``*.bad``) for a week. ``skip``: files the caller already holds.
    ``only(record)`` False leaves that file as it is.

    ``missed(record)`` True returns a stale record (or one over ``MAX_OFFERS``) as well, marked ``_missed``: the
    caller tells its sender, then sets it aside.
    """
    records: List[Dict[str, Any]] = []
    stale = 0
    try:
        directory = spool_dir(home)
        delete_old_set_aside(home, now=now)
        _finish_batches(directory)
        files = sorted(p for p in directory.glob("*.json") if str(p) not in skip)
    except Exception:
        return records, stale
    current = time.time() if now is None else float(now)
    key = _spool_key(home, create=False)
    for path in files:
        try:
            try:
                record = json.loads(path.read_text(encoding="utf-8-sig"))
            except ValueError:
                if ".kept-" not in path.name:
                    raise
                record = None
            if (
                not isinstance(record, dict)
                or not record.get("session_key")
                or not isinstance(record.get("text"), str)
                or not isinstance(record.get("source"), dict)
            ):
                set_aside(path, ".bad")
                continue
            if only is not None and not only(record):
                continue
            # ``ts`` is its place in the queue. One that /queue stored is as old as its file: a prompt that waited
            # for hours behind a /stop or a long turn is not stale the moment it is released.
            age = current - (path.stat().st_mtime if record.get("reason") == "queue_edited" else float(record.get("ts", 0.0)))
            # A /queue item held by /stop never auto-runs (it is restored to the held store), so
            # downtime cannot make it stale (spec 2026-10-12 D22).
            taken = _IN_WORK.search(path.name)
            record["_offered"] = int(taken[2]) if taken else 0
            if (age > MAX_REPLAY_AGE_S and record.get("reason") != "queue_held") or record["_offered"] >= MAX_OFFERS:
                stale += 1
                record["_missed"] = True
            mac = record.get("mac")
            record["_admission_verified"] = bool(
                key is not None
                and isinstance(mac, str)
                and hmac.compare_digest(mac, _record_mac(key, record))
            )
            record["_spool_path"] = str(path)
            if "_missed" in record and (
                missed is None or age > SET_ASIDE_KEEP_S or not missed(record)
            ):
                set_aside(path, ".stale")
                continue
            records.append(record)
        except Exception:
            logger.debug("restart follow-up spool read failed for %s", path, exc_info=True)
    return records, stale


def acknowledge_followup(path: str) -> bool:
    """Remove a spooled record only once it is answered, or stored elsewhere."""
    try:
        Path(path).unlink()
        return True
    except OSError:
        logger.warning("restart follow-up acknowledgement failed for %s", path, exc_info=True)
        return False


def report_refused_followup(source: Any, reason: str) -> None:
    """A replayed restart follow-up refused at intake is LOST, never silent.

    Its spool file is deleted once the chat is idle again, so this log line is the
    only remaining trace (t_43e058b7). No-op for a source that is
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
