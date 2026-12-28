"""The loop that keeps the central copy of a computer's conversations current.

It reads which sessions were written (``SessionCopyReader``, by a version per row), and pushes what the copy lacks:

* a session is pushed when its turn ends, and while a turn runs often enough that no row waits more than ``WITHIN_S``;
* a receiver that gave no answer is asked each round whether it answers again (``answering``), and what waits goes
  then, not ``WITHIN_S`` after the push that failed: a computer whose link was cut holds rows no copy has, and may be
  gone seconds after the link is back;
* every ``SWEEP_S`` each session's version is compared with the one the receiver acknowledged, and what is behind is
  offered again, one batch at a time between the live sessions;
* a push carries the rows written since the last acknowledged version. The whole session goes only when the copy holds
  none of it, when a row was deleted, when its epoch is new, when the receiver answers ``resend``, or when the store or
  the receiver was put back to an earlier state than the last push;
* the order inside a push: the rows, oldest first, cut into batches of ``CHUNK_BYTES``; with the last of them the
  LCM summary tree when a compaction is among the rows. LCM writes its nodes before the store archives the rows they
  stand for, so a copy that holds a compaction is sent the tree that goes with it in the same transaction. A tree
  that cannot be read then is owed: the rows go without it and each sweep tries again.

Nothing here is on the path of a reply: the loop is its own process, opens the store read-only, and a receiver that
does not answer only leaves sessions waiting.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import logging
import time
import urllib.error
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from functools import partial
from itertools import islice
from pathlib import Path
from typing import Any, Optional

from fabric.contracts import wire
from fabric.receiver.service import MAX_BODY_BYTES, call
from persistence import PersistenceError
from persistence.core.admin import (
    ProfileRepairAdmin, SessionCopyDelta, SessionCopyMarks, SessionCopyReader, SessionCopyWentBack,
)

from .state import Sent, SyncState
from .tree import next_piece

logger = logging.getLogger(__name__)

WITHIN_S = 15.0         # spec 4.4: a row is in the copy within 15 s of being written
_AHEAD_S = 3.0          # of which this much is kept for the tick, the read and the push itself
SWEEP_S = 300.0
TICK_S = 1.0
CHUNK_BYTES = 8 * 1024 * 1024
_SLOWEST_BYTES_PER_S = 2 * 1024 * 1024      # how long a big batch may take before the receiver counts as silent
_ASK_S = 3.0            # how long the ask "does the receiver answer again" waits: a new connection is tried each round

#: ``send(call name, arguments, body size) -> the answer``; OSError when there is none.
Send = Callable[[str, Mapping[str, Any], int], Any]
#: ``before_push(session id) -> its carry manifest``, or None for an empty one. Card FAB-L1's hook.
BeforePush = Callable[[str], Optional[dict[str, Any]]]
#: ``leases(session id) -> the grant it is pushed under``, or None: this computer holds no grant for it, and it waits.
Leases = Callable[[str], Optional[Mapping[str, Any]]]
#: ``pulled(session id) -> the copy_position its history here was imported at`` (``pull.pulled``), or None.
Pulled = Callable[[str], Optional[Mapping[str, Any]]]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def single_writer(host: str, key_id: str, key: bytes, now_ms: Callable[[], int] = _now_ms) -> Leases:
    """Leases for stores only this computer writes, until the coordinator grants them: epoch 1 for every session (the
    contract has no epoch 0), signed here with the fleet key."""
    def lease(session_id: str) -> Mapping[str, Any]:
        return wire.sign_grant({"session_id": session_id, "host": host, "epoch": 1, "expires_at_ms": now_ms() + 60_000,
                                "coordinator_epoch": 1, "held_until_ms": 0, "hold_reason": ""}, key_id, key)
    return lease


def granted(path: Path, otherwise: Leases = lambda _session_id: None) -> Leases:
    """Leases from the file the lease client keeps (``LeaseClient``'s ``grants_file``), read at each push: the
    coordinator's grant of a session this computer holds, or held last (its late rows go under that one, and the
    receiver files them if another computer holds it now), and *otherwise*'s answer for any other session. *path*
    may be a directory: each lease client on this computer (one per profile's session process) keeps its own
    ``<profile>.json`` in it, and a session is in at most one of them with the highest epoch."""
    def lease(session_id: str) -> Optional[Mapping[str, Any]]:
        held: Optional[Mapping[str, Any]] = None
        for file in sorted(path.glob("*.json")) if path.is_dir() else (path,):
            try:
                found = json.loads(file.read_text(encoding="utf-8")).get(session_id)
            except FileNotFoundError:   # the lease client has not held a session yet
                continue
            except ValueError as error:     # one profile's file is not JSON: the other profiles' sessions still go
                logger.warning("the grants file %s cannot be read and is skipped: %s", file, error)
                continue
            if found and (held is None or found["epoch"] > held["epoch"]):
                held = found
        return held or otherwise(session_id)
    return lease


def sender(url: str, key_id: str, key: bytes) -> Send:
    """A ``send`` to the receiver at *url*."""
    def send(name: str, args: Mapping[str, Any], size: int) -> Any:
        try:
            return call(url, name, args, key_id, key, timeout_s=60 + size / _SLOWEST_BYTES_PER_S)
        except (http.client.HTTPException, ValueError) as error:    # an answer cut short is no answer
            raise OSError(f"{type(error).__name__}: {error}") from error
    return send


def answering(url: str, key_id: str, key: bytes) -> Callable[[], bool]:
    """Whether the receiver at *url* answers now: asked while it is silent, once a round. A refusal is an answer."""
    def answers() -> bool:
        try:
            call(url, "position", {"session_id": ""}, key_id, key, timeout_s=_ASK_S)
        except urllib.error.HTTPError:
            return True
        except (OSError, http.client.HTTPException, ValueError):
            return False
        return True
    return answers


class Source:
    """One profile's store, where its sessions' summary trees are read (*tree*: ``export_session_tree``), which of
    its sessions were imported from the copy (*pulled*), the lock a pull into it holds (*lock*: ``pull.home_lock``),
    taken here around each session's read and push, and where the version the receiver has acknowledged a session
    through is written for that pull (*acked*: ``pull.acked``), and whether a pull of a session into it began and
    has not finished (*pulling*: ``pull.pulling``)."""

    def __init__(self, name: str, admin: ProfileRepairAdmin,
                 tree: Callable[[str], Optional[dict[str, Any]]] = lambda _session_id: None,
                 pulled: Pulled = lambda _session_id: None,
                 lock: Callable[[], AbstractContextManager[None]] = nullcontext,
                 acked: Callable[[str, int], None] = lambda _session_id, _version: None,
                 pulling: Callable[[str], bool] = lambda _session_id: False) -> None:
        self.name, self.tree, self.pulled, self.lock, self.acked, self._admin = name, tree, pulled, lock, acked, admin
        self.pulling = pulling
        self._open: Optional[tuple[ExitStack, SessionCopyReader]] = None
        self.seen: Optional[int] = None     # the version up to which writes were noticed
        self._marks: SessionCopyMarks = ()

    @property
    def reader(self) -> SessionCopyReader:
        if self._open is None:
            stack = ExitStack()
            self._open = stack, stack.enter_context(self._admin.session_copy_reader(self._marks))
        return self._open[1]

    @property
    def marks(self) -> SessionCopyMarks:
        """What the last read saw of the store: the next one must find it again."""
        return self._open[1].marks if self._open else self._marks

    def go_on_from(self, marks: SessionCopyMarks) -> None:
        self.close()
        self._marks = marks

    def close(self) -> None:
        """Let go of the store; the next read opens it again, so a store file that was replaced is noticed."""
        self._marks = self.marks
        opened, self._open = self._open, None
        if opened is not None:
            opened[0].close()


Key = tuple[int, str]   # (index of the source, session id)
#: The session has no summary tree: what the copy holds of one goes.
_NO_TREE: dict[str, Any] = {"whole": True, "messages": [], "nodes": [], "lifecycle": None, "files": {}}


class SyncLoop:
    def __init__(self, sources: Sequence[Source], state: SyncState, send: Send, leases: Leases, *,
                 before_push: BeforePush = lambda _session_id: None, clock: Callable[[], float] = time.monotonic,
                 now_ms: Callable[[], int] = _now_ms, chunk_bytes: int = CHUNK_BYTES,
                 answers: Optional[Callable[[], bool]] = None) -> None:
        self._sources, self._state, self._send, self._leases = list(sources), state, send, leases
        self._before_push, self._clock, self._now_ms, self._chunk = before_push, clock, now_ms, chunk_bytes
        self._waiting: OrderedDict[Key, float] = OrderedDict()    # written since the last push -> when that was noticed
        self._behind: OrderedDict[Key, None] = OrderedDict()      # what the sweep found, oldest first
        self._pushed: dict[Key, float] = {}
        self._answered: dict[Key, int] = {}
        self._tree: Optional[tuple[str, dict[str, Any]]] = None    # the tree whose pieces are being sent
        self._sweep_at = self._retry_at = clock()
        self._live_first = True
        self._answers = answers or self._position_answers
        self._silent = False        # the last round ended on a receiver that gave no answer
        for source in self._sources:
            source.go_on_from(state.marks(source.name))

    @property
    def behind(self) -> bool:
        """Whether a sweep's findings are being worked off now."""
        return bool(self._behind) and self._clock() >= self._retry_at

    def tick(self) -> None:
        """One round, about once a second: note what was written, push what is due, then one batch of the backlog."""
        now = self._clock()
        if now < self._retry_at:
            if not (self._silent and self._answers()):
                return
            logger.info("the receiver answers again, %d session(s) go now", len(self._waiting) + len(self._behind))
        self._silent = False
        try:
            if now >= self._sweep_at:
                self.sweep()
            for index, source in enumerate(self._sources):
                self._notice(index, source, now)
            self._offer_due(now)
        except OSError as error:
            self._retry_at = now + WITHIN_S
            self._silent = not isinstance(error, urllib.error.HTTPError)    # a refusal waits out the spacing
            logger.warning("the receiver did not answer, %d session(s) wait: %s", len(self._waiting) + len(self._behind),
                           error)
        except SessionCopyWentBack:
            pass                        # noted, and the next round sweeps
        except PersistenceError as error:
            self._retry_at = now + WITHIN_S
            logger.warning("a store could not be read: %s", error)
            self.close()

    def _position_answers(self) -> bool:
        """``answering`` through ``send``, for a loop that was given no ask of its own."""
        try:
            self._send("position", {"session_id": ""}, 0)
        except urllib.error.HTTPError:
            return True
        except OSError:
            return False
        return True

    @contextmanager
    def _reading(self, source: Source) -> Iterator[None]:
        """Around each use of *source*'s reader. When its store went back, every session copied from what is no more
        is to be copied whole again: that is noted here, and the caller begins anew with a sweep."""
        try:
            yield
        except SessionCopyWentBack as back:
            void = self._state.void_after(source.name, back.shared)
            source.go_on_from(back.shared)
            source.seen, self._tree, self._sweep_at = None, None, self._clock()
            logger.warning("%s: %d session(s) are copied whole again", back, void)
            raise

    def _offer_due(self, now: float) -> None:
        """The live sessions, then one batch of the backlog. After a push got no answer its half goes last, so a
        session the receiver chokes on cannot hold the other half back for good."""
        for live in (self._live_first, not self._live_first):
            keys = [key for key in self._waiting if self._due(key, now)] if live else list(islice(self._behind, 1))
            try:
                for key in keys:
                    self._offer(key)
            except OSError:
                self._live_first = not live
                raise
        self._live_first = True

    def close(self) -> None:
        for source in self._sources:
            source.close()

    def sweep(self) -> None:
        """Offer again every session whose version is not the one the receiver acknowledged."""
        self._sweep_at = self._clock() + SWEEP_S
        self.close()
        for index, source in enumerate(self._sources):
            with self._reading(source):
                versions = source.reader.session_versions()
            settled = self._state.settled(source.name)
            if source.seen is None:
                source.seen = max(versions.values(), default=0)
            for session_id, version in versions.items():
                if settled.get(session_id) != version and (index, session_id) not in self._waiting:
                    self._behind[index, session_id] = None
        old = self._clock() - WITHIN_S
        self._pushed = {key: at for key, at in self._pushed.items() if at > old}

    def _notice(self, index: int, source: Source, now: float) -> None:
        with self._reading(source):
            written = source.reader.session_versions(source.seen)
        for session_id in written:
            self._waiting.setdefault((index, session_id), now)
            self._behind.pop((index, session_id), None)
        source.seen = max(written.values(), default=source.seen)

    def _due(self, key: Key, now: float) -> bool:
        if now - self._pushed.get(key, float("-inf")) >= WITHIN_S - _AHEAD_S:
            return True
        answer = self._sources[key[0]].reader.answer_row(key[1])
        return answer is not None and answer != self._answered.get(key)

    def _offer(self, key: Key) -> None:
        source, session_id, started = self._sources[key[0]], key[1], self._clock()
        self._follow_move(source, session_id)
        try:
            with source.lock(), self._reading(source):
                if source.pulling(session_id):
                    # A pull that did not finish: its rows are half the copy's. It stays offered, behind the others.
                    if key in self._behind:
                        self._behind.move_to_end(key)
                    return
                answer = source.reader.answer_row(session_id)
                more = self._push(source, session_id, started - self._waiting.get(key, started))
                sent = self._state.get(session_id)
                # Not while the summary tree is owed: a pull would put the copy's tree over the one here, and a
                # session that leaves would be pulled elsewhere without it.
                whole = sent and sent.home == source.name and not sent.void and not sent.tree_due
                source.acked(session_id, sent.version if whole else 0)
        except urllib.error.HTTPError as error:
            if error.code not in (400, 413):
                raise       # not let in: true of every session alike
            logger.error("push session=%s: the receiver does not take this batch: %s", session_id, error)
            more = False
        except OSError:     # the others go first next time: one session the receiver chokes on must not hold them
            if key in self._waiting:
                self._waiting.move_to_end(key)
            if key in self._behind:
                self._behind.move_to_end(key)
            raise
        except (TypeError, ValueError) as error:    # a value JSON cannot say; the next sweep offers it again
            logger.error("push session=%s: it cannot be sent: %s", session_id, error)
            more = False
        if more:
            return
        self._waiting.pop(key, None)
        self._behind.pop(key, None)
        self._pushed[key] = started
        if answer is not None:
            self._answered[key] = answer

    # ---- one session

    def _follow_move(self, source: Source, session_id: str) -> None:
        """A profile repair on this computer imports a session into *source*'s store and then deletes it from the one it
        was copied from. Once it is gone there, the copy is of the one here, and is replaced: its rows have new ids. Its
        summary tree was left behind, so the copy keeps the one it holds until the store here has one. While both
        stores hold the session, the copy stays of the first."""
        sent = self._state.get(session_id)
        first = next((one for one in self._sources if sent and one is not source and one.name == sent.home), None)
        if sent is None or first is None:
            return
        with self._reading(first):
            if first.reader.session_delta(session_id, after=sent.version, max_bytes=1) is not None:
                return
        logger.info("session=%s moved from %s to %s", session_id, first.name, source.name)
        sent.home, sent.void, sent.moved_tree, self._tree = source.name, True, True, None
        sent.doubt = (*sent.doubt[:2], True)
        self._state.put(session_id, sent, source.marks)

    def _push(self, source: Source, session_id: str, waited_s: float) -> bool:
        """Send the next batch of what the copy lacks; whether there is more to send."""
        lease = self._leases(session_id)
        if lease is None:
            logger.warning("push session=%s: skipped, this computer holds no grant for it", session_id)
            return False
        sent = self._state.get(session_id)
        if sent is not None and sent.home != source.name:
            logger.error("push session=%s: skipped, the copy is of the one in %s, not of %s", session_id, sent.home,
                         source.name)
            return False
        if sent is None or not sent.sure or sent.epoch != lease["epoch"]:
            sent = self._locate(source, session_id, lease, sent)
        for _ in range(3):
            if sent is None:
                return False
            started = self._clock()
            delta = self._read(source, session_id, sent)
            if delta is None:
                self._state.put(session_id, sent, source.marks)
                return False
            batch, after, more = self._batch(source, session_id, lease, sent, delta)
            if after.tree_due and not more and not delta.rows and delta.version == sent.version:
                self._state.put(session_id, sent, source.marks)     # only its tree is missing, and that cannot be read now
                return False
            size = len(json.dumps(batch))
            if size > MAX_BODY_BYTES:
                raise ValueError(f"a batch of {size} bytes, the receiver takes {MAX_BODY_BYTES}")
            sent.sure, sent.doubt = False, (wire.batch_hash(batch), after.reach, after.moved_tree)
            self._state.put(session_id, sent, source.marks)
            answer = self._send("push", batch, size)
            result, position = answer["result"], answer["position"]
            logger.info("push session=%s result=%s rows=%d bytes=%d seconds=%.3f waited=%.1f", session_id, result,
                        len(batch["rows"]), size, self._clock() - started, waited_s)
            if result in ("applied", "repeat"):
                after.head, after.version, after.rows = position["head"], position["version"], position["row_count"]
            elif result == "tail" and not self._mine(position, lease):
                # Filed as a tail, which keeps rows only: a tree this batch carried is in no copy, and stays owed.
                after.tail = True
                after.tree_due |= batch["session_export"].get("lcm", _NO_TREE) is not _NO_TREE
            elif result == "refused":
                logger.error("push session=%s refused: %s", session_id, answer["reason"])
                return False
            elif result == "resend" and self._mine(position, lease):
                sent.start_over(position["head"])
                continue
            else:       # a gap, a second history under our name, or a copy of another epoch: ask where it stands
                logger.warning("push session=%s %s: %s", session_id, result, answer["reason"])
                sent = self._locate(source, session_id, lease, sent)
                continue
            self._state.put(session_id, after, source.marks)
            return more
        logger.error("push session=%s: given up until the next sweep", session_id)
        return False

    @staticmethod
    def _mine(position: Optional[Mapping[str, Any]], lease: Mapping[str, Any]) -> bool:
        return position is not None and (position["host"], position["epoch"]) == (lease["host"], lease["epoch"])

    def _locate(self, source: Source, session_id: str, lease: Mapping[str, Any], sent: Optional[Sent]) -> Optional[Sent]:
        """Ask the receiver where the copy stands. None when this session cannot be pushed as it is here."""
        epoch = lease["epoch"]
        position = self._send("position", {"session_id": session_id}, 0)
        same = sent if sent is not None and sent.epoch == epoch else None
        fresh = Sent(source.name, epoch)
        if position is None:
            return fresh
        if self._mine(position, lease):
            if same is not None and same.head == position["head"]:     # the push in doubt never arrived
                same.sure = True
                return same
            fresh.head, fresh.version, fresh.rows = position["head"], position["version"], position["row_count"]
            fresh.reach = same.doubt[1] if same is not None else fresh.version
            if same is not None:    # neither of the two it can be at: a receiver put back, or a batch that came late
                arrived = same.doubt[0] == position["head"]
                fresh.void, fresh.old_tree = same.void or not arrived, same.old_tree
                fresh.moved_tree = same.doubt[2] if arrived else same.moved_tree
            return fresh
        if position["epoch"] >= epoch:
            found = same or fresh
            found.sure, found.tail = True, True     # a summary tree that was owed stays owed: ``_batch``
            return found
        base = source.pulled(session_id)
        if base is not None and base["epoch"] == position["epoch"]:
            # The history here was imported from the copy at ``base``, and the copy is still of that epoch: the new
            # epoch starts on it. One batch: the receiver files what a whole-session batch does not carry.
            fresh.base_epoch, fresh.base_version, fresh.replaces = base["epoch"], base["version"], True
            return fresh
        logger.error("push session=%s: held back, the copy is of epoch %d: import it here first", session_id,
                     position["epoch"])     # a grant of a later epoch for a history that was not pulled
        return None

    def _read(self, source: Source, session_id: str, sent: Sent) -> Optional[SessionCopyDelta]:
        """What to send next, or None when the copy lacks nothing (or the session is gone from the store)."""
        read = partial(source.reader.session_delta, session_id)
        delta = read(after=sent.version, max_bytes=None if sent.replaces else self._chunk)
        if delta is None:
            sent.tree_due = False
            return None
        if sent.void or sent.version and not sent.tail and (
                delta.version < sent.version or delta.held != sent.rows):
            sent.start_over(sent.head)      # what the copy was made from is no more, or a row was deleted
            delta = read(after=0)
        return delta if delta is None or delta.version > sent.version or sent.tree_due else None

    def _batch(self, source: Source, session_id: str, lease: Mapping[str, Any], sent: Sent,
               delta: SessionCopyDelta) -> tuple[dict[str, Any], Sent, bool]:
        """The batch for *delta*, the state once it is applied, and whether another batch can follow it at once. A
        tree that cannot be read stays due for the next sweep."""
        rows = [{"row_id": row_id, "version": version, "row": wire.row_to_wire(row)}
                for row_id, version, row in delta.rows]
        parts = {"session": wire.row_to_wire(delta.session), "system_prompt": delta.system_prompt,
                 "tool_pin": delta.tool_pin, "usage": [wire.row_to_wire(row) for row in delta.usage]}
        digests = {name: hashlib.sha256(wire.canonical(value)).hexdigest() for name, value in parts.items()}
        export: dict[str, Any] = {name: parts[name] for name in parts if digests[name] != sent.parts.get(name)}
        compacted = any(row.get("compacted") or row.get("_compressed_summary") for _, _, row in delta.rows)
        if compacted:
            self._tree = None       # a tree read before this compaction lacks its nodes
        old_tree, moved_tree = sent.old_tree, sent.moved_tree
        tree, tree_due = sent.tree, sent.tree_due or compacted
        more = not delta.complete
        if tree_due and delta.complete and sent.tail:
            # A tail carries rows only. While this store has a tree the copy was never sent, the tree stays owed and
            # the version is not acknowledged: a pull here would replace the only copy of it.
            try:
                tree_due = source.tree(session_id) is not None
            except Exception as error:  # health: allow BLE001 -- a plugin's store; owed until it can be read
                logger.error("push session=%s: its summary tree cannot be read yet: %s", session_id, error)
        elif tree_due and delta.complete:
            try:
                piece, tree, done = self._tree_piece(source, session_id, tree, old_tree and not moved_tree)
            except Exception as error:  # health: allow BLE001 -- a plugin's store; the rows go without the tree
                logger.error("push session=%s: its summary tree cannot be sent yet: %s", session_id, error)
                self._tree = None
            else:
                tree_due = more = not done
                if piece is not None:
                    export["lcm"] = piece
                    if piece is not _NO_TREE:
                        old_tree = moved_tree = False
        batch = {"v": wire.VERSION, "session_id": session_id, "host": lease["host"], "epoch": sent.epoch,
                 "base_epoch": sent.base_epoch, "base_version": sent.base_version, "prev_hash": sent.head,
                 "after_version": sent.version, "through_version": max(delta.through, sent.version),
                 "row_count": sent.rows + delta.new, "rows": rows, "session_export": export,
                 "manifest": self._manifest(session_id), "grant": dict(lease)}
        after = Sent(sent.home, sent.epoch, sent.head, batch["through_version"], batch["row_count"],
                     delta.version if delta.complete else source.marks[0][0], digests, tree, tree_due, tail=sent.tail,
                     old_tree=old_tree, moved_tree=moved_tree, base_epoch=sent.base_epoch,
                     base_version=sent.base_version)
        return batch, after, more

    def _tree_piece(self, source: Source, session_id: str, sent: Optional[dict[str, Any]],
                    old: bool) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], bool]:
        """``tree.next_piece`` of the session's tree. It is read once for all its pieces. *old*: the copy may hold the
        tree of an earlier state, which goes when the session has none."""
        read_for, whole = self._tree or ("", None)
        if read_for != session_id:
            whole = source.tree(session_id)
        if whole is None:
            return (_NO_TREE, None, True) if old else (None, sent, True)
        piece, now_sent, done = next_piece(whole, sent, self._chunk)
        self._tree = None if done else (session_id, whole)
        return piece, now_sent, done

    def _manifest(self, session_id: str) -> dict[str, Any]:
        try:
            manifest = self._before_push(session_id)
        except Exception as error:  # health: allow BLE001 -- the carry is extra; the conversation must still go out
            logger.error("push session=%s: the carry failed: %s", session_id, error)
            manifest = None
        return manifest or {"v": wire.VERSION, "at_ms": self._now_ms(), "trees": [], "files": [], "not_carried": []}

    # ---- the seed

    def drain(self) -> bool:
        """Sweep once and send everything it finds. False when the receiver or a store stopped answering; what was
        sent stays sent, and the next call goes on from there."""
        try:
            while True:
                try:
                    self.sweep()
                    while self._behind:
                        self._offer(next(iter(self._behind)))
                    break
                except SessionCopyWentBack:
                    continue
        except (OSError, PersistenceError) as error:
            logger.error("stopped, %d session(s) left: %s", len(self._behind), error)
            return False
        return True

    def counts(self) -> list[dict[str, Any]]:
        """Per store: its sessions and rows, and what the receiver holds of them. ``behind``: the sessions whose
        copy is not the store's or not the one last pushed (a receiver put back), or whose last push or summary tree
        is not all acknowledged (a store in use moves on while it is counted)."""
        found = []
        for source in self._sources:
            total = {"home": source.name, "sessions": 0, "rows": 0, "copied_sessions": 0, "copied_rows": 0, "behind": 0}
            settled = self._state.settled(source.name)
            for session_id in source.reader.session_versions():
                position = self._send("position", {"session_id": session_id}, 0)
                version, copied = (position["version"], position["row_count"]) if position else (0, 0)
                delta, sent = source.reader.session_delta(session_id, after=version), self._state.get(session_id)
                if delta is None:
                    continue
                total["sessions"] += 1
                total["rows"] += delta.held + delta.new
                total["copied_sessions"] += position is not None
                total["copied_rows"] += copied
                total["behind"] += (
                    delta.version != version or delta.held != copied or settled.get(session_id) != version
                    or position is None or sent is None or position["head"] != sent.head)
            found.append(total)
        return found
