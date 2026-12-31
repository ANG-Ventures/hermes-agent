"""A session comes to this computer from the central copy: the pull that a move begins with (fabric spec v2.1, 4.2).

``pull_session`` makes the copy's conversation this store's whole record of the session, summary tree included, and
then notes the position it was read at. The sync loop reads that note (``pulled``): the first push of the new epoch names it
as the copy its history was built on, which the receiver asks of an epoch that starts on a history it holds.

The caller holds the session's lease at the new epoch before it pulls, and binds no engine to the session until the
pull has returned.

``home_lock`` is the one lock of a profile home between the pull and the sync loop, which is another process: the pull
holds it from its check to its note, the loop around each session it reads and pushes. ``arrive`` is what a session
host calls when a turn starts: it pulls when the lease's epoch is not the one the session last ran under here.

**A pull replaces only rows the receiver has.** The loop writes, per session and under the lock, the version of the
store through which the receiver has acknowledged its rows and their summary tree (``acked``). A pull into a home that
holds rows past that version raises ``UnpushedRows`` and changes nothing: the loop sends them first, under the grant
this computer held last, and the receiver files them beside the conversation. ``arrive`` waits ``UNPUSHED_WAIT_S`` for
that, and reads the copy again when the loop acknowledged anything between its read and the pull's lock. A store that
stamps no versions is copied by no loop, and is not checked: only that answer of the store (``SessionCopyUnprepared``)
reads as "nothing unsent". A store that is damaged, or fails any other way, raises, and the pull replaces nothing.

**A pull that dies** leaves one of three states. Before its rows are committed: the rows and the tree an earlier stay
left. After them and before the tree's commit: the copy's rows with the old tree. After both and before the note: the
copy's rows and its tree. In none is there a note of this pull, and the loop pushes a later epoch only on a note of the
epoch the copy is at (``SyncLoop._locate``), so it holds the session back and nothing goes over the copy. While the session is in
``PULLING_FILE`` the loop does not push it at all (``pulling``): the grant in force may still be the one this computer
held last, under which the receiver would take the half-pulled rows. The epoch was
not recorded as arrived, so no engine is bound to the session here until the next ``arrive`` has pulled again. That
pull finds the session in ``PULLING_FILE`` and asks the store which state it is (``_replaced``). Rows that were not
replaced are this computer's, and are checked like those of any pull. Of rows that were, the ones the copy has are the
dead pull's own and are replaced together with the tree; one it lacks was written here since, and is kept behind them.

**A pull says what it replaces that the conversation does not hold.** Acknowledged is not merged: rows this
computer pushed after the session had moved are filed beside the conversation (a tail), and no pull returns a tail.
Before such rows are replaced, ``replaces`` is called with how many there are: the session host tells the chat's
holder, so that the next reply says so (model ``own-tail-unsaid``). When it raises, nothing is replaced.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

from fabric.contracts import wire
from persistence import Conflict
from persistence.core.admin import AdminUnsupported, SessionCopyUnprepared
from persistence_assembly import open_profile_repair, profile_scope

logger = logging.getLogger(__name__)

try:
    import fcntl
except ImportError:     # Windows: no session host runs there, so no pull ever contends with its loop
    fcntl = None  # type: ignore[assignment]

#: In a profile home, beside its state.db: session id -> the ``copy_position`` its history here was imported at.
PULLED_FILE = "fabric-pulled.json"
#: session id -> the lease epoch the session last ran under in this home.
ARRIVED_FILE = "fabric-arrived.json"
LOCK_FILE = "fabric-pull.lock"
#: A file per session (named by the id's SHA-256): the version of the store here through which the receiver has
#: acknowledged the session's rows. The sync loop writes it, a pull reads it.
SENT_DIR = "fabric-sent"
#: The ids of the sessions whose pull began here and has not finished.
PULLING_FILE = "fabric-pulling.json"
#: How many sessions ``PULLED_FILE`` keeps, the newest. A session's note is read until its first push of the new
#: epoch is acknowledged, seconds after the pull.
KEEP_PULLED = 1000
#: How long ``arrive`` waits for the loop to send rows of the session that this home still holds unsent.
UNPUSHED_WAIT_S = 60.0


class UnpushedRows(RuntimeError):
    """This home holds rows of the session that the receiver has not acknowledged. The pull replaced nothing."""


@contextmanager
def home_lock(home: Path, *, pulls: bool = False) -> Iterator[None]:
    """Held by one process at a time for *home*: a pull, or the sync loop's read and push of one session. A loop that
    may only read *home* takes the lock on the file a session host made there (``prepare``); where there is none, no
    session host runs on this home and nothing pulls into it. A pull (*pulls*) replaces rows, and never goes on
    without the lock: a lock file it cannot open raises ``OSError``."""
    if fcntl is None:
        yield
        return
    try:
        held = open(home / LOCK_FILE, "a+b")
    except OSError:
        if pulls:
            raise
        try:
            held = open(home / LOCK_FILE, "rb")
        except OSError:
            yield
            return
    with held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


def _read(home: Path, name: str = PULLED_FILE) -> dict[str, Any]:
    try:
        return json.loads((home / name).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def pulled(home: Path, session_id: str) -> Optional[Mapping[str, Any]]:
    """The position *session_id*'s history in *home* was imported at; None for a session that was not pulled."""
    return _read(home).get(session_id)


