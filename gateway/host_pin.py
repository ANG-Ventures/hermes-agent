"""The host pin: which computer a conversation must run on (FAB-X2; spec v2.1 4.13, spec v1 5.8).

Three levels, session beats chat beats profile:

- session: ``host_pin`` in the session entry's persisted ``metadata`` (``/host <name>``). It ends with the session.
- chat: ``gateway/chat_host_pins.py`` (``/host <name> --chat``). It survives resets.
- profile: ``placement.sessions.host`` in the profile's config (the operator's).

An explicit clear (``/host clear``) is a level's own answer, "no pin": it stops the lower levels from applying.

The pin travels in the allocator request as ``pin`` (card FAB-X1 honours it) and as ``candidates: [<pin>]``, the
field the allocator already honours, so no allocator is ever asked for another host. A pinned computer that is down
or full makes the start wait ``PIN_WAIT_S`` and then fail with :func:`failure_line`. It never runs elsewhere
(owner ruling, Discord 1585232323077607447). Capability comes before the pin (spec v1 5.3): a caller whose turn is
bound to a computer by capability sends no pin.

Off position: ``placement.sessions`` is ``local`` (the default). :func:`place` then returns None and calls nothing.
Nothing in the turn path calls this module yet; the session placement cards do.
"""
from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import stat
import time
import uuid
from collections.abc import Collection, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Mapping, NamedTuple, Optional

from gateway.chat_host_pins import ChatHostPins, clean_host
from gateway.run_exit_backstop import exit_after_transcripts
from hermes_cli.config_effective import load_user_config_effective
from persistence import ProfileScope
from hermes_constants import get_hermes_home

logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:     # Windows: no chat is placed from a gateway there
    fcntl = None  # type: ignore[assignment]

LOCAL, FABRIC = "local", "fabric"
SESSION, CHAT, PROFILE = "session", "chat", "profile"
#: Key in ``SessionEntry.metadata``. A host name is a pin; ``CLEARED`` is an explicit clear; absent or None is unset.
META_KEY = "host_pin"
CLEARED = ""
#: Owner ruling: a pinned computer that is down or full is waited for this long, then the message fails.
PIN_WAIT_S = 600.0
_RETRY_FIRST_S, _RETRY_MAX_S = 2.0, 15.0
#: In the profile home: session id -> the computer it was placed on, or "" once a turn of it ran in the gateway
#: after that (``fabric.session.stub``). Not capped: one short entry per session that was ever placed.
PLACED_FILE = "fabric-placed.json"
#: In ``PLACED_FILE``, and what ``SessionHosts.where`` answers: placed once, left its computer, on none since.
LEFT = "(left)"
#: In ``PLACED_FILE``: pinned before its first message, and no turn of it ran anywhere since.
FRESH = "(new)"


#: In the profile home: an empty file per session (named by the id's SHA-256) into whose gateway transcript
#: something other than a turn wrote a message (``gateway.mirror``: a cron delivery, ``send_message``, a webhook).
#: Such a message is history that no pool computer and no copy has: the chat is not ``FRESH`` any more.
MIRRORED_DIR = "fabric-mirrored"


#: ``PLACED_FILE`` as it was found when it could not be read: moved aside, and the placed file starts empty.
PLACED_DAMAGED = PLACED_FILE + ".damaged"
#: In the profile home: a file per session (named as its marker) with one line per message that was written into
#: the gateway's transcript while the chat was on a pool computer: the entry's own id, a tab, and that computer's
#: name ("" when it is not known). The computer never sees such a message, so the chat's next reply says so. A
#: line leaves the file in one way: acknowledged by its id (``said_unseen``; the ledger of ``fabric.session.stub``).
UNSEEN_DIR = "fabric-unseen"
#: In the profile home: an empty file per message that was written while ``MIRROR_LOCK`` was busy, so that nobody has
#: looked yet whether it is owed a line in ``UNSEEN_DIR``. ``look_late`` looks and removes it.
LOOKS_DIR = "fabric-looks"
#: The lock of a placed profile's home between a message written into a transcript outside a turn (any process)
#: and the gateway's last look before it sends a turn to a pool computer.
MIRROR_LOCK = "fabric-mirror.lock"
#: How long a turn or `/new` waits for ``MIRROR_LOCK`` to make the looks that are due. After it they stay due.
LOOK_WAIT_S = 2.0
_LOCK_RETRY_S = 0.05


