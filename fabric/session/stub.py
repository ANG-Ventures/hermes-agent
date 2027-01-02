"""The gateway's side of a chat turn that runs on the session's pinned pool host.

For a profile whose ``placement.sessions`` reads ``fabric`` and a conversation with a host pin, ``SessionHosts.run``
is the turn: it asks the coordinator for the session's lease on the pinned computer (``/session/grant``, through
``gateway.host_pin.admit``, for the pin the hand-over was decided for), starts or reuses the session process there (``fabric.session.host``, over the worker-loop
transport: one ssh connection, ``hermes_cli.kanban_loop_stub``'s home, environment and remote command), sends it the
turn and waits for its end.

**This gateway is the chat's holder** until a holder process runs (FAST-3): the session process's holds and frames
come back over the connection and pass ``fabric.connector.ownership.ChatOwnership``, the holder's own check, before
anything is sent. A frame under an epoch below the one the session is held at, from another computer, or for a session
that showed no grant is refused; the reply of a turn is the text of the frame that passed, never the text the process
reports beside it.

**A pin change moves the session.** The gateway remembers where each session last ran. A turn pinned elsewhere first
tells that computer the session leaves (it stops, waits for its rows to reach the central copy, and gives the lease
back), then asks the grant for the new one, whose process pulls the conversation before it runs. A computer that
answers that its rows are not in the copy yet keeps the lease, and the turn is refused: the new computer would answer
without them. A computer that does not answer is not waited for longer than ``LEAVE_WAIT_S``: the coordinator then
grants the new computer only after its own rule (75 s without a renewal, and 45 s of this holder not hearing the old
computer, which ``quiet_s`` gives), and the reply says that the last messages may be missing.

**A pin that is cleared, or the switch set back to ``local``,** ends the session on the computer it ran on before the
turn runs here. A computer that does not say it left (silent, or its rows not copied yet) keeps the chat: the turn is
refused and the next message asks again. ``/host clear --force`` runs it here once that computer was quiet for 45 s.
The undo of the switch is in that order: set ``local`` while the gateway runs, so each chat leaves its computer at
its next message; a chat that was not messaged before the gateway restarts needs the force.

**Who may say that the session left** (the checked model: skill ``verify-session-placement``). Only the session
process whose hold for the session this holder last accepted: no other process ran a turn of it. A process started
since (another chat's, or after a dropped connection) is not asked, and the computer counts as silent. A gateway
that restarted remembers no process, and reads where the session ran from ``PLACED_FILE``: that computer is silent
too, so a turn runs here only by force, 45 s after the restart at the earliest. A force names the session and the
computer it was given for, and any ``/host`` command in the chat (a refused one too), a placed turn or a turn of
another session of the chat ends it. The line "its last messages may be missing"
is owed from a silent leave until a reply carried it (``SILENT_FILE``), also when the first turn on the new computer
never started; of every computer left so, and never in a reply from the computer it names. Owed beside it: of a computer whose pull replaced
messages of its own that the conversation does not hold (``REPLACED``), of a chat whose owed lines could not be
read (``LOST``), and of each message that was written into the gateway's transcript while the chat was on a pool
computer, which never sees it (``UNSEEN``), and of the messages a computer wrote that reached the central copy after
the chat had moved on and were filed beside the conversation (``LATE``, with how many: ``note_late`` asks the
central copy at each turn of a chat that was placed, and ``LATE_FILE`` keeps what a line is owed of already), and of
each message that was sent to a computer the chat has left and is not sent again (``DROPPED``).
**A move that waits is said.** A turn that waits for the computer the chat leaves (its answer, then its lease)
shows the chat one line after ``WAIT_LINE_AFTER_S``, with how long a computer that does not answer is waited for.
**A coordinator that says no is said too, with its reason**, when it first refuses a turn that showed no such line,
and a wait that ends on its refusal ends on that reason (``GrantRefused``), not on "is not answering".
**A first lease.** A chat the coordinator has no row of is granted only with this holder's word on how long it has
heard no computer on it; the ask carries it once the coordinator's refusal named no holder (``_asked``).
**What is owed is a ledger, and an entry leaves it in two ways only.** Every owed line is an entry with an id of
its own (``Owed``), in ``SILENT_FILE`` or the chat's ``host_pin.UNSEEN_DIR`` file. It is *acknowledged*: a message
that carried it was delivered where a person reads it, and the entries that message held are taken out by their
ids (``said``). Or it is *withdrawn*: the computer it names said that the session left with every row copied, and
the coordinator granted no other computer since (``_owes_nothing``). Nothing else takes an entry out or counts
one down: reading what a reply says (``to_say``) changes nothing, and neither does a turn that failed. So a reply
the gateway discards, a send that fails, an adapter whose send shows nobody the text and a gateway that dies
before it sent leave the line owed; the message that takes the chat to the gateway runs, and what is owed goes
out before its reply. One writer replaces the whole of ``SILENT_FILE``: a file that is not JSON is moved aside
and every placed chat is owed ``LOST`` (``_owed_after_loss``).
A file of the hand-over that cannot be opened holds the chat that asked where it is, with a line
(``NotesUnreadable``), and no other chat: for a chat that was on a pool computer it is read before anything of a
turn, so "nothing ran" is true. Once a turn ran, no such failure withholds its reply: it is logged and paged, and
the line stays owed.
**The placed file says where the session may be.** A computer that said the session left is taken out of it at
once, also in a move whose new computer then never starts. A computer is written as the session's place when a turn
is sent to it: from then on it may run the session. That is confirmed when this holder takes its hold for the
session. What the file said before is put back when the computer ran nothing: its process answers that the turn did
not start (also after the owner stopped the wait), the turn could not be sent, or its connection ends before the
hold, since only over that connection can it hear that it holds the session. A gateway that restarts in between
finds the computer's name and counts it as silent.
**A hold this holder takes is the session's place** (model ``hold-not-recorded``). A process can take the grant of
a turn, answer that the turn did not start, and keep the lease: it renews, and shows its hold every 5 s. Written
down, the next message asks it to leave like any other place; unwritten, no other computer is ever granted. For a
session that ran in the gateway since, it is told that the session leaves instead (``holder-kept-while-here``).
**Whom the coordinator granted is not where the session is.** A computer can take the grant and never hold the
session. The grant ask therefore carries how long this holder has not heard the computer the coordinator has as
holder (what it last granted here, or names in a refusal), so a session that runs nowhere can always be placed.
``PLACED_FILE`` in the profile home keeps, for every session that was placed, whether a turn of it ran in the gateway
since: those messages are in no copy, so such a session is not placed again. Neither is a chat that has messages and
was never placed: nothing copies a gateway-run chat yet. A chat that was pinned before its first message is noted
``FRESH``: the gateway's transcript of it then holds only messages that were refused before they ran, and a turn
that never ran is not history (``gateway_only``). A message that something other than a turn wrote into that
transcript since (a cron delivery, ``send_message``, a webhook: ``host_pin.note_mirrored``) is history, and ends it.
That is asked at the last step before a turn is sent (``_write_place``), under the lock such a write holds: the
wait for the grant and the process start lie between the first look and the send.
**A session process that does not start is said at once, and its lease goes back.** One that ends before its hello
ends the wait for it, and the line says why (``NoBuild``: the computer has no build of this gateway's commit, which
is normal for the minutes a deploy takes to reach it). It was sent no turn, so the lease the coordinator gave for
the turn is released (``_give_back``), except where an earlier process of that computer may still have the session.

**A turn the user stops** (the wait is cancelled, or the run is no longer current) sends ``stop`` to the computer.
One that is stopped before it was sent is never sent: that is asked at the send itself, behind every wait, and
the place written for it is put back.

Off: ``run`` returns None unless ``placement.sessions`` reads ``fabric`` and a pin is in force, and then nothing
here runs but the leave above, for a profile that placed a chat before.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import subprocess
import threading
import time
import urllib.error
import uuid
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable, Collection, Mapping, NamedTuple, Optional

import psutil

from fabric.connector.ownership import FENCED, KEYED_OPS, ChatOwnership
from fabric.contracts import wire
from fabric.lease import STOP_AFTER_S, http_post, sleep_counting_clock
from fabric.receiver.service import call
from gateway import host_pin

logger = logging.getLogger(__name__)

GRANT_PATH, RELEASE_PATH = "/session/grant", "/session/release"
HELLO_WAIT_S = 90.0
#: How long the exit code of a connection that closed before the hello is waited for.
EXIT_WAIT_S = 2.0
#: How long a turn waits for ``host_pin.MIRROR_LOCK`` to write its place down before it is refused.
PLACE_WAIT_S = 30.0
LEAVE_WAIT_S = 90.0     # the far side waits 60 s for its rows to be copied before it gives the lease back
ENTRY = "fabric.session.host"
PLACED_FILE = host_pin.PLACED_FILE
#: In the profile home: session id -> {entry id: what is owed}, oldest first. What is owed: a computer the session
#: left without its word, or one of the two below.
SILENT_FILE = "fabric-left-silent.json"
#: In ``SILENT_FILE``, where a computer's name can stand. ``REPLACED + host``: a pull on that computer replaced messages
#: of its own that the conversation does not hold (it had pushed them after the chat moved, and they were filed
#: beside it). ``LOST``: the file could not be read while the chat was placed, so what it was owed is not known.
REPLACED, LOST = "replaced:", "(lost)"
#: What ``all_owed`` holds beside ``SILENT_FILE``'s: ``UNSEEN + host`` per message that was written into the gateway's
#: transcript while the chat was on *host* (``host_pin.note_unseen``; *host* is "" when it is not known).
UNSEEN = "unseen:"
#: In ``SILENT_FILE``: ``LATE + "<count>:<host>"``, *count* messages that *host* wrote reached the central copy after
#: the chat had moved on, and are filed beside the conversation there (a tail).
LATE = "late:"
#: In ``SILENT_FILE``: ``DROPPED + host``, one message that was sent to *host*, is not known to have begun there, and is
#: not sent to the computer the chat is on now (``gateway.fabric_turn._tell_dropped``).
DROPPED = "dropped:"
#: In the profile home: session id -> {"<host> <epoch>": how many rows of that tail a line is owed of already}.
LATE_FILE = "fabric-late-noted.json"
LATE_ASK_S = 2.0        # how long a turn's reply waits for the central copy's word on what it filed
#: A turn that still waits for the computer the chat leaves after this long shows the chat a line.
WAIT_LINE_AFTER_S = 3.0
#: The longest a computer that does not answer is waited for: the coordinator grants another one 75 s after its last
#: renewal, and the asks are 15 s apart at most (``host_pin.admit``); ``LEAVE_WAIT_S`` for one whose process is up.
SILENT_WAIT_S = 90.0
RAN_HERE = ""
#: In ``PLACED_FILE``: the session was placed, its computer confirmed that it left (it stopped there and its rows are
#: in the central copy; the lease may not be back yet, and the coordinator's own wait then applies), and no turn of
#: it ran since. It is on no computer. Not a host name: ``host_pin.clean_host``.
LEFT = host_pin.LEFT
#: Beside a file of the profile home that could not be read: the file as it was found.
DAMAGED = ".damaged"
#: In ``PLACED_FILE``: the chat had no message when it was first pinned, and no turn of it ran anywhere since.
FRESH = host_pin.FRESH
_noting = threading.RLock()     # two chats placed in one instant: each note reads the other's

#: ``ssh_argv(host, commit) -> argv`` of the one connection that runs the session process on *host*.
SshArgv = Callable[[str, str], list[str]]


#: The line of a pinned message that is refused because ``host_pin.was_mirrored`` could not tell.
MIRRORED_UNKNOWN = ("The record of messages delivered into this chat outside a turn (`fabric-mirrored` in the profile "
                    "home) cannot be read, so it cannot be told whether the chat has messages that are in no copy. "
                    "Nothing ran. `/host clear` runs it here.")


class HostUnavailable(RuntimeError):
    """The session process on the pinned computer did not start, or its connection ended. ``str()`` is the line."""


class NoBuild(HostUnavailable):
    """The pinned computer has no linked environment for this gateway's commit, or no tool gate
    (``kanban_loop_stub.NO_GENERATION``)."""

    def __init__(self, host: str, commit: str) -> None:
        super().__init__(f"{host} has no build of commit {commit[:12] or '(unknown)'}, which this gateway runs, or no "
                         "tool gate, so the session process there did not start. Nothing ran.")


class GrantRefused(host_pin.PinnedHostUnavailable):
    """The wait for the pinned computer ended on the coordinator's refusal: the computer itself was never asked,
    so the line names the coordinator and its reason, not a computer that "is not answering"."""

    def __init__(self, host: str, reason: str):
        RuntimeError.__init__(self, f"The coordinator did not give this chat to {host}: {reason}. {host} was not "
                                    "asked to run it. Nothing ran. `/host clear` runs it on any host.")
        self.host = host


class Owed(NamedTuple):
    """One line the owner is owed. ``id`` is the entry's own, and no later entry gets it (but one of the
    same ``DROPPED`` message, whose id it is); ``what``: a computer
    the session left without its word, ``REPLACED`` + a computer, ``LOST``, ``UNSEEN`` + a computer, ``LATE`` +
    a count and a computer, or ``DROPPED`` + a computer."""
    id: str
    what: str


class NotesUnreadable(OSError):
    """A file of the hand-over in the profile home is there and cannot be opened (no permission, a folder in its
    place, an I/O error). Never read as "no notes": the chat that asked is held, and ``str()`` is its line."""

    def __init__(self, path: Path, error: OSError) -> None:
        super().__init__(f"The record of this profile's chats on pool computers ({path.name} in the profile home) "
                         f"cannot be read ({error.strerror or error}), so it cannot be told whether a pool computer "
                         "still works on this chat or what the chat is owed. Nothing ran.")


def _read_noted(path: Path) -> Optional[dict[str, Any]]:
    """The notes in *path*; {} when there is no file, None when it cannot be read as notes. ``NotesUnreadable``
    when it cannot be opened."""
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:      # not JSON, or not text
        return None
    except OSError as error:
        raise NotesUnreadable(path, error) from error
    return held if isinstance(held, dict) else None


def was_placed(home: Path, name: str = PLACED_FILE) -> dict[str, Any]:
    """The file *name* of the profile home. One that cannot be read is moved aside (``DAMAGED``) and counts as
    empty: every turn of the profile reads it, and none of them can repair it."""
    held = _read_noted(home / name)
    if held is None:
        with _noting:       # read again: a note written since made a good file, which is not moved aside
            held = _read_noted(home / name)
            if held is None:
                with contextlib.suppress(FileNotFoundError):
                    (home / name).replace(home / (name + DAMAGED))
                logger.error("fabric: %s cannot be read; moved to %s%s and read as empty", home / name, name, DAMAGED)
                held = _owed_after_loss(home) if name == SILENT_FILE else {}
    return held


def _owed_after_loss(home: Path) -> dict[str, Any]:
    """``SILENT_FILE`` could not be read, and what it owed is gone with it: every chat that is on a pool computer
    or left one is owed the line that says so (model ``owed-file-lost``). The one writer that replaces the whole
    file. Under ``_noting``."""
    owed = {session_id: {uuid.uuid4().hex: LOST} for session_id, place in was_placed(home).items()
            if place not in (RAN_HERE, FRESH)}
    if owed:
        fresh = home / (SILENT_FILE + ".new")
        fresh.write_text(json.dumps(owed), encoding="utf-8")
        fresh.replace(home / SILENT_FILE)
    return owed


def process_age_s() -> float:
    """How long this process has run. A gateway makes its ``SessionHosts`` at the first placed turn, which can
    be hours after it started."""
    return max(0.0, time.time() - psutil.Process().create_time())


def note_placed(home: Path, session_id: str, host: Any, name: str = PLACED_FILE) -> None:
    """Note *host* for the session in the file *name*; None takes the session out of it."""
    with _noting:
        held = was_placed(home, name)
        if held.get(session_id) != host:
            held = {**held, session_id: host} if host is not None else {
                noted: value for noted, value in held.items() if noted != session_id}
            fresh = home / (name + ".new")
            fresh.write_text(json.dumps(held), encoding="utf-8")
            fresh.replace(home / name)


class _NoConnector:
    """What ``ChatOwnership`` plugs into when no connector serves links: this gateway is the only holder, and the
    session processes' frames reach it over their own connections."""

    def __init__(self) -> None:
        self.outbound: Any = None
        self.on_link_ready: Any = None
        self.handlers: dict[str, Any] = {}
        self.app = SimpleNamespace(router=SimpleNamespace(add_post=lambda *_args: None))

    def link_for(self, _host: str) -> None:
        return None