def pulling(home: Path, session_id: str) -> bool:
    """Whether a pull of *session_id* into *home* began and has not finished. The sync loop, holding ``home_lock``,
    pushes nothing of such a session: its rows are half the copy's, and the grant in force may be an older one."""
    return session_id in _read(home, PULLING_FILE)


def _note(home: Path, session_id: str, value: Any, name: str = PULLED_FILE, keep: Optional[int] = None) -> None:
    """Set *session_id*'s value in the file *name*, newest last; None removes it. *keep*: how many it holds."""
    held = _read(home, name)
    held.pop(session_id, None)
    if value is not None:
        held[session_id] = value
    for old in list(held)[:-keep] if keep else ():
        del held[old]
    fresh = home / (name + ".new")
    fresh.write_text(json.dumps(held), encoding="utf-8")
    os.replace(fresh, home / name)


def _sent_file(home: Path, session_id: str) -> Path:
    return home / SENT_DIR / hashlib.sha256(session_id.encode()).hexdigest()


def _acked(home: Path, session_id: str) -> int:
    try:
        return int(_sent_file(home, session_id).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0


def acked(home: Path, session_id: str, version: int) -> None:
    """The sync loop, holding ``home_lock``: the receiver has acknowledged *session_id*'s rows here through
    *version* (0: none of them, or the loop cannot tell)."""
    if _acked(home, session_id) == version:
        return
    path = _sent_file(home, session_id)
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        fresh = path.with_name(path.name + ".new")
        fresh.write_text(str(version), encoding="utf-8")
        os.replace(fresh, path)
    except OSError as error:    # a home the loop may only read: a pull into it then finds nothing acknowledged
        logger.debug("%s: the acknowledged version of %s was not written: %s", home, session_id, error)


def _unpushed(home: Path, admin: Any, session_id: str) -> bool:
    """Whether *home*'s store holds rows of the session past the version the receiver has acknowledged."""
    sent = _acked(home, session_id)
    try:
        with admin.session_copy_reader(()) as reader:
            delta = reader.session_delta(session_id, after=sent, max_bytes=1)
    except SessionCopyUnprepared:   # the store stamps no versions: no loop copies it, there is nothing to wait for
        return False
    return delta is not None and delta.version > sent


def _replaced(home: Path, admin: Any, copy: Mapping[str, Any]) -> Optional[list[dict[str, Any]]]:
    """After a pull of *copy*'s session that died: None when it had not replaced the rows here, else the messages here
    that *copy* lacks, which were written since. A pull begins only on rows that are all acknowledged, and the rows it
    puts in are new to the store: while one acknowledged row is left, nothing was replaced."""
    session_id = copy["session"]["id"]
    try:
        with admin.session_copy_reader(()) as reader:
            delta = reader.session_delta(session_id, after=_acked(home, session_id))
    except SessionCopyUnprepared:   # nothing here says which rows are whose, and no loop would send them
        return []
    if delta is None or delta.held:
        return None
    held = {row.get("message_uid") for row in copy["messages"]}
    return [row for _, _, row in delta.rows if row.get("message_uid") not in held]


def _beside(home: Path, admin: Any, copy: Mapping[str, Any]) -> int:
    """How many messages of *copy*'s session the store here holds that *copy*'s conversation does not. A message
    both hold can be one of them: this computer wrote it again after the session had moved, and the receiver filed
    that write. *copy* names what it filed (``filed``: ``[epoch, rows]`` per tail, from the session host), and the
    rows filed under the epoch the session last ran under here are this computer's."""
    session_id = copy["session"]["id"]
    last = _read(home, ARRIVED_FILE).get(session_id)
    filed = sum(rows for epoch, rows in copy.get("filed") or () if epoch == last)
    try:
        with admin.session_copy_reader(()) as reader:
            delta = reader.session_delta(session_id, after=0)
    except SessionCopyUnprepared:   # the store stamps no versions: no loop copied it, and nothing of it was filed
        return 0
    held = {row.get("message_uid") for row in copy["messages"]}
    return max(filed, sum(row.get("message_uid") not in held for _, _, row in delta.rows) if delta is not None else 0)


def arrive(home: Path, session_id: str, epoch: int, read_copy: Callable[[str], Optional[Mapping[str, Any]]], *,
           profile_name: str, wait_s: float = UNPUSHED_WAIT_S,
           replaces: Optional[Callable[[int], None]] = None) -> bool:
    """Make *home* ready to run *session_id* under lease epoch *epoch*; whether its conversation was pulled.

    The same epoch as last time: nothing, the store here is the conversation (the coordinator raises the epoch only
    when the computer changes). Another epoch: the session ran elsewhere since, or never ran here, so the copy
    (``read_copy(session_id)``, None when the central store has none) replaces what is here. The epoch is recorded
    only after the pull returned. Rows here that the loop has not sent are waited for *wait_s*, then ``UnpushedRows``
    is raised and nothing is replaced. *replaces*: ``pull_session``'s."""
    if _read(home, ARRIVED_FILE).get(session_id) == epoch:
        if not pulling(home, session_id):
            return False
        with home_lock(home, pulls=True):   # the pull recorded the epoch and died before its last step: the mark goes
            _note(home, session_id, None, PULLING_FILE)
        return True
    deadline = time.monotonic() + wait_s
    while True:
        # Read again after each wait: the rows the loop sent meanwhile may have gone into the copy itself.
        sent = _acked(home, session_id)
        copy = read_copy(session_id)
        try:
            if copy is not None:
                pull_session(home, copy, profile_name=profile_name, epoch=epoch, acked_at_read=sent,
                             replaces=replaces)
            else:
                _note(home, session_id, epoch, ARRIVED_FILE)
            break
        except UnpushedRows:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1.0)
    return copy is not None