class MarkersUnreadable(OSError):
    """Whether a message that is no turn's was written into a session's transcript cannot be told: the marker or
    its folder is there and cannot be read as one. Never read as "no such message"."""


def _is_absent(path: Path) -> bool:
    """Nothing is at *path*, and that was read: any other failure to look raises ``OSError``."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    return False


def placed_once(home: Path) -> bool:
    """Whether this profile ever placed a chat: its placed file, or that file moved aside as unreadable. False
    only when both were looked for and are not there: a look that fails raises ``OSError``, and is never read as
    "never placed" (a pool computer may be in a turn of the chat)."""
    return not (_is_absent(home / PLACED_FILE) and _is_absent(home / PLACED_DAMAGED))


@contextmanager
def mirror_lock(home: Path, wait_s: Optional[float] = None) -> Iterator[None]:
    """Held by one process at a time for *home*: around the marker and the message of a delivery, and around the
    gateway's last look for a marker and its note of the computer a turn is sent to. With it one of the two is
    first: the look finds the marker, or the delivery finds the computer. Raises ``OSError`` when the lock cannot
    be taken. On a thread that runs an event loop it is taken at once or not at all (``BlockingIOError``): a wait
    there would stop every chat of the gateway. Elsewhere it is waited for, for *wait_s* at most when that is given
    (then ``BlockingIOError``): the holder can work for any chat of the home."""
    if fcntl is None:
        yield
        return
    try:
        asyncio.get_running_loop()
        wait_s = 0.0
    except RuntimeError:
        pass
    with open(home / MIRROR_LOCK, "a+b") as held:
        _lock(held, wait_s)
        yield


def _lock(held: Any, wait_s: Optional[float]) -> None:
    assert fcntl is not None
    if wait_s is None:
        fcntl.flock(held, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                raise BlockingIOError(errno.EAGAIN, f"another writer holds {MIRROR_LOCK}, waited {wait_s:g} s") from None
        time.sleep(min(_LOCK_RETRY_S, left))


def _unseen_file(home: Path, session_id: str) -> Path:
    return home / UNSEEN_DIR / hashlib.sha256(session_id.encode()).hexdigest()


def old_entry_id(session_id: str, place: int, what: str) -> str:
    """The id of an owed line that was written before lines had ids: the same at every read."""
    return "old-" + hashlib.sha256(f"{session_id}\n{place}\n{what}".encode()).hexdigest()[:28]


def note_unseen(home: Path, session_id: str, host: str) -> None:
    """Under ``mirror_lock``: a message is written into the gateway's transcript of *session_id* while the chat is
    on *host* ("" for a pool computer that is not known). Raises ``OSError`` when it cannot be noted."""
    path = _unseen_file(home, session_id)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with open(path, "a", encoding="utf-8") as held:
        held.write(f"{uuid.uuid4().hex}\t{host}\n")


def unseen(home: Path, session_id: str) -> list[tuple[str, str]]:
    """(entry id, computer) of each message ``note_unseen`` noted for the session and no delivered message has
    said, oldest first. Raises ``OSError`` when that cannot be read (nothing there is []). A line with no id
    (written before lines had one: the computer's name alone) gets ``old_entry_id``."""
    try:
        lines = _unseen_file(home, session_id).read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return []
    return [(entry, host) if tab else (old_entry_id(session_id, place, line), line)
            for place, line in enumerate(lines) for entry, tab, host in (line.partition("\t"),)]


def said_unseen(home: Path, session_id: str, ids: Collection[str]) -> None:
    """Acknowledged: a message that said the entries *ids* of ``unseen`` was delivered, and they are owed no
    more. One noted since stays; ids that are not there are none, so twice is as once."""
    with mirror_lock(home):
        held = unseen(home, session_id)
        left = [(entry, host) for entry, host in held if entry not in ids]
        path = _unseen_file(home, session_id)
        if left == held:
            return
        if left:
            fresh = path.with_name(path.name + ".new")
            fresh.write_text("".join(f"{entry}\t{host}\n" for entry, host in left), encoding="utf-8")
            os.replace(fresh, path)
        else:
            path.unlink(missing_ok=True)


def _mirrored_file(home: Path, session_id: str) -> Path:
    return home / MIRRORED_DIR / hashlib.sha256(session_id.encode()).hexdigest()


def note_mirrored(home: Path, session_id: str) -> None:
    """Before a message that is no turn's is written into the gateway's transcript of *session_id*; raises
    ``OSError`` when the marker cannot be written, and the caller then does not write the message. Nothing for a
    profile that never placed a chat. A file of its own per session: the writer may be another process than the
    gateway (cron, the CLI), and the placed file has one writer."""
    # Only "neither file is there" skips the marker: a placed file that cannot be looked at is not "never placed".
    if placed_once(home):
        marker = _mirrored_file(home, session_id)
        marker.parent.mkdir(mode=0o700, exist_ok=True)
        marker.touch()


class Outside:
    """What ``writing_outside_a_turn`` found. ``unseen_on``: the pool computer the chat is on, which never sees
    the message ("" for one that cannot be named); None when the chat is the gateway's and the message is its
    history."""
    unseen_on: Optional[str] = None


@contextmanager
def writing_outside_a_turn(home: Path, session_id: str) -> Iterator[Outside]:
    """Around one message that something other than a turn writes into the gateway's transcript of *session_id*
    (``gateway.mirror``, `/merge`, the messages a restart recovers); ``Outside.unseen_on`` is final after it.

    In a profile that placed a chat, under ``mirror_lock``: the marker first (``note_mirrored``), then, for a chat
    on a pool computer, ``note_unseen``, then the caller's write. ``OSError`` before the write when one of them
    cannot be written. In a profile that never placed a chat nothing is written before the caller's write, and the
    look is made again after it: a first placement that began meanwhile either saw the message in the transcript
    (``SessionHosts`` counts its rows again before it sends a turn) or is found here."""
    found = Outside()
    if placed_once(home):
        with mirror_lock(home):
            _note_outside(home, session_id, found)
            yield found
        return
    yield found
    if placed_once(home):
        with mirror_lock(home):
            _note_outside(home, session_id, found)


def home_of(persistence: Any) -> Path:
    """The profile home *persistence*, a store's handle, is of: where the hand-over's files of its sessions are.
    A handle that names no profile is of the current home."""
    scope = getattr(persistence, "scope", None)
    return Path(scope.profile_dir) if isinstance(scope, ProfileScope) else get_hermes_home()


def switched_on(home: Path) -> bool:
    """Whether ``placement.sessions`` is ``fabric`` in the config of the profile *home* is of. A config that
    cannot be read is off. The writers that ask (an observed message, `/merge`, a message a restart recovers,
    `/new`) do, when it is off, exactly what they did before a chat could be placed."""
    try:
        return sessions_mode(load_user_config_effective(Path(home) / "config.yaml")) == FABRIC
    except Exception:   # health: allow BLE001 -- whatever the read raised: off, and the caller writes as before
        logger.debug("host pin: the config of %s could not be read; placement counts as off", home, exc_info=True)
        return False


def append_outside_a_turn(persistence: Any, session_id: str, message: Any) -> Outside:
    """Append *message*, which no turn wrote (a `/merge` fold, a message a restart recovers), to *persistence*'s
    transcript of *session_id*. Off (``switched_on`` of the home that store is of): the append and nothing else.
    On: inside ``writing_outside_a_turn`` of that home, its profile's, whichever profile is bound here (a handle
    that names no profile is of the current home). Raises only when the message was not written: once it is, a
    note that fails is logged, and the caller must not take the write for one that did not happen. Blocking."""
    try:
        home = home_of(persistence)
        on = switched_on(home)
    except Exception:   # health: allow BLE001 -- the home cannot be told: the write goes on as before
        on = False
    if not on:
        persistence.messages.append(session_id, message)
        return Outside()
    found, wrote = Outside(), False
    try:
        with writing_outside_a_turn(home, session_id) as found:
            persistence.messages.append(session_id, message)
            wrote = True
    except OSError:
        if not wrote:
            raise
        logger.exception("fabric: a message of session %s is written; what the chat is owed of it was not noted",
                         session_id)
    return found


_late_notes: Optional[ThreadPoolExecutor] = None    # one thread, made at the first late note


def note_look(home: Path, session_id: str) -> bool:
    """Before a message that is no turn's is written without ``mirror_lock``: a look for the chat's computer is
    due. On the disk, because the gateway can be killed before the look is made (model ``look-dies-with-gateway``).
    A file of its own per message, so that it needs no lock. False when it cannot be written: the message, which
    its adapter has accepted, is written all the same, and its look is in memory only (``note_when_free``)."""
    look = home / LOOKS_DIR / f"{_unseen_file(home, session_id).name}.{uuid.uuid4().hex}"
    try:
        look.parent.mkdir(mode=0o700, exist_ok=True)
        look.touch()
    except OSError:
        logger.exception("fabric: that a look is due for session %s is not on the disk", session_id)
        return False
    return True


def _looks_due(home: Path, session_id: str) -> list[Path]:
    try:
        held = list((home / LOOKS_DIR).iterdir())
    except FileNotFoundError:
        return []
    return [look for look in held if look.name.startswith(_unseen_file(home, session_id).name)]


def unlooked(home: Path, session_id: str) -> list[str]:
    """Per look that is due for *session_id*, the pool computer the chat is on, which lacks that message; none for a
    chat that is the gateway's. For `/new` when ``look_late`` found the lock busy: no reply of the conversation
    follows that could say the line, so it is said from what is on the disk. A read without the lock: nothing is
    written, and the looks stay due. Raises ``OSError``."""
    looks = _looks_due(home, session_id)
    host = placed_on(home, session_id) if looks else None
    return [] if host is None else [host] * len(looks)


def look_late(home: Path, session_id: str, wait_s: Optional[float] = None) -> None:
    """Make every look that is due for *session_id* (``note_look``). Whoever comes first makes it: the thread of
    ``note_when_free``, or the chat's next turn or `/new`, also after a restart. The line is written before
    the look is removed: a gateway that dies between the two says it twice, not never. Blocking; takes
    ``mirror_lock`` only when a look is due, for which it waits *wait_s* at most. Raises ``OSError``, and what was
    not looked at stays due."""
    if not _looks_due(home, session_id):
        return
    with mirror_lock(home, wait_s):
        for look in _looks_due(home, session_id):      # again: the other one may have made them while this one waited
            _note_outside(home, session_id, Outside())
            look.unlink()


def note_when_free(home: Path, session_id: str, noted: bool) -> None:
    """A message that is no turn's was written into the gateway's transcript of *session_id* on a thread that may
    not wait for ``mirror_lock`` (the event loop), and the lock was held: the look for it is made on a
    thread that waits (*noted*: ``note_look``'s answer). That thread writes no message and starts nothing; a gateway that stops waits for it as
    for its transcript writes (``run_exit_backstop.exit_after_transcripts``)."""
    global _late_notes

    def note() -> None:
        try:
            if noted:
                look_late(home, session_id)
                return
            with mirror_lock(home):
                _note_outside(home, session_id, Outside())
        except Exception:   # health: allow BLE001 -- a thread of its own: nobody else hears of it
            logger.exception("fabric: what session %s is owed of an observed message was not noted", session_id)
    if _late_notes is None:
        _late_notes = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fabric-observed")
    exit_after_transcripts([_late_notes.submit(note)])


def _note_outside(home: Path, session_id: str, found: Outside) -> None:
    note_mirrored(home, session_id)
    found.unseen_on = _on_pool_computer(home, session_id)
    if found.unseen_on is not None:
        note_unseen(home, session_id, found.unseen_on)


def _on_pool_computer(home: Path, session_id: str) -> Optional[str]:
    """The computer the placed file names for the session; "" for one that left its computer (the next one pulls
    the copy, which lacks what the gateway holds) and for a placed file that is gone or cannot be read as notes;
    None for a chat that is the gateway's. Under ``mirror_lock``. ``OSError`` for a file that cannot be opened."""
    try:
        noted = json.loads((home / PLACED_FILE).read_text(encoding="utf-8-sig"))
    except (FileNotFoundError, ValueError):     # moved aside as damaged: where the chat is cannot be told
        return ""
    place = noted.get(session_id) if isinstance(noted, dict) else LEFT
    if place in (None, "", FRESH):      # never placed, ran here since, or pinned before its first message
        return None
    return "" if place == LEFT else str(place)


def placed_on(home: Path, session_id: str) -> Optional[str]:
    """The pool computer the session is on ("" for one that cannot be named); None when it is the gateway's.
    Raises ``OSError`` when that cannot be read. A look only: a writer asks again in ``writing_outside_a_turn``."""
    return _on_pool_computer(home, session_id) if placed_once(home) else None


def pinned_to(home: Path, store, session_key: str) -> Optional[str]:
    """The pool computer the conversation's next message goes to by its pin, or None. Raises ``ValueError`` for a
    pin that cannot be read. Blocking."""
    config = load_user_config_effective(home / "config.yaml")
    return resolve(store, session_key, config).host if sessions_mode(config) == FABRIC else None


def was_mirrored(home: Path, session_id: str) -> bool:
    """Whether a message that is no turn's may be in the gateway's transcript of *session_id*: its marker is
    there. The marker is written first, and a message is not written without it (``gateway.mirror``). False
    only when the marker was looked for and is not there (no markers folder at all, or a folder that can be
    listed and holds none for the session); anything else raises :class:`MarkersUnreadable`."""
    markers, marker = home / MIRRORED_DIR, _mirrored_file(home, session_id)
    try:
        if _is_absent(markers):
            return False
        with os.scandir(markers):       # a file, a broken link or a folder this process may not list: raises
            pass
        if _is_absent(marker):
            return False
        is_marker = stat.S_ISREG(os.lstat(marker).st_mode)
    except OSError as error:
        raise MarkersUnreadable(f"{markers} cannot be read: {error}") from error
    if not is_marker:
        raise MarkersUnreadable(f"{marker} is not a marker file")
    return True


class Pin(NamedTuple):
    host: Optional[str]          # the computer the conversation must run on, or None
    level: Optional[str] = None  # the level that answered: session, chat, profile; None when no level did
    cleared: bool = False        # that level answered with an explicit clear


class PinnedHostUnavailable(RuntimeError):
    """The pinned computer did not take the start within the wait. Nothing ran; ``str()`` is the user's line."""

    def __init__(self, host: str):
        super().__init__(failure_line(host))
        self.host = host


class PinAskRefused(RuntimeError):
    """The allocator refused the ask for a reason no wait changes (it does not know this caller's token). Nothing
    ran; ``str()`` is the user's line. ``admit`` does not wait on it."""


class PinWaitCancelled(RuntimeError):
    """The caller gave up (the user stopped the message) while it waited for the pinned computer."""


def failure_line(host: str) -> str:
    return (f"{host} is pinned for this chat and is not answering. Nothing ran. "
            "`/host clear` runs it on any host.")


def _sessions_block(config: Optional[Mapping[str, Any]]):
    placement = config.get("placement") if isinstance(config, Mapping) else None
    return placement.get("sessions") if isinstance(placement, Mapping) else None


def sessions_mode(config: Optional[Mapping[str, Any]]) -> str:
    """``placement.sessions``: ``fabric`` only when it says exactly that, as the word or as ``mode`` of a mapping
    (the shape that also carries ``host``). Anything else is ``local``, today's path."""
    block = _sessions_block(config)
    value = block.get("mode") if isinstance(block, Mapping) else block
    return FABRIC if isinstance(value, str) and value == FABRIC else LOCAL


def profile_pin(config: Optional[Mapping[str, Any]]) -> Optional[str]:
    """``placement.sessions.host``. A value that is not a host name raises: it is never read as "no pin"."""
    block = _sessions_block(config)
    raw = block.get("host") if isinstance(block, Mapping) else None
    if raw is None or raw == "":
        return None
    host = clean_host(raw)
    if host is None:
        raise ValueError("placement.sessions.host is not a host name")
    return host


def _session_value(store, session_key: str):
    store._ensure_loaded()  # a store that has not read its index yet must not read as "no pin"
    entry = store.entry_for(session_key)
    return (entry.metadata or {}).get(META_KEY) if entry is not None else None


def resolve(store, session_key: str, config: Optional[Mapping[str, Any]] = None) -> Pin:
    """The pin in force for *session_key*: session, then chat, then profile. Unreadable state raises."""
    value = _session_value(store, session_key)
    if value == CLEARED:
        return Pin(None, SESSION, True)
    if value is not None:
        host = clean_host(value)
        if host is None:
            raise ValueError("Invalid persisted session host pin")
        return Pin(host, SESSION)
    chat_key = store._chat_pin_key(session_key)  # the chat model pins' key: one definition of "this chat"
    if chat_key:
        present, host = ChatHostPins(store.sessions_dir).get(*chat_key)
        if present:
            return Pin(host, CHAT, host is None)
    host = profile_pin(config)
    return Pin(host, PROFILE) if host else Pin(None)


def set_session_pin(store, session_key: str, host: str) -> bool:
    """Pin this session. False when the session has no entry to carry it."""
    clean = clean_host(host)
    if clean is None:
        raise ValueError("Session host pin requires a host name")
    return store.set_session_metadata(session_key, META_KEY, clean)


def set_chat_pin(store, session_key: str, host: str) -> bool:
    """Pin the whole chat. False when this conversation has no chat key. A clear this session recorded for itself
    is dropped so the chat's pin applies here; a session's own pin is left, and still wins."""
    chat_key = store._chat_pin_key(session_key)
    if not chat_key:
        return False
    ChatHostPins(store.sessions_dir).set(*chat_key, host)
    if _session_value(store, session_key) == CLEARED:
        store.set_session_metadata(session_key, META_KEY, None)
    return True


def clear(store, session_key: str) -> None:
    """``/host clear``: no pin for this conversation, at the session and the chat level. The chat's row keeps the
    clear across a session reset, and it sets the profile's pin aside for this chat."""
    chat_key = store._chat_pin_key(session_key)
    if chat_key:
        ChatHostPins(store.sessions_dir).set(*chat_key, None)
    store.set_session_metadata(session_key, META_KEY, CLEARED)


def pinned_request(request: Mapping[str, Any], pin: Optional[str]) -> Mapping[str, Any]:
    """The allocator request for one start. With no pin it is *request* itself, untouched."""
    if not pin:
        return request
    return {**request, "pin": pin, "candidates": [pin]}


def _answer_host(answer) -> Optional[str]:
    host = answer.get("host") if isinstance(answer, Mapping) else getattr(answer, "host", None)
    return host if isinstance(host, str) and host else None


def admit(request: Mapping[str, Any], pin: Optional[str], ask: Callable[[Mapping[str, Any]], Any], *,
          release: Optional[Callable[[Any], None]] = None, wait_s: float = PIN_WAIT_S,
          clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep,
          cancelled: Callable[[], bool] = lambda: False):
    """Ask the allocator for a host. With no pin: one ``ask(request)``, its answer returned as is.

    With a pin, every ask names the pinned computer and only an answer naming it is accepted. A refusal, an
    allocator that cannot be reached and a grant on any other computer (handed back through *release*) all count
    as "not answering": the start waits, asking again, until *wait_s* has passed, then raises
    :class:`PinnedHostUnavailable`. An *ask* that raises :class:`PinAskRefused` is not waited on. Blocking: call
    it off the event loop.
    """
    if not pin:
        return ask(request)
    asked = pinned_request(request, pin)
    deadline, pause = clock() + wait_s, _RETRY_FIRST_S
    while True:
        answer = None
        try:
            answer = ask(asked)
        except PinAskRefused:
            raise
        except Exception:  # unreachable or refused: the pinned start waits, it never falls back
            logger.debug("host pin: the allocator ask for %s failed", pin, exc_info=True)
        host = _answer_host(answer)
        if host is not None and host.lower() == pin.lower():
            return answer
        if host is not None:
            logger.warning("host pin: allocator answered %s for a start pinned to %s; not used", host, pin)
            if release is not None:
                try:
                    release(answer)
                except Exception:  # the grant lapses at its ttl; the wait goes on
                    logger.warning("host pin: could not hand back the grant on %s", host, exc_info=True)
        if cancelled():
            raise PinWaitCancelled(f"stopped while waiting for {pin}")
        left = deadline - clock()
        if left <= 0:
            raise PinnedHostUnavailable(pin)
        sleep(min(pause, left))
        pause = min(pause * 2, _RETRY_MAX_S)


def place(config: Optional[Mapping[str, Any]], store, session_key: str, request: Mapping[str, Any],
          ask: Callable[[Mapping[str, Any]], Any], **wait):
    """The one call a session start makes. Off (``placement.sessions`` is not ``fabric``): None, and nothing is
    read or asked; the turn runs here, as today. On: the allocator's answer under the pin in force."""
    if sessions_mode(config) != FABRIC:
        return None
    return admit(request, resolve(store, session_key, config).host, ask, **wait)