def pool_ssh_argv(host: str, commit: str) -> list[str]:
    """The connection to fleet pool host *host*, as a worker loop's: its worker login and the commit's generation."""
    from hermes_cli import kanban_db, kanban_worker_pool
    from hermes_cli.kanban_loop_stub import boot_remote, host_ssh_argv
    hosts, _warnings = kanban_worker_pool.load_pool(kanban_db.kanban_home() / "fleet")
    found = next((one for one in hosts if one.name.lower() == host.lower()), None)
    if found is None:
        raise HostUnavailable(f"{host} is not an enabled pool host. Nothing ran.")
    return host_ssh_argv(found, boot_remote(commit, ENTRY))


def session_env(home: Path) -> tuple[dict[str, str], list[str]]:
    """The session process's environment and which names are secrets: the profile's ``.env``, as a worker loop's."""
    from agent.secret_scope import build_profile_secret_scope
    from hermes_cli.kanban_loop_stub import _NEVER_SENT
    env = {name: value for name, value in build_profile_secret_scope(home).items()
           if name not in _NEVER_SENT and not name.startswith("HERMES_KANBAN_")}
    return env, sorted(env)


def _ledger(home: Path, session_id: str) -> dict[str, str]:
    """The session's entries in ``SILENT_FILE``, {id: what}, oldest first. What the code before the ledger
    wrote (the names in one string, ", " between two) is read as entries too: each gets an id made of its
    place and its name, the same at every read, and the next write of the session's entries keeps it."""
    held = was_placed(home, SILENT_FILE).get(session_id) or {}
    if isinstance(held, str):
        held = {host_pin.old_entry_id(session_id, place, what): what
                for place, what in enumerate(name for name in held.split(", ") if name)}
    return dict(held)


def left_silent(home: Path, session_id: str) -> list[str]:
    """What ``SILENT_FILE`` owes the owner a line of: the computers the session left without their word,
    ``REPLACED`` computers and ``LOST``, each once."""
    return list(dict.fromkeys(_ledger(home, session_id).values()))


def all_owed(home: Path, session_id: str) -> list[Owed]:
    """Everything the owner is owed a line of: the entries of ``SILENT_FILE`` and, per message a pool computer
    never saw, ``UNSEEN`` + that computer. A record of those that cannot be read owes the line of one, under
    no id: no acknowledgement ends it."""
    try:
        unseen = host_pin.unseen(home, session_id)
    except (OSError, ValueError) as error:      # ValueError: a byte in it that is no text
        logger.error("fabric: the messages session %s was sent outside a turn cannot be read: %s", session_id, error)
        unseen = [("", "")]
    return [*(Owed(entry, what) for entry, what in _ledger(home, session_id).items()),
            *(Owed(entry, UNSEEN + name) for entry, name in unseen)]


