"""Signed receipts of the owner's own messages: one proof that a message is his, for every gate that waits on his word.

A gate (hermes-home ``fleet/restart-approval.py``) must know that he wrote a message, when, and that he did not take it
back. Each platform adapter reads that from the platform's raw event, in the one place where all its input passes
(``OwnerIntakeMixin.read_receipts``), ahead of any handler, merge or queue. Nothing an agent can post reaches that
place as him: message text, transcripts, injected turns and wakes never pass it.

One JSON line per event is appended to ``ledger.jsonl`` of this account's state folder::

    {"body": "<the receipt as JSON text>", "sig": "<base64 SSHSIG of exactly that text>"}

``event`` is ``message``, ``edited`` or ``retracted``. The words are not kept, only their SHA-256. The signature is what
``ssh-keygen -Y sign -n hermes-owner-receipt`` makes, so a reader needs only ``ssh-keygen -Y verify`` and this host's
public key.

Off until the host has a key: ``KEY`` (an unencrypted ed25519 OpenSSH key) and ``KEY.pub``, whose comment is the name the
gates know this host by. It lies in /etc so that a process of the gateway's account cannot replace it; such a process
can read it, as the gateway must. No environment variable names the key or the ledger. The owner's ids are
``gateway.owner_receipts.owner_ids`` of the root config, or ``gateway.owner_reach.owner_ids`` when that is empty. They only
choose what is written: a gate compares the sender with ids of its own.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import hashlib
import json
import logging
import os
import struct
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, NamedTuple, Optional

logger = logging.getLogger(__name__)

KEY = Path("/etc/hermes-owner-receipts/signing.key")
NAMESPACE = b"hermes-owner-receipt"
REMEMBER_S = 48 * 3600  # an edit or a deletion is matched to messages this old; no gate takes one older than a day
TAIL_BYTES = 4_000_000


def ledger_path() -> Path:
    """In the home the password database gives this account, whatever ``$HOME`` says."""
    import pwd  # health: allow PLC0415 -- not on Windows, where no key and so no ledger exists
    return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/hermes-owner-receipts/ledger.jsonl"  # windows-footgun: ok -- see the import


def receipt(chat_id: Any, message_id: Any, *, event: str = "message", sender_id: Any = None, sent_at: Any = None,
            kind: str = "text", forwarded: bool = False, edited: bool = False, text: Optional[str] = None,
            dm: Optional[bool] = None) -> dict:
    """What an adapter read from one raw event. ``retracted`` needs no more than the two ids. ``dm``: the platform's
    event says that the chat is (or is not) a direct message; None when the adapter does not know."""
    return {"event": event, "chat_id": str(chat_id), "message_id": str(message_id),
            "sender_id": None if sender_id is None else str(sender_id), "sent_at": sent_at, "kind": kind,
            "forwarded": bool(forwarded), "edited": bool(edited or event == "edited"), "dm": dm,
            "text_sha256": None if text is None else hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()}


class Desk(NamedTuple):
    """What an adapter's reader gets beside the raw event."""
    ids: frozenset[str]  # his user ids on the platform
    knows: Callable[[Any, Any], bool]  # (chat id, message id): that message has a receipt
    receipt: Callable[..., dict] = receipt


def _string(value: bytes) -> bytes:
    return struct.pack(">I", len(value)) + value


class Signer:
    """The host's key. ``sign`` gives the SSHSIG blob (OpenSSH PROTOCOL.sshsig), base64, without the armor lines."""

    def __init__(self, key: Path) -> None:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_ssh_private_key
        private = load_ssh_private_key(key.read_bytes(), password=None)
        if not isinstance(private, Ed25519PrivateKey):
            raise ValueError("the key is not ed25519")
        kind, blob, self.host = key.with_name(key.name + ".pub").read_text(encoding="utf-8-sig").split()
        self._private, self._public = private, base64.b64decode(blob)
        if kind != "ssh-ed25519" or not self._public.endswith(private.public_key().public_bytes_raw()):
            raise ValueError("the .pub file is not this key's")

    def sign(self, message: bytes) -> str:
        head = _string(NAMESPACE) + _string(b"") + _string(b"sha512")
        signature = self._private.sign(b"SSHSIG" + head + _string(hashlib.sha512(message).digest()))
        blob = (b"SSHSIG" + struct.pack(">I", 1) + _string(self._public) + head
                + _string(_string(b"ssh-ed25519") + _string(signature)))
        return base64.b64encode(blob).decode("ascii")