def pull_session(home: Path, copy: Mapping[str, Any], *, profile_name: str, epoch: Optional[int] = None,
                 acked_at_read: Optional[int] = None,
                 replaces: Optional[Callable[[int], None]] = None) -> Mapping[str, Any]:
    """Import *copy* (the receiver's answer to ``session``, ``CentralReads.pull``'s value) into *home*; the position
    it was read at. The rows and usage an earlier stay of the session left in *home* are replaced: the copy is the
    conversation. ``UnpushedRows`` when some of them were never sent. The session row itself stays, with what hangs
    on it here (child sessions, bindings). A copy with a summary tree gets *home*'s ``lcm.db`` made when there is
    none. *epoch* (``arrive``'s) is recorded as arrived before the mark that the pull began is cleared: a pull whose
    epoch could not be recorded is still known as this pull's own, and the next one replaces its rows.
    *acked_at_read* (``arrive``'s) is the version acknowledged when *copy* was read: another one now means the loop
    sent rows since, which *copy* may lack, and is ``UnpushedRows`` too. *replaces* is called, before anything is
    replaced, with the number of messages here that *copy*'s conversation does not hold; not for a pull that
    finishes a dead one, which has called it."""
    session_id, position, tree = copy["session"]["id"], copy["position"], copy.get("lcm")
    admin = open_profile_repair(profile_scope(home=home), read_only=False)
    if isinstance(admin, AdminUnsupported):
        raise ValueError(f"{home}: the {admin.backend_kind} store takes no moved session")
    with home_lock(home, pulls=True):
        resumed = session_id in _read(home, PULLING_FILE)
        late = _replaced(home, admin, copy) if resumed else None
        if late is None and (
                _unpushed(home, admin, session_id) or acked_at_read not in (None, _acked(home, session_id))):
            _note(home, session_id, None, PULLING_FILE)     # of a dead pull that replaced nothing: the loop may send them
            raise UnpushedRows(f"{home} holds rows of {session_id} that its sync loop had not sent when the copy was read")
        if replaces is not None and not resumed:
            beside = _beside(home, admin, copy)
            if beside:
                replaces(beside)
        _note(home, session_id, True, PULLING_FILE)
        messages = [wire.row_from_wire(row) for row in copy["messages"]] + (late or [])
        payload = {name: value for name, value in copy.items() if name not in ("position", "lcm", "filed")}
        payload.update(session=wire.row_from_wire(copy["session"]), messages=messages,
                       usage=[wire.row_from_wire(row) for row in copy.get("usage") or ()])

        def put() -> None:
            try:
                admin.import_moved_session(payload, profile_name=profile_name, replace=True)
            except Conflict as exc:  # the session was written to here while the copy went in, and nothing was replaced
                if late is None:  # the loop may send what was written: the next pull asks for it again
                    _note(home, session_id, None, PULLING_FILE)
                raise UnpushedRows(f"{home}: {session_id} was written to while its copy was imported") from exc
        if tree is not None or (home / "lcm.db").exists():
            from plugins.context_engine.lcm.session_move import (
                import_session_tree, make_store, renumber_live_summaries)
            if not (home / "lcm.db").is_file():
                make_store(home)

            def rows(numbers: dict[int, int]) -> None:
                payload["messages"] = renumber_live_summaries(messages, numbers)
                put()
            # A copy with no tree still takes the place of one an earlier stay left here. The tree is committed after
            # the rows are: rows the store refuses leave the old rows with the tree their headings name.
            tree = tree or {"messages": [], "nodes": [], "lifecycle": None, "files": {}}
            import_session_tree(home / "lcm.db", home / "lcm-large-outputs", {"session_id": session_id, **tree},
                                then=rows)
        else:
            put()
        # After the rows: until it is there the loop holds the session back.
        _note(home, session_id, position, keep=KEEP_PULLED)
        if epoch is not None:
            _note(home, session_id, epoch, ARRIVED_FILE)
        _note(home, session_id, None, PULLING_FILE)
    return position