def _strike(home: Path, session_id: str, ids: Collection[str]) -> None:
    """Take the entries *ids* out of ``SILENT_FILE``. For the two removals of the ledger and no other caller:
    ``said`` and ``_owes_nothing``. Ids that are not there are none: twice is as once."""
    with _noting:       # with ``_owe`` on another thread: its entry must not be written between this read and write
        held = _ledger(home, session_id)
        left = {entry: what for entry, what in held.items() if entry not in ids}
        if left != held:
            note_placed(home, session_id, left or None, SILENT_FILE)


def said(home: Path, session_id: str, told: Collection[Owed]) -> None:
    """Acknowledged: a message that carried *told* (of ``to_say``) was delivered where a person reads it. The
    entries it held are owed no more, by their ids. An entry that became owed since stays, whatever it names;
    the same *told* a second time, or late, takes nothing more."""
    ids = {entry.id for entry in told}
    _strike(home, session_id, ids)
    if any(entry.what.startswith(UNSEEN) for entry in told):
        host_pin.said_unseen(home, session_id, ids)


def _owes_nothing(home: Path, session_id: str, host: str) -> None:
    """Withdrawn: *host* said that the session left it with every row copied, so nothing of it can be missing
    and no line is owed of it, whatever an earlier ask heard (model ``late-left-keeps-warning``). The caller
    checks that the coordinator granted no other computer since: that one may have pulled the conversation
    before those rows were copied, and the line stays owed until a reply carried it (model
    ``left-clears-after-a-grant``)."""
    with _noting:
        _strike(home, session_id, {entry for entry, what in _ledger(home, session_id).items() if what == host})


def _holder_named(refusal: bytes) -> Optional[str]:
    """The computer a refused grant names as the session's holder (the coordinator's 409), or None."""
    try:
        holder = json.loads(refusal).get("holder")
    except (ValueError, AttributeError):
        return None
    return holder if isinstance(holder, str) and holder else None


def _reason(refusal: bytes) -> str:
    """Why the coordinator refused a grant, in its own words ("" when its answer does not say)."""
    try:
        reason = json.loads(refusal).get("reason")
    except (ValueError, AttributeError):
        return ""
    return reason[:300] if isinstance(reason, str) else ""


async def _shown(show: Callable[[str], Awaitable[Any]], session_id: str, line: str) -> None:
    try:
        await show(line)
    except Exception:
        logger.warning("fabric session %s: the coordinator's refusal was not shown", session_id, exc_info=True)


def _no_row(refusal: bytes) -> bool:
    """A refused grant says that the coordinator has no lease row of the session: its 409 names no holder."""
    try:
        said = json.loads(refusal)
        return said["refused"] is True and said["holder"] is None
    except (ValueError, KeyError, TypeError):
        return False


def _owe(home: Path, session_id: str, host: str, entry: Optional[str] = None) -> None:
    """The session left *host* without its word (or *host* is ``REPLACED`` + a computer): one more entry, beside
    what is owed already (model ``warning-replaced``). Also of a computer that is owed a line: a message that
    carries the earlier entry may be on its way, and its acknowledgement must not end this one. *entry*: the id, of
    a caller that can come again with the same thing (a kill came in between) and owes one line of it."""
    with _noting:
        note_placed(home, session_id, {**_ledger(home, session_id), entry or uuid.uuid4().hex: host}, SILENT_FILE)


def note_late(config: Mapping[str, Any], home: Path, session_id: str, host: str) -> None:
    """Owe the chat a line of the messages that reached the central copy beside its conversation since this last
    looked: per computer that wrote them, how many (``LATE``). The central copy is asked (``fabric.central_copy``'s
    ``receiver``, for at most ``LATE_ASK_S``); a profile that names none, and a chat that was never on a pool
    computer, ask nothing. What *host*, the computer the turn ran on, wrote itself is noted and owes no line: its
    pull replaced those messages, and said so (``REPLACED``); the caller names it only after a turn that ran, since
    one that failed may not have pulled. A tail holds what was sent late, also a message the conversation got
    before: the line does not say that it lacks them. Raises what the ask and the files raise."""
    copy = (config.get("fabric") or {}).get("central_copy") or {}
    if not copy.get("receiver") or was_placed(home).get(session_id) in (None, FRESH):
        return
    keys = json.loads(Path(copy["keys"]).expanduser().read_text(encoding="utf-8"))
    key_id = next(iter(keys))
    tails = call(copy["receiver"], "tails", {"session_id": session_id}, key_id, bytes.fromhex(keys[key_id]),
                 timeout_s=LATE_ASK_S)
    with _noting:
        noted = dict(was_placed(home, LATE_FILE).get(session_id) or {})
        before, late = dict(noted), {}
        for tail in tails:
            name = f"{tail['host']} {tail['epoch']}"
            if tail["session_id"] != session_id or tail["rows"] <= noted.get(name, 0):
                continue
            if tail["host"].lower() != host.lower():
                late[tail["host"]] = late.get(tail["host"], 0) + tail["rows"] - noted.get(name, 0)
            noted[name] = tail["rows"]
        for wrote, count in late.items():       # owed first: a gateway that dies here says the line twice, not never
            _owe(home, session_id, f"{LATE}{count}:{wrote}")
        if noted != before:
            note_placed(home, session_id, noted, LATE_FILE)


async def _late(config: Mapping[str, Any], home: Path, session_id: str, host: str) -> None:
    """``note_late``, for a turn that runs whatever the central copy answers: the next turn asks again."""
    try:
        await asyncio.to_thread(note_late, config, home, session_id, host)
    except Exception:
        logger.warning("fabric session %s: what the central copy filed beside it could not be noted", session_id,
                       exc_info=True)


async def _looked(home: Path, session_id: str) -> None:
    """``host_pin.look_late`` before a turn: a gateway that was killed left the look of a message undone, and the
    chat is still where that message found it. One that fails, or whose lock stays busy for ``LOOK_WAIT_S``, stays
    due, and the next turn makes it: this one is not held for a line."""
    try:
        await asyncio.to_thread(host_pin.look_late, home, session_id, host_pin.LOOK_WAIT_S)
    except OSError:
        logger.exception("fabric session %s: what it is owed of an observed message was not noted", session_id)


def to_say(home: Path, session_id: str, host: str) -> list[Owed]:
    """What a reply of a turn on *host* says is owed. *host* was left without nothing of its own: its name is for
    the others (model ``warning-names-itself``). A read: nothing is taken out here, whether the turn ran or
    failed. What was said is owed until the message that carried it was delivered (``said``; models
    ``discarded-reply-takes-line``, ``line-used-up-undelivered``)."""
    return [entry for entry in all_owed(home, session_id) if entry.what.lower() != host.lower()]


async def _owed_after(home: Path, session_id: str, host: str) -> list[Owed]:
    """``to_say`` once the turn on *host* ran: a file that cannot be read now, or holds a value of another shape,
    takes nothing from its reply, and what is owed stays owed."""
    try:
        return await asyncio.to_thread(to_say, home, session_id, host)
    except Exception:
        logger.exception("fabric session %s: what it is owed could not be read after its turn", session_id)
        return []


def owed_line(owed: Collection[Owed]) -> str:
    """The owner's line for what *owed* holds beside computers that left without their word; "" for nothing."""
    whats = [entry.what for entry in owed]
    replaced = list(dict.fromkeys(name[len(REPLACED):] for name in whats if name.startswith(REPLACED)))
    lines = []
    if replaced:
        lines.append(f"{', '.join(replaced)} held messages of this chat that the conversation does not hold: they "
                    "reached the central copy after the chat had moved on, and are kept beside it there (`python -m "
                    "fabric.receiver tails list`). The answers from now on are without them.")
    if LOST in whats:
        lines.append("The record of what this chat was owed could not be read: its last messages on a pool computer "
                    "may be missing.")
    for name, count in Counter(name[len(DROPPED):] for name in whats if name.startswith(DROPPED)).items():
        it, was = ("they", "were") if count > 1 else ("it", "was")
        lines.append(f"{count} message{'s' if count > 1 else ''} of this chat had been sent to {name} before the chat "
                     f"moved. It is not known whether {it} ran there, and {it} {was} not sent again.")
    unseen = [name[len(UNSEEN):] for name in whats if name.startswith(UNSEEN)]
    if unseen:
        hosts, many = ", ".join(sorted({name for name in unseen if name})) or "a pool computer", len(unseen) > 1
        lines.append(f"{len(unseen)} message{'s were' if many else ' was'} delivered into this chat while it ran on "
                    f"{hosts}, which does not have {'them' if many else 'it'}: the answers from there are without "
                    f"{'them' if many else 'it'}.")
    late = [name[len(LATE):].partition(":") for name in whats if name.startswith(LATE)]
    if late:
        count = sum(int(rows) for rows, _, _ in late)
        many = count > 1
        lines.append(f"{count} message{'s' if many else ''} of this chat written on "
                     f"{', '.join(dict.fromkeys(name for _, _, name in late))} reached the central copy after the "
                     f"chat had moved on, and {'are' if many else 'is'} kept beside the conversation there (`python "
                     f"-m fabric.receiver tails list`): the conversation may be without {'them' if many else 'it'}.")
    return f"({' '.join(lines)})" if lines else ""


def silent_hosts(owed: Collection[Owed]) -> str:
    """The computers in *owed* that the session left without their word."""
    return ", ".join(dict.fromkeys(
        entry.what for entry in owed if entry.what != LOST and not entry.what.startswith((REPLACED, UNSEEN, LATE, DROPPED))))


def _unwritten(error: OSError) -> HostUnavailable:
    return HostUnavailable(f"The chat's place could not be written in the profile home ({error.strerror or error}). "
                           "Nothing ran.")