class OwnerReceipts:
    def __init__(self, signer: Signer, ledger: Path, profile: str, owner_ids: dict[str, frozenset[str]]) -> None:
        self.signer, self.ledger, self.profile, self.owner_ids = signer, ledger, profile, owner_ids
        self._seen: dict[tuple[str, str, str, str, str], float] = {}  # what was signed, so a repeated sync signs nothing twice
        self._unwritten: list[bytes] = []  # lines the disk refused so far; only the disk thread touches it
        self._disk = ThreadPoolExecutor(max_workers=1, thread_name_prefix="owner-receipts")  # in order, off the loop
        ledger.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._recall()

    def _recall(self) -> None:
        """Remember what this host signed before the restart. Only a line with this key's own signature counts: any other
        could pass for a deletion that is still to come, and that one would then not be signed."""
        try:
            with self.ledger.open("rb") as fh:
                fh.seek(max(0, fh.seek(0, os.SEEK_END) - TAIL_BYTES))
                lines = fh.read().splitlines()
        except FileNotFoundError:
            return
        for line in lines:
            with contextlib.suppress(ValueError, KeyError, TypeError):  # the first line can be cut, the last one torn
                outer = json.loads(line)
                row = json.loads(outer["body"])
                # a gate appends the lines it fetched from other hosts to the same file
                if (row["host"] == self.signer.host and time.time() - float(row["at"]) < REMEMBER_S
                        and self.signer.sign(outer["body"].encode()) == outer["sig"]):  # ed25519: one text, one signature
                    self._remember(row, float(row["at"]))

    def _remember(self, row: dict, at: float) -> bool:
        """False: this exact event was signed before. So is a second edit back to the same words: one edit is enough, as it
        voids the message for every gate."""
        key = (row["platform"], row["profile"], row["chat_id"], row["message_id"], f"{row['event']}:{row['text_sha256']}")
        if key in self._seen:
            return False
        for old in [k for k, seen in self._seen.items() if at - seen > REMEMBER_S]:
            del self._seen[old]
        self._seen[key] = at
        return True

    def knows(self, platform: str, profile: str, chat_id: Any, message_id: Any) -> bool:
        """A receipt for that message exists: a deletion names no author, so it is matched to it. By profile, as Telegram
        counts message ids per bot and his chat id is the same with each."""
        want = (platform, profile, str(chat_id), str(message_id))
        return any(k[:4] == want for k in self._seen)

    def add(self, platform: str, profile: str, row: dict) -> None:
        now = time.time()
        row = {"v": 1, "host": self.signer.host, "profile": profile, "platform": platform, **row, "at": now}
        if self._remember(row, now):
            body = json.dumps(row, sort_keys=True)
            line = json.dumps({"body": body, "sig": self.signer.sign(body.encode())}) + "\n"
            self._disk.submit(self._append, line.encode())
        else:
            self._disk.submit(self._append)

    def _append(self, *lines: bytes) -> None:
        """Write *lines* and all that failed before. The gateways of this host and its gate share the file: each holds the
        lock while it writes, and first ends a line that a failed write left torn."""
        self._unwritten += lines
        if not self._unwritten:
            return
        import fcntl  # health: allow PLC0415 -- not on Windows, where no key and so no ledger exists
        try:
            fd = os.open(self.ledger, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)  # windows-footgun: ok -- see the import
                size = os.fstat(fd).st_size
                torn = size > 0 and os.pread(fd, 1, size - 1) != b"\n"  # windows-footgun: ok -- see the import
                while self._unwritten:
                    data = b"\n" * torn + self._unwritten[0]
                    if (written := os.write(fd, data)) != len(data):
                        raise OSError(f"{written} of {len(data)} bytes written")
                    del self._unwritten[0]
                    torn = False
            finally:
                os.close(fd)
        except OSError:
            logger.exception("owner receipts: %d not written, tried again with the next; until then a gate does not find them",
                             len(self._unwritten))

    def flush(self) -> None:
        """Wait until every receipt so far is on disk."""
        self._disk.submit(lambda: None).result()


# ── the gateway's side ──────────────────────────────────────────────────────────────────────────

_active: Optional[OwnerReceipts] = None
_failed: set[str] = set()


def read(adapter: Any, reader: Callable[..., Iterable[dict]], raw: Any) -> None:
    """Sign what ``reader(raw, desk)`` finds in one raw event of ``adapter``. Never raises: a failure costs a
    receipt, never the message."""
    book, platform = _active, adapter.platform.value
    if book is None or not (ids := book.owner_ids.get(platform)):
        return
    try:
        profile = getattr(adapter, "_hermes_profile_name", None) or book.profile
        for row in reader(raw, Desk(ids, functools.partial(book.knows, platform, profile))):
            book.add(platform, profile, row)
    except Exception as exc:  # health: allow BLE001 -- must never reach the intake path; no traceback, it can quote the text
        if platform not in _failed:
            _failed.add(platform)
            logger.error("owner receipts: a %s event could not be read (%s; logged once)", platform, type(exc).__name__)


def configured_owner_ids() -> dict[str, frozenset[str]]:
    from gateway import owner_reach
    from hermes_cli.config import read_host_root_config
    section = (read_host_root_config().get("gateway") or {}).get("owner_receipts") or {}
    return owner_reach.ids_by_platform(section.get("owner_ids")) or owner_reach.configured_owner_ids()


def _create(profile: str) -> Optional[OwnerReceipts]:
    if not KEY.exists() or not (ids := configured_owner_ids()):
        return None
    return OwnerReceipts(Signer(KEY), ledger_path(), profile, ids)


async def listen(profile: str) -> None:
    """Before the first adapter connects. ``profile`` owns the adapters that name none of their own: with several profiles
    in one gateway that is ``default``, whichever of them launched it. A host without a key signs nothing; one whose key is
    unusable says so."""
    global _active
    try:
        _active = await asyncio.to_thread(_create, profile)
    except Exception:  # health: allow BLE001 -- a bad key or config must not stop the gateway; the traceback is logged
        _active = None
        logger.exception("owner receipts: off, the key or its settings could not be read; gates will not find his messages")
        return
    if _active is not None:
        logger.info("owner receipts: on as host %s (%s)", _active.signer.host, ", ".join(sorted(_active.owner_ids)))