def _ran_here_line(since: str) -> str:
    return (f"This chat ran in the gateway {since}, and those messages are not in the central copy: the pool "
            "computer would answer without them. Nothing ran. `/host clear` runs it here; `/new` starts a chat "
            "that can be pinned.")


def _send_quietly(process: _Process, message: Mapping[str, Any]) -> None:
    try:
        process.send(message)
    except OSError:     # the connection is gone, and the far process ends with it
        pass


class _Once:
    """A send that a stop can still withdraw. Whichever comes first wins, and the other one learns it: a send that
    waits for a thread when the stop lands is never made. *stale* is asked at the send itself, behind every wait
    of the turn (the grant, the process start, the lock its place is written under): a run that is no longer
    current by then sends nothing."""

    def __init__(self, send: Callable[[Mapping[str, Any]], None], stale: Callable[[], bool]) -> None:
        self._send, self._stale, self._lock, self._state = send, stale, threading.Lock(), ""

    def __call__(self, message: Mapping[str, Any]) -> bool:
        """Whether the message was sent."""
        with self._lock:
            if not self._state and self._stale():
                self._state = "withdrawn"
            if self._state:
                return False
            self._state = "sent"
        self._send(message)
        return True

    def withdraw(self) -> bool:
        """Whether the send had not begun; it never will now."""
        with self._lock:
            self._state = self._state or "withdrawn"
            return self._state == "withdrawn"


class _Process:
    """One connection: the session process of one profile on one computer."""

    def __init__(self, host: str, proc: subprocess.Popen, answer: Callable[[_Process, dict], Any],
                 on_end: Callable[[_Process], None]) -> None:
        self.host, self.proc, self._answer, self._on_end = host, proc, answer, on_end
        self.ready, self._write, self.refusal = threading.Event(), threading.Lock(), ""
        self.commit, self.exit_code = "", None      # of a process that ended before its hello: why (``why_ended``)
        self.boot = ""      # the far process's own name, from its hello: a process started later has another
        # health: allow HX012 -- the reader answers on the gateway's loop, which binds the profile
        threading.Thread(target=self._read, name=f"fabric-session-{host}", daemon=True).start()

    def send(self, message: Mapping[str, Any]) -> None:
        assert self.proc.stdin is not None
        with self._write:
            self.proc.stdin.write(json.dumps(message).encode() + b"\n")
            self.proc.stdin.flush()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self.send({"answer": self._answer(self, json.loads(line))})
        except (OSError, ValueError) as error:
            logger.warning("fabric session process on %s: the connection broke: %s", self.host, error)
        if not self.ready.is_set():
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.exit_code = self.proc.wait(EXIT_WAIT_S)
        self._on_end(self)
        self.ready.set()    # it says no hello any more: whoever waits for one reads ``why_ended``

    def why_ended(self) -> HostUnavailable:
        """The line of a process that ended before its hello."""
        from hermes_cli.kanban_loop_stub import NO_GENERATION
        if self.exit_code == NO_GENERATION:
            return NoBuild(self.host, self.commit)
        how = "its connection closed" if self.exit_code is None else f"it ended with exit code {self.exit_code}"
        if self.exit_code == 255:
            how += " (ssh's own: no connection, or one that broke)"
        return HostUnavailable(f"The session process on {self.host} did not start: {how}. Nothing ran.")

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None

    def close(self) -> None:
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except OSError:
                pass


class SessionHosts:
    """Every session process this gateway started, and the holder's table of who has which session."""

    def __init__(self, loop: asyncio.AbstractEventLoop, *, ssh_argv: SshArgv = pool_ssh_argv,
                 spawn: Callable[..., subprocess.Popen] = subprocess.Popen) -> None:
        self._loop, self._ssh_argv, self._spawn = loop, ssh_argv, spawn
        self._clock = sleep_counting_clock()
        self._started = self._clock() - process_age_s()            # when this gateway process started
        self._processes: dict[tuple[str, str], _Process] = {}       # (profile home, host) -> its connection
        self._where: dict[str, tuple[str, str]] = {}                # session id -> (profile home, host) it last ran on
        self._in_chat: dict[str, str] = {}                          # session key -> the session id it last ran
        self._starting = asyncio.Lock()                             # one start of a session process at a time
        self._turns: dict[str, dict[str, Any]] = {}                 # turn id -> {"done": future, "reply": text}
        self._leaving: dict[tuple[str, str], asyncio.Future] = {}   # (host, session id) -> its "released"
        self._forced: dict[str, tuple[str, str]] = {}               # session key -> (session id, the computer it is forced away from)
        #: session id -> (turn, process, profile home, (remembered, noted) before it): a turn was sent to the process,
        #: which has neither held the session since nor answered. The placed file names its computer meanwhile.
        self._unheld: dict[str, tuple[str, Any, Path, tuple[Optional[tuple[str, str]], Optional[str]]]] = {}
        self._granted: dict[str, str] = {}                          # session id -> the computer the coordinator last named as its holder
        self._ran: dict[str, tuple[str, str]] = {}                  # session id -> (host, boot) whose hold was accepted
        self._sent_at: dict[tuple[str, str], float] = {}            # (session id, host) -> when a turn was last sent there
        self._ownership: Optional[ChatOwnership] = None

    # ---- the holder ----------------------------------------------------------------------------------------------

    def _holder(self, config: Mapping[str, Any]) -> ChatOwnership:
        if self._ownership is None:
            keys = json.loads(Path(config["fabric"]["central_copy"]["keys"]).expanduser().read_text(encoding="utf-8"))

            async def no_chat(_event: Mapping[str, Any], _line: str) -> None:
                return None

            async def reachable() -> bool:
                return True

            connector: Any = _NoConnector()     # the part of a connector that ``ChatOwnership`` uses
            self._ownership = ChatOwnership(connector, {key_id: bytes.fromhex(key) for key_id, key in keys.items()},
                                            self._passed, say=no_chat, coordinator_up=reachable)
        return self._ownership

    async def _passed(self, link: Any, frame: Mapping[str, Any]) -> dict[str, Any]:
        """The holder let the frame through: its text is the turn's reply, which the gateway's own path delivers. A
        turn takes the frame of its own session from the computer it was sent to, whatever turn id the frame names."""
        action = frame["action"]
        if action.get("op") not in KEYED_OPS:   # a read, which carries no frame header and passed no fence
            return {"success": False, "error": "only a sent message is a turn's reply"}
        turn = self._turns.get(action.get("message_uid") or "")
        if turn is None or (turn["host"], turn["session_id"]) != (link.gateway_id, action.get("session_id")):
            return {"success": False, "error": "no turn of this gateway waits for the frame"}
        turn["reply"] = action.get("content") or ""
        return {"success": True}

    def offer(self, host: str, platform: str, action: Mapping[str, Any]) -> asyncio.Future[dict[str, Any]]:
        """What the holder says to one outbound action that *host* sent (a hold or a frame); call on the loop."""
        assert self._ownership is not None, "a session process speaks only after a turn made the holder"
        header = action.get("frame_header")
        if isinstance(header, Mapping) and header.get("session_id") != action.get("session_id"):
            # The holder checks the header's session against the grants; the turn is found by the action's.
            refused: asyncio.Future[dict[str, Any]] = self._loop.create_future()
            refused.set_result({"success": False, "error": "the frame's header names another session", "code": FENCED})
            return refused
        link: Any = SimpleNamespace(gateway_id=host, fronts={platform: ""})
        return asyncio.ensure_future(self._ownership._outbound(link, {"action": dict(action), "platform": platform}))

    def where(self, session_id: str, home: Optional[Path] = None) -> Optional[str]:
        """The computer whose hold for *session_id* this gateway last took; with *home*, as the hand-over sees it:
        a gateway that restarted reads it from the placed file, and a session that left its computer and ran
        nowhere since answers ``LEFT``. None: it runs in the gateway."""
        if home is None:
            return self._where[session_id][1] if session_id in self._where else None
        found = self._place(home, session_id)
        if found is None:
            return LEFT if was_placed(home).get(session_id) == LEFT else None
        return found[1]

    def quiet_s(self, session_id: str, host: Optional[str] = None) -> float:
        """How long this holder has not heard *host* for the session; one it never heard counts from this
        gateway's start, or from the last turn it sent there: that turn may still be on its way. With no *host*:
        how long it has heard no computer at all for the session, and sent none a turn of it."""
        heard = self._clock() - self._started if self._ownership is None else self._ownership.quiet_s(session_id, host)
        sent = [at for (session, far), at in self._sent_at.items() if session == session_id and host in (None, far)]
        return min(heard, self._clock() - max(sent)) if sent else heard

    def _place(self, home: Path, session_id: str) -> Optional[tuple[str, str]]:
        """(profile home, computer) the session is on: what this gateway remembers, else what the placed file says
        (a gateway that restarted)."""
        known = self._where.get(session_id)
        if known is None:
            noted = was_placed(home).get(session_id)
            known = (str(home), noted) if noted not in (None, RAN_HERE, LEFT, FRESH) else None
        return known

    @staticmethod
    def _mirrored(home: Path, session_id: str) -> bool:
        """``host_pin.was_mirrored``; a record that cannot be read holds the chat where it is, and says why."""
        try:
            return host_pin.was_mirrored(home, session_id)
        except host_pin.MarkersUnreadable as unreadable:
            logger.error("fabric: %s", unreadable)
            raise HostUnavailable(MIRRORED_UNKNOWN) from unreadable

    def gateway_only(self, home: Path, session_id: str, has_history: bool,
                     grew: Optional[Callable[[], bool]] = None) -> bool:
        """Whether the gateway holds messages of the session that no copy has, given that its transcript has
        some (*has_history*; *grew*: whether it holds more now than when that was read). A chat pinned before its first message is noted ``FRESH``; while it is, what the
        transcript holds is messages that were refused before they ran (the pinned computer did not start, the
        chat's model choice), and none of them is history: the chat can still be placed."""
        before = was_placed(home).get(session_id)
        if before is None and not has_history and grew is not None:
            has_history = grew()    # a delivery since the transcript was read, in a profile that writes no marker yet
        if before is None and not has_history:
            note_placed(home, session_id, FRESH)
            return False
        if before == FRESH and self._mirrored(home, session_id):
            # Not only refused messages: a cron delivery, ``send_message`` or a webhook wrote into the transcript
            # since (``gateway.mirror``). That message is in no copy, so the chat was never placed and has
            # history: ``run`` refuses it (model ``new-hides-mirrored``).
            note_placed(home, session_id, None)
            return True
        return has_history and before != FRESH

    def refused_next(self, session_id: str, home: Path, has_history: bool) -> str:
        """Why the next pinned message of the session will be refused, as ``run`` decides it: ``"since"`` (a turn
        ran in the gateway since it was placed), ``"before"`` (it has messages and was never placed),
        ``"unknown"`` (whether it has such messages cannot be read: ``MIRRORED_UNKNOWN``), or ""."""
        before = was_placed(home).get(session_id)
        if session_id in self._where:
            return ""
        if before == RAN_HERE:
            return "since"
        if before == FRESH and has_history:     # read only when it decides: `/host clear` asks with no history
            try:
                return "before" if host_pin.was_mirrored(home, session_id) else ""
            except host_pin.MarkersUnreadable:
                return "unknown"
        return "before" if before is None and has_history else ""

    def sent_only(self, session_id: str) -> bool:
        """A turn of the session was sent to the computer ``where`` names, which has not confirmed it yet."""
        return session_id in self._unheld

    def damaged_wait_s(self, session_id: str, home: Path) -> float:
        """How long a message of the session that would run here is still refused because the placed file was
        lost: until this gateway has been up for ``STOP_AFTER_S``. 0 when it is not."""
        up_s = self._clock() - self._started
        if self._place(home, session_id) is not None or not (home / host_pin.PLACED_DAMAGED).is_file():
            return 0.0
        return max(0.0, STOP_AFTER_S - up_s)

    def force_local(self, session_key: str, session_id: str, home: Path) -> Optional[str]:
        """``/host clear --force``: the session may run here without its pool computer's word that it left, once
        that computer has been quiet for the lease's time. The computer's name, or None for a session on none. The
        force is for that session, that computer and this handoff: ``unforce``, a placed turn and a turn of another
        session of the chat (*session_key*) end it."""
        place = self._place(home, session_id)
        if place is None:
            self._forced.pop(session_key, None)
            return None
        self._forced[session_key] = (session_id, place[1])
        return place[1]

    def unforce(self, session_key: str) -> Optional[str]:
        """Any other ``/host`` command in the chat, a refused one too, and whichever session of the chat it is
        typed in: a force given before it is for a handoff that is no longer asked for. The computer it was for,
        or None."""
        return self._forced.pop(session_key, (None, None))[1]

    # ---- the connection's asks -----------------------------------------------------------------------------------

    def _on_loop(self, call: Callable[[], Any]) -> Any:
        async def run() -> Any:
            found = call()
            return await found if asyncio.isfuture(found) else found
        return asyncio.run_coroutine_threadsafe(run(), self._loop).result(60)

    def _answer(self, process: _Process, message: dict) -> Any:
        """On the connection's reader thread: one ask of the session process, answered."""
        op = message.get("op")
        if op == "hello":
            process.refusal, process.boot = str(message.get("error") or ""), str(message.get("boot") or "")
            process.ready.set()
            return None
        if op == "hold":
            return self._on_loop(lambda: asyncio.ensure_future(self._held(process, message)))
        if op == "frame":
            return self._on_loop(lambda: self.offer(process.host, str(message.get("platform") or ""), message["action"]))
        if op == "began":
            turn = self._turns.get(message.get("turn") or "")
            if turn is not None and turn["process"] is not process:
                # Only the process a turn was sent to knows whether it began: on another's word its message is not let go.
                logger.warning("fabric session %s: a session process on %s says that a turn of another one began; ignored",
                               turn["session_id"], process.host)
                return None
            return turn["began"]() if turn is not None else None
        if op == "done":
            return self._on_loop(lambda: self._done(message))
        if op == "released":
            return self._on_loop(lambda: self._released(process.host, message))
        if op == "replaced":
            return self._on_loop(lambda: self._replaced(process, message))
        return None

    async def _held(self, process: _Process, message: dict) -> dict[str, Any]:
        """A hold of *process*, answered. A session whose hold the holder accepted is this process's: it runs a turn
        only after that, so no other process can say that the session left. Its computer is the session's place
        from then on, also when the turn that took the grant there was answered "did not start" or was stopped."""
        answer = await self.offer(process.host, str(message.get("platform") or ""), message["action"])
        home = next((key[0] for key, found in self._processes.items() if found is process), None)
        for session_id, refusal in (answer.get("held") or {}).items():
            if refusal:
                continue
            self._ran[session_id] = (process.host, process.boot)
            if session_id in self._unheld and self._unheld[session_id][1] is process:
                del self._unheld[session_id]    # it holds the session: it is its place from now on
            elif home is not None and self._where.get(session_id) != (home, process.host):
                await asyncio.to_thread(self._unasked, Path(home), session_id, process)
        return answer

    def _unasked(self, home: Path, session_id: str, process: _Process) -> None:
        """*process* holds a session that this gateway does not have on its computer. Unrecorded it would hold
        and renew for as long as it lives, with no message that asks it to leave. It is written down as the
        session's place; for a session that ran in the gateway since, it is told that the session leaves."""
        with _noting:   # with ``_here``: it reads the place again under this lock before it writes "ran here"
            here = was_placed(home).get(session_id) == RAN_HERE
            if not here:
                self._where[session_id] = (str(home), process.host)
                note_placed(home, session_id, process.host)
        if here:
            logger.info("fabric session %s: %s holds it and it ran here since; told to leave", session_id, process.host)
            _send_quietly(process, {"op": "end", "session_id": session_id})
            return
        logger.info("fabric session %s: %s holds it with no turn of this gateway; noted as its place", session_id,
                    process.host)

    def _put_back(self, session_id: str) -> None:
        """The computer a turn of *session_id* was sent to ran none: it answered so before it held the session, the
        turn never reached it, or its connection ended, and only over that connection could it hear that it holds
        the session. What this gateway remembered and what the placed file said before the turn are put back
        (models ``refusal-recorded-placed``, ``unheld-stays-placed``). On the loop; one small write."""
        _turn, process, home, (remembered, noted) = self._unheld.pop(session_id)
        if self._where.get(session_id) != (str(home), process.host) or self._ran.get(session_id) == (
                process.host, process.boot):
            return      # the session went on since: where it is now was written by what happened after this turn
        if remembered is None:
            self._where.pop(session_id, None)
        else:
            self._where[session_id] = remembered
        note_placed(home, session_id, noted)

    def _done(self, message: dict) -> None:
        for session_id, unheld in list(self._unheld.items()):
            if unheld[0] == message.get("turn"):    # also of a turn nobody waits for any more: the owner stopped it
                self._put_back(session_id)
        turn = self._turns.get(message.get("turn") or "")
        if turn is not None and not turn["done"].done():
            turn["done"].set_result(message.get("result") or {})

    def _replaced(self, process: _Process, message: dict) -> dict[str, bool]:
        """The pull on *process*'s computer is about to replace messages of the session that the conversation
        does not hold. The owner is owed that line from now, before anything is replaced (model
        ``own-tail-unsaid``). On the loop; one small write."""
        home = next((key[0] for key, found in self._processes.items() if found is process), None)
        if home is None or not message.get("session_id"):
            return {"noted": False}
        _owe(Path(home), message["session_id"], REPLACED + process.host)
        return {"noted": True}

    def _released(self, host: str, message: dict) -> None:
        waiting = self._leaving.get((host, message.get("session_id") or ""))
        if waiting is not None and not waiting.done():
            waiting.set_result(message)

    def _ended(self, process: _Process) -> None:
        """The connection is gone: every turn and move that waits on it hears so."""
        def fail() -> None:
            for key, found in list(self._processes.items()):
                if found is process:
                    del self._processes[key]
            for turn in self._turns.values():
                if turn["process"] is process and not turn["done"].done():
                    turn["done"].set_result({"failed": True, "error": f"the connection to {process.host} ended"})
            for (host, _session_id), waiting in self._leaving.items():
                if host == process.host and not waiting.done():
                    waiting.set_result({"released": False})
            for session_id, unheld in list(self._unheld.items()):
                if unheld[1] is process:
                    self._put_back(session_id)
        if not self._loop.is_closed():      # a gateway that is shutting down has nothing left that waits
            self._loop.call_soon_threadsafe(fail)

    # ---- starting a session process ------------------------------------------------------------------------------

    def _start(self, home: Path, profile: str, host: str, config: Mapping[str, Any], token: str) -> _Process:
        from agent.redact_home_files import masks_for_loop
        from hermes_cli.kanban_loop_stub import home_tar, runtime_commit
        from hermes_cli.kanban_provider_health import _usage_registry_path
        from hermes_cli.model_registry import model_meta_to_send, plugin_views_to_send, slot_view
        from hermes_constants import hermes_home_key
        import base64
        commit = runtime_commit() or ""
        env, secret_names = session_env(home)
        masks = masks_for_loop(hermes_home_key(home))     # digests only: this adds no value to what is sent
        registry = _usage_registry_path()
        fabric = config.get("fabric") or {}
        start = {"commit": commit, "profile": profile, "env": env, "secret_names": secret_names, "masks": masks,
                 "home": base64.b64encode(home_tar(home)).decode(), "slots": slot_view(),
                 "meta": model_meta_to_send(), "plugin_views": plugin_views_to_send(),
                 "registry": registry.read_text(encoding="utf-8-sig") if registry.is_file() else "",
                 "root": (fabric.get("session_host") or {}).get("root") or "",
                 "coordinator": {"url": fabric["coordinator"]["url"], "token": token}}
        try:
            proc = self._spawn(self._ssh_argv(host, commit), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        except OSError as error:
            raise HostUnavailable(f"The session process on {host} could not be started. Nothing ran.") from error
        process = _Process(host, proc, self._answer, self._ended)
        process.commit = commit
        try:
            process.send(start)
        except OSError:     # it ended before it read its start: its exit code, which the reader gets, says why
            process.close()
        logger.info("fabric session process on %s: credential digests sent: %s", host,
                    sum(map(len, masks["sizes"].values())) if masks else "none, masking is off")
        return process

    async def _process(self, home: Path, profile: str, host: str, config: Mapping[str, Any], token: str) -> _Process:
        async with self._starting:      # two first turns for one computer start one process
            process = self._processes.get((str(home), host))
            if process is None or not process.alive:
                process = await asyncio.to_thread(self._start, home, profile, host, config, token)
                self._processes[str(home), host] = process
        if not await asyncio.to_thread(process.ready.wait, HELLO_WAIT_S):
            process.close()
            self._processes.pop((str(home), host), None)
            raise HostUnavailable(f"The session process on {host} did not start. Nothing ran.")
        if process.refusal:
            self._processes.pop((str(home), host), None)
            raise HostUnavailable(f"The session process on {host} did not start: {process.refusal}. Nothing ran.")
        if not process.boot:
            process.close()
            logger.warning("fabric session process on %s ended before its hello: exit code %s, commit %s", host,
                           process.exit_code, process.commit)
            raise process.why_ended()
        return process

    async def _process_for(self, home: Path, profile: str, host: str, config: Mapping[str, Any], token: str,
                           grant: Mapping[str, Any]) -> _Process:
        """``_process`` for the turn *grant* was given for. When none started, nothing was sent: the lease goes back,
        and a missing build is said with what the owner can do about it."""
        try:
            return await self._process(home, profile, host, config, token)
        except HostUnavailable as failed:
            session_id = grant["session_id"]
            place = await asyncio.to_thread(self._place, home, session_id)
            if place is None or place[1].lower() != host.lower():
                await self._give_back(grant, config, token)
            if not isinstance(failed, NoBuild):
                raise
            here = "`/host clear` runs the chat here" if place is None else (
                f"`/host clear --force` runs the chat here once {place[1]} has been quiet for {STOP_AFTER_S:.0f} s, "
                "without the last messages it wrote there")
            raise HostUnavailable(f"{failed} {here}; or send the message again once the deploy has reached "
                                  f"{host}.") from failed

    async def _give_back(self, grant: Mapping[str, Any], config: Mapping[str, Any], token: str) -> None:
        """Release the lease of a turn that was never sent, so that the chat can go to another computer at once.

        The coordinator then asks nobody's quiet time, so it is asked here: a computer that was sent a turn of the
        session, or heard for it, within ``STOP_AFTER_S`` may still have a process at work on it that this gateway
        lost the connection to. Its lease, and one that cannot be given back, runs out by itself."""
        session_id, host = grant["session_id"], grant["host"]
        if self.quiet_s(session_id, host) < STOP_AFTER_S:
            return
        post = http_post(config["fabric"]["coordinator"]["url"], token)
        try:
            answer = await asyncio.to_thread(lambda: post(
                RELEASE_PATH, {"v": wire.VERSION, "host": host, "grants": [dict(grant)]}))
        except (OSError, ValueError) as error:
            logger.warning("fabric session %s: its lease on %s was not given back: %s", session_id, host, error)
            return
        logger.info("fabric session %s: no process started on %s; its lease was given back: %s", session_id, host, answer)

    # ---- a move ----------------------------------------------------------------------------------------------------

    async def _leave(self, session_id: str, key: Optional[tuple[str, str]] = None) -> str:
        """Tell the computer the session last ran on (*key*, else where this gateway remembers it) that it leaves,
        and wait for its lease to come back. Where it ran is kept until a turn of it runs elsewhere: a grant the
        coordinator refuses now is asked again with how long that computer has been quiet. The answer: ``"left"``
        (its rows are in the central copy, or this gateway ran it nowhere), ``"behind"`` (it stopped and keeps the
        lease: rows of it are not in the copy yet) or ``"silent"`` (it did not answer, its connection is gone, or
        the process there is not the one that ran the session: only that one is asked)."""
        key = key or self._where.get(session_id)
        if key is None:
            return "left"
        process = self._processes.get(key)
        if process is None or not process.alive or self._ran.get(session_id) != (process.host, process.boot):
            return "silent"
        waiting = self._leaving[process.host, session_id] = self._loop.create_future()
        try:
            await asyncio.to_thread(process.send, {"op": "end", "session_id": session_id})
            answer = await asyncio.wait_for(waiting, LEAVE_WAIT_S)
            logger.info("fabric session %s left %s: released=%s copied=%s", session_id, process.host,
                        answer.get("released"), answer.get("copied"))
            if "copied" not in answer or answer.get("boot", process.boot) != process.boot:
                return "silent"             # the connection ended while it was leaving, or another process answered
            return "left" if answer["copied"] else "behind"
        except (OSError, TimeoutError):
            logger.warning("fabric session %s: %s did not give it back; the coordinator's wait applies", session_id,
                           process.host)
            return "silent"
        finally:
            self._leaving.pop((process.host, session_id), None)

    async def _waits_for(self, home: Path, session_id: str, pin: str,
                         show: Optional[Callable[[str], Awaitable[Any]]], told: Optional[list[Any]] = None) -> None:
        """Beside a turn that asks the chat's computer to give it up: when the turn still waits for that computer
        after ``WAIT_LINE_AFTER_S``, *show* is given one line that says so, and how long a computer that does not
        answer is waited for. The wait is not shortened. Cancelled by the turn once it waits no more; a computer
        that said the session left is waited for no longer, and gets no line."""
        if show is None:
            return
        await asyncio.sleep(WAIT_LINE_AFTER_S)
        try:
            place = await asyncio.to_thread(self._place, home, session_id)
            if place is not None and place[1].lower() != pin.lower():
                if told is not None:    # the turn says no second line about the same wait
                    told.append(place[1])
                await show(f"(Waiting for {place[1]} to give this chat back. A computer that does not answer is "
                           f"waited for until its lease has run out: up to {SILENT_WAIT_S:.0f} s.)")
        except Exception:
            logger.warning("fabric session %s: the line that it waits was not shown", session_id, exc_info=True)

    # ---- a turn ----------------------------------------------------------------------------------------------------

    async def _here(self, session_key: str, session_id: str, home: Path, runs: bool = True) -> None:
        """The pin was cleared or the switch is off: the turn runs here, so the computer the session ran on stops
        it first, and the messages from now on are in no copy. One conversation never runs on two computers:
        until that computer says it left, the turn is refused and where it ran is kept, so the next message
        asks again. Forced (`/host clear --force`), it runs here once this holder has not heard that computer
        for the session for ``STOP_AFTER_S``: a session process stops itself 30 s after its holder's last
        answer (``HOLDER_LOST_S``). Not *runs*: the same checks for a turn that will not run, as its message was sent
        to a pool computer before. The chat is then on no computer if its own confirmed that it left, and else where
        it was, with its force."""
        place = await asyncio.to_thread(self._place, home, session_id)
        if place is not None:
            # Before the computer is asked to leave: an owed-lines file that cannot be opened holds the chat
            # where it is (``NotesUnreadable``), and nothing of the hand-over has changed.
            await asyncio.to_thread(left_silent, home, session_id)
        forced = self._forced.get(session_key)
        if forced is not None and forced[0] != session_id:      # the chat went on in another session: /new
            del self._forced[session_key]
        wait_s = await asyncio.to_thread(self.damaged_wait_s, session_id, home)
        if wait_s > 0:
            # The placed file was lost, so a gateway that restarted cannot tell whether a pool computer is in
            # a turn of this chat. A session process stops itself within ``STOP_AFTER_S`` of its holder's
            # last answer, and this gateway, the holder, has answered none it does not remember (model
            # ``damaged-file-runs-at-once``).
            raise HostUnavailable(
                f"The record of where this profile's chats ran could not be read and was moved to "
                f"{host_pin.PLACED_DAMAGED}, so this gateway cannot tell yet whether a pool computer still works "
                f"on this chat. Nothing ran. Send the message again in {wait_s:.0f} s. Deleting "
                "that file ends this wait after later restarts.")
        if place is not None:
            far = place[1]
            left = await self._leave(session_id, place)
            quiet = self.quiet_s(session_id, far)       # read after the ask: a hold it sent meanwhile counts
            is_forced = forced == (session_id, far)
            if left != "left" and not (is_forced and quiet >= STOP_AFTER_S):
                wait = (f" It is forced: {far} was last heard {quiet:.0f} s ago; send the message again in "
                        f"{STOP_AFTER_S - quiet:.0f} s." if is_forced else "")
                raise HostUnavailable(
                    f"{far} has not confirmed that it stopped this chat, and one conversation never runs on two "
                    f"computers. Nothing ran. The next message asks {far} again. An operator can force it with "
                    f"`/host clear --force`: the chat then runs here once {far} has been quiet for "
                    f"{STOP_AFTER_S:.0f} s, without the last messages it wrote there.{wait}")
            if left != "left" and not runs:
                return
            self._forced.pop(session_key, None)
            self._where.pop(session_id, None)
            self._ran.pop(session_id, None)
            self._unheld.pop(session_id, None)
            # *far* said that the session left with every row copied, and no other computer was granted since:
            # of *far* no line is owed. A line owed of a computer the owner forced the chat away from stays.
            if left == "left" and self._granted.get(session_id) in (None, far):
                await asyncio.to_thread(_owes_nothing, home, session_id, far)
        with _noting:
            if session_id in self._where:
                # A computer that kept the lease of a turn it refused showed its hold since the place was read
                # (``_unasked``, under this lock): it may run the session (model ``hold-races-here``).
                raise HostUnavailable(
                    f"{self._where[session_id][1]} showed that it holds this chat while this message was starting, "
                    "and one conversation never runs on two computers. Nothing ran. Send the message again: it "
                    "asks that computer to stop first.")
            # Also a session a pool computer was granted and never held: its process may still show a hold.
            noted = was_placed(home).get(session_id)
            if noted is not None or session_id in self._granted:
                # Read before the place is written: an owed-lines file that cannot be read owes every chat the
                # placed file still names on a pool computer, or as having left one, and "ran here" is neither.
                # One that cannot be opened holds this chat (``NotesUnreadable``); a chat that was never on a
                # pool computer (never placed, or ``FRESH``) is owed nothing, and does not open the file. What
                # is owed is said by the caller, with the turn that runs here, and is owed until that message
                # was delivered (``all_owed``, ``said``; models ``gateway-reply-drops-warning``,
                # ``line-used-up-undelivered``).
                if noted not in (None, FRESH):
                    left_silent(home, session_id)
                if runs:
                    note_placed(home, session_id, RAN_HERE)
                elif place is not None:
                    note_placed(home, session_id, LEFT)

    async def _leaves_for(self, home: Path, session_id: str, pin: str) -> Optional[tuple[str, str]]:
        """The move of a turn pinned to *pin*: the computer the session is on, when it is another one, is told that
        the session leaves. Where the session was, (profile home, computer), or None."""
        was = await asyncio.to_thread(self._place, home, session_id)
        if was is None or was[1].lower() == pin.lower():
            return was
        # A computer a turn was only sent to, and that never held the session, wrote nothing of it. One the
        # session was on before that turn did (model: the design broke on this with 1 fault).
        sent_only = self._unheld.get(session_id)
        wrote = sent_only is None or was[1] in ((sent_only[3][0] or ("", ""))[1], sent_only[3][1])
        left = await self._leave(session_id, was)
        if left == "behind":
            raise HostUnavailable(
                f"The last messages of this chat on {was[1]} have not reached the central copy, so {pin} would "
                f"answer without them. Nothing ran. Send the message again in a minute; if this repeats, the "
                f"sync loop on {was[1]} is not running. `/host {was[1]}` keeps the chat there.")
        # Owed until a reply said it: the first turn on the new computer may never start.
        if left == "silent" and wrote:
            await asyncio.to_thread(_owe, home, session_id, was[1])
        if left == "left":      # written down before the new computer is asked for: that one may never start,
            # and a gateway that restarts must not count the old one as silent (model `move-forgets-leave`)
            self._where.pop(session_id, None)
            self._ran.pop(session_id, None)
            self._unheld.pop(session_id, None)
            await asyncio.to_thread(note_placed, home, session_id, LEFT)
            if self._granted.get(session_id) in (None, was[1]):
                await asyncio.to_thread(_owes_nothing, home, session_id, was[1])
        return was

    async def _write_place(self, home: Path, session_id: str, host: str, grew: Callable[[], bool]) -> None:
        """The one place where a computer a turn is sent to is written down as the chat's place: the last step
        before the send, on every path that sends one. Under ``host_pin.mirror_lock``, which a delivery into the
        chat's transcript holds around its marker and its message, a chat that was never on a pool computer is
        looked at once more: a delivery since the hand-over began (the wait for the grant alone can be ten
        minutes) is history that no copy has, and the turn is refused (models ``delivery-in-the-grant-wait``,
        ``new-hides-mirrored``). A delivery after this finds the computer's name, and is owed a line
        (``host_pin.writing_outside_a_turn``).

        One worker thread takes the lock, looks, writes and lets the lock go: the loop is never needed to free
        it, so a delivery that waits for it cannot stop the gateway. A stop that lands meanwhile withdraws a
        write that has not begun and puts back one that was made, before it is answered: the file then never
        names a computer that is sent nothing. The next place a stop can land is the send, which it can
        withdraw. A lock that stays busy for ``PLACE_WAIT_S`` refuses the turn: nothing was sent."""
        gate, wrote = threading.Lock(), []      # ``wrote``: [withdrawn] or [what the file said before *host*]

        def place() -> bool:
            with host_pin.mirror_lock(home, PLACE_WAIT_S):
                before = was_placed(home).get(session_id)
                history = before in (None, FRESH) and (self._mirrored(home, session_id) or grew())
                with gate:
                    if not wrote:
                        note_placed(home, session_id, None if history else host)
                        wrote.append((history, before))
                return history

        placing = self._loop.run_in_executor(None, place)
        try:
            history = await asyncio.shield(placing)
        except asyncio.CancelledError:
            with gate:      # held by the worker for one small write at most, never while it waits for the lock
                made = wrote[0] if wrote else None
                wrote.append(None)
            if made is not None and not made[0]:
                try:
                    note_placed(home, session_id, made[1])
                except OSError as error:
                    logger.error("fabric session %s: %s stays noted as its place after a stop: %s", session_id,
                                 host, error)
            raise
        except NotesUnreadable:
            raise
        except OSError as error:
            raise _unwritten(error) from error
        if history:     # it has history and was never placed
            raise HostUnavailable(_ran_here_line("before it was pinned"))

    def _asked(self, post: Callable[[str, dict[str, Any]], Any], body: dict[str, Any], pin: str, why: list[str],
               told: list[Any], show: Optional[Callable[[str], Awaitable[Any]]], wait_s: float) -> dict[str, Any]:
        """The grant the coordinator gave for *body*. Refused, the ask raises as ``host_pin.admit`` expects, with the
        coordinator's reason in ``why[0]``, which *show* gives the chat unless the turn told it of its wait already
        (*told*).

        A coordinator that has no row of the chat names no holder whose quiet time it could be told, and it grants
        only with this holder's word that it has heard NO computer on the chat: a coordinator new to the allocator
        role cannot know of one that still runs it. So a refusal that names no holder is answered at once with
        that word, in *body* from then on. Without it a chat never got its first lease. A gateway that started less
        than 45 s ago is refused until it has run that long. An ask that carried a quiet time is not asked again."""
        session_id = body["session_id"]
        while True:
            try:
                return post(GRANT_PATH, body)["grant"]
            except urllib.error.HTTPError as refused:
                said = refused.read()[:2000]
                if refused.code == 409 and "holder_quiet_s" not in body and _no_row(said):
                    body["holder_quiet_s"] = round(self.quiet_s(session_id), 3)
                    continue
                named = _holder_named(said)
                if named:   # a gateway that restarted learns the holder from the refusal; the next ask answers it
                    self._granted[session_id] = named
                logger.info("fabric session %s: no grant on %s yet: %s", session_id, pin,
                            said[:300].decode(errors="replace"))
                if refused.code in (401, 403):
                    # Not "not yet": the coordinator does not know this gateway's token, and a wait of
                    # ``PIN_WAIT_S`` with nothing said would end the same way.
                    raise host_pin.PinAskRefused(
                        f"The coordinator refused this gateway's request to run the chat on {pin} "
                        f"(HTTP {refused.code}): the profile's FABRIC_COORDINATOR_TOKEN (or the file its "
                        "`fabric.coordinator.token_file` names) is missing or is not the coordinator's "
                        "`session-lease` token. Nothing ran. `/host clear` runs the chat here."
                    ) from refused
                why[0] = _reason(said)
                if why[0] and show is not None and not told:
                    # Within seconds, not after the whole wait: the chat reads that the coordinator said no, and
                    # why. Once a turn; the asks go on.
                    told.append(pin)
                    asyncio.run_coroutine_threadsafe(_shown(show, session_id, (
                        f"(The coordinator has not given this chat to {pin} yet: {why[0]}. It is asked again, "
                        f"for up to {wait_s:.0f} s in all.)")), self._loop)
                raise

    async def _admitted(self, session_id: str, pin: str, ask: Callable[[Mapping[str, Any]], Any], wait_s: float,
                        cancelled: Callable[[], bool], why: list[str]) -> dict[str, Any]:
        """``host_pin.admit`` for the pinned turn, off the loop. A wait that ends while the coordinator still
        refuses ends on the coordinator's reason (``GrantRefused``): the computer was never asked."""
        try:
            return await asyncio.to_thread(lambda: host_pin.admit(
                {"session_id": session_id}, pin, ask, wait_s=wait_s, cancelled=cancelled))
        except host_pin.PinnedHostUnavailable as unanswered:
            if not why[0]:
                raise
            raise GrantRefused(pin, why[0]) from unanswered

    async def _send_turn(self, send: _Once, host: str, turn: Mapping[str, Any], on_sent: Callable[[], Any]) -> None:
        """Send *turn* to *host*, or raise with the place that was written for it put back: the connection
        ended (``HostUnavailable``), or the run stopped being current while the turn waited, for the lock its
        place is written under or for a thread (``PinWaitCancelled``). The computer was sent nothing then.

        *on_sent* runs on the send's own thread: a stop of the turn ends this wait and not the thread, so no stop
        comes between the two."""
        session_id = turn["session_id"]

        def out(message: Mapping[str, Any]) -> bool:
            if not send(message):
                return False
            try:
                on_sent()
            except Exception:   # health: allow BLE001 -- the turn is out: this is no failure of its send
                logger.exception("fabric session %s: what follows the send of its turn failed", session_id)
            return True
        try:
            if await asyncio.to_thread(out, turn):
                return
        except OSError as error:
            if session_id in self._unheld:
                self._put_back(session_id)
            raise HostUnavailable(f"The connection to {host} ended before the turn was sent. Nothing ran.") from error
        if self._unheld.get(session_id, ("",))[0] == turn["turn"]:
            self._put_back(session_id)
        raise host_pin.PinWaitCancelled(f"stopped before the turn was sent to {host}")

    async def run(self, config: Mapping[str, Any], store: Any, session_key: str, *, home: Path, profile: str,
                  session_id: str, message: Any, context_prompt: str = "", platform: str = "",
                  chat: Optional[Mapping[str, str]] = None, token: str = "", has_history: bool = False,
                  cancelled: Callable[[], bool] = lambda: False, wait_s: float = host_pin.PIN_WAIT_S,
                  pin: Optional[str] = None, grew: Callable[[], bool] = lambda: False,
                  show: Optional[Callable[[str], Awaitable[Any]]] = None,
                  on_sent: Callable[[], Any] = lambda: None, on_began: Callable[[], Any] = lambda: None,
                  deliveries: Collection[Mapping[str, Any]] = (), runs_here: bool = True) -> Optional[dict[str, Any]]:
        """Run one turn on the session's pinned computer. None when the turn is not placed (the switch is off, or no
        pin is in force): the caller runs it here, as today. Raises ``host_pin.PinnedHostUnavailable`` or
        ``HostUnavailable`` when the pinned computer cannot take it, and ``NotesUnreadable`` when the hand-over's
        files cannot be opened; nothing ran then. *pin* is the pin the caller already read and checked the profile
        against ("" for none); without it the pin is read here. *grew*: whether the gateway's transcript of the
        chat holds more messages now than when *has_history* was read. What the reply owes the owner is in
        ``owed``, and stays owed until a message that carried it was delivered (``said``). *show*: shows the chat
        a line while the turn waits (``_waits_for``). *on_sent*: called once the turn was sent, on the thread that
        sent it (it may block) and before its end is waited for: from then on the computer may hold the message,
        whatever becomes of this gateway or of the wait for this turn. *on_began*: called on the connection's
        reader thread once the computer wrote down that the turn's messages began there, which can be before
        *on_sent* has returned. A turn that ends without it began nothing new.
        *deliveries*: the messages *message* is made of (``fabric.session.deliveries``), with ids the caller gives
        again after a restart. The computer runs an id once: a message it began before is left out of the turn, and a
        turn of nothing else answers ``already_ran`` (``fabric.session.host``). *runs_here*: whether the caller runs
        a turn that is not placed; one it will not run leaves the chat as one that can be placed again."""
        on = host_pin.sessions_mode(config) == host_pin.FABRIC
        if pin is None:
            pin = await asyncio.to_thread(lambda: host_pin.resolve(store, session_key, config).host) if on else ""
        await _looked(home, session_id)
        if not pin:
            waits = asyncio.ensure_future(self._waits_for(home, session_id, "", show))
            try:
                await self._here(session_key, session_id, home, runs_here)
            finally:
                waits.cancel()
            await _late(config, home, session_id, "")
            return None
        self._forced.pop(session_key, None)     # a force is for the handoff it was given for: a placed turn ends it
        before = was_placed(home).get(session_id)
        if before not in (None, FRESH):
            # Before anything of the turn, also one pinned to the computer the chat is on: an owed-lines file
            # that cannot be opened holds the chat while nothing ran (``NotesUnreadable``). After the turn it is
            # too late to refuse. Only a chat that was on a pool computer is owed anything: a new one, or one
            # pinned before its first message (``FRESH``), is not held for a file that holds nothing of it.
            await asyncio.to_thread(left_silent, home, session_id)
        if session_id not in self._where and (before == RAN_HERE or (before is None and has_history)):
            raise HostUnavailable(_ran_here_line(
                "since it last ran on a pool computer" if before == RAN_HERE else "before it was pinned"))
        self._holder(config)
        earlier = self._in_chat.get(session_key)
        if earlier not in (None, session_id) and earlier in self._where:
            # After /new or a reset the chat's earlier session still holds it on its computer, and the holder gives a
            # chat to one session: that one leaves first.
            # A leave it confirms is written down: this gateway forgets the process, and a session the placed file
            # still named would count as on a silent computer when it is resumed (model `new-forgets-leave`).
            # Until it confirms, the process is remembered: a resumed session asks it again (`new-forgets-runner`).
            (earlier_home, earlier_host), left = self._where[earlier], await self._leave(earlier)
            if left == "left":
                del self._where[earlier]
                self._ran.pop(earlier, None)
                self._unheld.pop(earlier, None)
                await asyncio.to_thread(note_placed, Path(earlier_home), earlier, LEFT)
                if self._granted.get(earlier) in (None, earlier_host):
                    await asyncio.to_thread(_owes_nothing, Path(earlier_home), earlier, earlier_host)
        self._in_chat[session_key] = session_id
        told: list[Any] = []    # the one line this turn showed the chat about its wait, once it did
        waits = asyncio.ensure_future(self._waits_for(home, session_id, pin, show, told))
        try:
            was = await self._leaves_for(home, session_id, pin)
            post = http_post(config["fabric"]["coordinator"]["url"], token)
            asked_at, why = [self._clock()], [""]     # why: the coordinator's reason for its last "no"

            def ask(request: Mapping[str, Any]) -> Optional[dict[str, Any]]:
                asked_at[0], why[0] = self._clock(), ""
                body = {"session_id": session_id, "host": request["pin"], "chat": chat is not None}
                # The coordinator moves a chat only with this holder's word on how long it has not heard the computer
                # the COORDINATOR has as holder. That one is whom it last granted, which is not always where the
                # session ran: a computer that took the grant and never held the session is on no record here, and
                # without its quiet time no other computer is ever granted (model ``quiet-of-the-place-only``).
                holder = self._granted.get(session_id) or (was[1] if was is not None else None)
                if holder and holder.lower() != pin.lower():
                    body["holder_quiet_s"] = round(self.quiet_s(session_id, holder), 3)
                grant = self._asked(post, body, pin, why, told, show, wait_s)
                self._granted[session_id] = grant["host"]
                return {"host": grant["host"], "grant": grant}

            # By the pin the handoff above was decided for: one read again here could name another computer, or none.
            placed = await self._admitted(session_id, pin, ask, wait_s, cancelled, why)
        finally:
            waits.cancel()     # the grant is in, or the turn is refused: it waits for that computer no more
        host, grant = placed["host"], placed["grant"]
        process = await self._process_for(home, profile, host, config, token, grant)
        if cancelled():     # stopped while the process started: nothing was sent, and nothing is sent now
            raise host_pin.PinWaitCancelled(f"stopped before the turn was sent to {host}")
        turn_id = uuid.uuid4().hex
        done: asyncio.Future[dict[str, Any]] = self._loop.create_future()
        before_it = None
        if self._ran.get(session_id) != (host, process.boot):
            # The computer may run the session from the moment the turn is sent, so it is written down as its
            # place now. Until this holder took its hold for the session that is a guess, and what was known
            # before is kept to be put back (``_put_back``). A second turn in flight keeps the first one's.
            before_it = self._unheld[session_id][3] if session_id in self._unheld else (
                self._where.get(session_id), (await asyncio.to_thread(was_placed, home)).get(session_id))
        # Before anything of this turn is remembered: a place that cannot be written leaves the chat where it was.
        await self._write_place(home, session_id, host, grew)
        turn = self._turns[turn_id] = {"done": done, "reply": "", "process": process, "host": host,
                                       "session_id": session_id, "began": on_began}
        if before_it is not None:
            self._unheld[session_id] = (turn_id, process, home, before_it)
        self._where[session_id] = (str(home), host)
        stop = {"op": "stop", "turn": turn_id, "session_id": session_id}
        self._sent_at[session_id, host] = self._clock()
        send = _Once(process.send, cancelled)
        try:
            await self._send_turn(send, host, {
                "op": "turn", "turn": turn_id, "session_id": session_id, "grant": grant,
                "grant_age_s": self._clock() - asked_at[0], "message": message, "context_prompt": context_prompt,
                "platform": platform, "chat": dict(chat) if chat is not None else None,
                "has_history": has_history, "deliveries": [dict(delivery) for delivery in deliveries]}, on_sent)
            while not done.done():
                await asyncio.wait({done}, timeout=1.0)
                if stop and not done.done() and cancelled():    # the run is no longer current: /stop, /new
                    sent, stop = stop, {}
                    try:
                        await asyncio.to_thread(process.send, sent)
                    except OSError:     # the turn was sent and may have run: the turn ends as its connection did
                        self._ended(process)
            result = done.result()
        except asyncio.CancelledError:      # the wait itself was cancelled: the far turn must not go on alone
            if send.withdraw():
                # Stopped before the turn was sent: the computer was sent nothing, so it is not the session's
                # place, and what the file said before is put back (model ``stop-leaves-place``).
                if self._unheld.get(session_id, ("",))[0] == turn_id:
                    self._put_back(session_id)
            elif stop:
                self._loop.run_in_executor(None, _send_quietly, process, stop)
            raise
        finally:
            del self._turns[turn_id]
        frame = result.get("frame") or {}
        if frame and not frame.get("success"):
            logger.warning("fabric session %s: the reply from %s was refused: %s", session_id, host, frame.get("error"))
        if not result.get("failed"):    # a turn that failed may not have pulled: the next one asks, and says
            await _late(config, home, session_id, host)
        owed = await _owed_after(home, session_id, host)
        return {**result, "host": host, "epoch": grant["epoch"], "final_response": turn["reply"],
                "left_silent": silent_hosts(owed), "owed_line": owed_line(owed), "owed": owed}

    def close(self) -> None:
        for process in list(self._processes.values()):
            process.close()
