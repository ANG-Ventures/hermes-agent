"""The admission ledger: every session input as one durable row, admitted once per (principal, session, request), claimed in FIFO order, settled with terminal evidence.

``AdmissionRepository`` offers the admission operations and the admission reads the gateway makes. Records keep the ``session_admissions`` row keys and these string vocabularies: statuses ``queued``, ``started``, ``unknown``, ``terminal``; outcomes ``completed``, ``interrupted``, ``rejected``, ``failed``, ``cancelled``, ``steering``, ``steered``. Refusals are ``AuthorityRefusal`` with a reason code (``FenceStale``, ``UnknownExecution``, ``ProofRejected`` for the fixed ones).

Owner-memory checks arrive as data: ``gate`` is the ``GateRefusal`` the caller decided, ``None``, or a zero-argument callable over owner memory that answers one of those at a fixed point inside the write, on every attempt, so a drain that begins while the write waits still refuses it; the verb raises the refusal at that point (``admit`` after the queue cap, ``claim`` right after the epoch fence), and exact replays bypass it. The SQL-bearing hooks callers pass into ``admit`` are typed parameters (``replaces``, ``supersedes``, ``api_target``, ``rewrite``, ``hosted``) run inside the same write after the gate, before the row is inserted.
"""

from __future__ import annotations

import builtins
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, NewType, Optional, Protocol, runtime_checkable

from ..core.errors import AuthorityRefusal, Conflict
from .vocabulary import AUTHOR_KINDS, DIGEST_KEY_PREFIX, STEERING

if TYPE_CHECKING:
    from ..gateway.hosted_rooms import HostedMemberGuard

__all__ = [
    "ANY_HEAD",
    "WAIT_ROUTE_UNREACHABLE",
    "ActiveReplace",
    "AdmissionFacts",
    "AdmissionGate",
    "AdmissionHold",
    "AdmissionId",
    "AdmissionIntent",
    "AdmissionOutcome",
    "AdmissionRecord",
    "AdmissionRepository",
    "AdmissionResult",
    "AdmissionStatus",
    "AdmissionWait",
    "AnyHead",
    "ApiTargetClaim",
    "CapturedResult",
    "CarrierRewind",
    "ClaimedAdmission",
    "GateRefusal",
    "QueueRelease",
    "QueuedFold",
    "QueuedReplacement",
    "QueuedRow",
    "RetryRewriteRefused",
    "SteerEvidence",
    "SteerTransfers",
    "TranscriptRewrite",
    "TurnBoundary",
    "TurnRows",
    "UnheldMedia",
    "batch_after",
    "before_admission",
    "budget_depth",
    "check_facts",
    "check_turn_cause",
    "claim_order",
    "has_facts",
    "is_tail",
    "merged_wait",
    "moved_places",
    "overtaken",
    "overtakes_hold",
    "raise_gate",
    "stand_in",
    "steer_replayed",
    "stopped_result",
    "wait_values",
    "wait_view",
]

#: Opaque identity of one admission row (the SQLite backend mints ``uuid4().hex``).
AdmissionId = NewType("AdmissionId", str)


# False returns an unread correction to the queue. True is a legacy delivery without finer evidence.
SteerEvidence = Literal["consumed", "needs_confirmation", "unknown"]
SteerTransfers = Mapping[str, bool | SteerEvidence]


class AdmissionIntent(StrEnum):
    """The stored ``intent`` strings; ``AdmissionRecord.intent`` carries the member."""

    QUEUE = "queue"
    STEER = "steer"
    REDIRECT = "redirect"


class AdmissionStatus(StrEnum):
    """The stored ``status`` strings; ``AdmissionRecord.status`` carries the member."""

    QUEUED = "queued"
    STARTED = "started"
    UNKNOWN = "unknown"
    TERMINAL = "terminal"


class AdmissionOutcome(StrEnum):
    """The ``outcome`` strings the store writes; records carry the stored string (``None`` until terminal), which compares equal to its member."""

    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    REJECTED = "rejected"
    FAILED = "failed"
    CANCELLED = "cancelled"
    STEERING = "steering"
    STEERED = "steered"


class AnyHead(Enum):
    """The type of :data:`ANY_HEAD`."""

    ANY_HEAD = "any_head"


#: ``claim(head=ANY_HEAD)`` claims whatever row heads the FIFO.
ANY_HEAD = AnyHead.ANY_HEAD


@dataclass(frozen=True, slots=True)
class AdmissionRecord:
    """One admission row: the ``session_admissions`` columns without ``payload_json``, ``payload_digest`` and ``lineage_json``, with ``payload`` decoded. A retired row is its terminal tombstone, read the same way.

    ``author_kind`` and ``rank`` are the row's stored facts, the rest of its place in :func:`claim_order`, and ``admitted_at`` is when they were stored. Only ``list`` reads them, since only a whole queue has an order; every other verb leaves them ``None``, as for a row admitted without facts."""

    seq: int
    admission_id: str
    request_id: str
    principal_id: str
    target_session_id: str
    payload: Mapping[str, Any]
    intent: AdmissionIntent
    status: AdmissionStatus
    outcome: str | None
    owner_epoch: int | None
    generation: int | None
    author_kind: str | None = field(default=None, kw_only=True)
    rank: float | None = field(default=None, kw_only=True)
    admitted_at: float | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        # The stored intent and status are CHECK-constrained sets: built from a row they become their enums (equal to the
        # strings), and a value outside them is refused here. ``outcome`` has no CHECK, so it stays the stored string.
        object.__setattr__(self, "intent", AdmissionIntent(self.intent))
        object.__setattr__(self, "status", AdmissionStatus(self.status))


@dataclass(frozen=True, slots=True)
class ClaimedAdmission(AdmissionRecord):
    """The row ``claim`` started: ``transcript_mark`` is the highest ``messages.id`` at the claim, ``queued_owner_epoch`` the ``owner_epoch`` the row held while queued, which ``return_claim`` restores. ``batch`` is the claimed siblings (``claim(batch=...)``) in FIFO order, each a ``ClaimedAdmission`` with its own ``queued_owner_epoch`` and an empty ``batch``.

    ``turn_id`` names the turn record the claim began (``claim(turn_cause=...)``), on the head only; ``None`` when none was asked for or it could not be written.

    A grouped claim is one execution: every member is started under the same ``(owner_epoch, generation)`` on the same target, and that shared generation is the durable group key. ``return_claim``, ``settle``, ``mark_unknown``, ``recover`` and ``resolve_unknown`` addressed to ANY member move every member of its execution (the started or unknown rows on its target at its generation) together in one transaction.
    """

    transcript_mark: int
    queued_owner_epoch: int | None
    batch: tuple[ClaimedAdmission, ...] = ()
    turn_id: str | None = None


@dataclass(frozen=True, slots=True)
class QueueRelease:
    """What is stored about letting a session's saved rows run (``queue_release``). ``earned``: the turn whose complete answer is to release the hold (``earn_queue_release``). ``asked_at``: when a person last let a chat's queue run (``release_queue_hold`` with ``asked``)."""

    earned: str | None = None
    asked_at: float | None = None


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    """An admission and the stored result of its settlement, read together (``settled_result``)."""

    record: AdmissionRecord
    result: Mapping[str, Any] | None


#: The reason every wait record carries: the route's first hop refused or never answered a connection before any
#: HTTP exchange. A refused route is not proof the host is offline, nor that the step is safe to replay.
WAIT_ROUTE_UNREACHABLE = "route_unreachable"


@dataclass(frozen=True, slots=True)
class AdmissionWait:
    """Read-only evidence that a started admission's turn was waiting for its route (``record_wait``).

    ``claim_status`` describes the admission, not current connectivity. A failed cleanup can leave a record
    after the route recovers. Times are wall-clock seconds: ``first_observed_at`` when the wait was recognised, ``deadline_at``
    the original bound, neither ever moved later by a repeat record. This grants nothing: no resume, no replay."""

    admission_id: str
    owner_epoch: int
    generation: int
    reason: str
    first_observed_at: float
    deadline_at: float
    claim_status: Literal["started", "unknown"]


def wait_values(first_observed_at: Any, deadline_at: Any) -> tuple[float, float]:
    """``record_wait``'s value checks, shared by every backend: ``invalid_params`` unless valid."""
    import math
    times = (first_observed_at, deadline_at)
    if any(type(v) not in (int, float) or not math.isfinite(v) for v in times) or deadline_at < first_observed_at:
        raise AuthorityRefusal("invalid_params")
    return float(first_observed_at), float(deadline_at)


def merged_wait(held: Mapping[str, Any] | None, *, epoch: int, generation: int, first: float, deadline: float) -> dict[str, Any]:
    """The record to store: a held record at this fence keeps its earlier times (a repeat never widens them)."""
    if held is not None and held.get("epoch") == epoch and held.get("generation") == generation:
        first, deadline = min(first, held["first_observed_at"]), min(deadline, held["deadline_at"])
    return {"epoch": epoch, "generation": generation, "reason": WAIT_ROUTE_UNREACHABLE,
            "first_observed_at": first, "deadline_at": deadline}


def wait_view(admission_id: str, held: Mapping[str, Any] | None, status: str, owner_epoch: Any, generation: Any) -> AdmissionWait | None:
    """The read of a stored record against its row's current claim (``AdmissionRepository.wait``)."""
    if held is None or owner_epoch != held.get("epoch") or generation != held.get("generation"):
        return None
    if status not in ("started", "unknown"):
        return None
    return AdmissionWait(admission_id=admission_id, owner_epoch=held["epoch"], generation=held["generation"],
                         reason=held["reason"], first_observed_at=held["first_observed_at"],
                         deadline_at=held["deadline_at"], claim_status=status)


def stopped_result(cause: str) -> dict[str, Any]:
    """The stored result of a turn resolved without one whose Stop had a recorded cause (``record_stop_cause``)."""
    return {"result": {"final_response": "", "messages": [], "interrupted": True, "completed": False,
                       "interrupt_message": cause}, "usage": {}}


@dataclass(frozen=True, slots=True)
class GateRefusal:
    """An owner check the caller decided before the call: the verb that takes it raises its refusal at the point it checks the gate."""

    reason: str
    field: str | None = None
    detail: str | None = None

    def refusal(self) -> AuthorityRefusal:
        """The refusal the verb raises: ``AuthorityRefusal(reason, field=field, detail=detail)``."""
        return AuthorityRefusal(self.reason, field=self.field, detail=self.detail)


#: A verb's ``gate``: the refusal the caller decided, ``None`` (open), or a zero-argument callable answering either at the
#: gate's point inside the write, on every attempt, so a drain that began while the write waited still refuses it. The
#: callable reads owner memory only: it never touches the store or its connection.
AdmissionGate = GateRefusal | Callable[[], GateRefusal | None] | None


def check_batch(head: str | None | AnyHead, batch: Sequence[str]) -> tuple[str, ...]:
    """``claim``'s ``batch`` as a tuple, or ``invalid_params``: a non-empty batch needs a named ``head``, distinct non-empty text ids and no ``head`` among them."""
    batch = tuple(batch)
    if batch and (not isinstance(head, str) or not head or head in batch or len(set(batch)) != len(batch)
                  or any(not isinstance(item, str) or not item for item in batch)):
        raise AuthorityRefusal("invalid_params", field="batch")
    return batch


def check_return_batch(members: Iterable[str], batch: Mapping[str, int | None] | None) -> None:
    """``return_claim``'s ``batch`` must name exactly the execution's other ``members``, else ``invalid_params``."""
    if set(members) != set(batch or {}):
        raise AuthorityRefusal("invalid_params", field="batch")


def raise_gate(gate: AdmissionGate) -> None:
    """Raise ``gate``'s refusal when it is one, or when the callable answers one now; return when open."""
    if isinstance(gate, GateRefusal):
        decided: GateRefusal | None = gate
    elif callable(gate):
        decided = gate()
    else:
        decided = None
    if decided is not None:
        raise decided.refusal()


@dataclass(frozen=True, slots=True)
class TurnBoundary:
    """The discarded-turn closer ``settle`` runs: ``notice`` is the boundary copy, ``replace_after`` the claim's transcript mark, ``display_metadata`` the error card the boundary carries."""

    notice: str
    replace_after: int | None = None
    display_metadata: Mapping[str, Any] | None = None


class TurnRows(NamedTuple):
    """The ``messages.id`` of a turn's question and of its reply, as far as the caller knows them. ``settle`` reads a ``None`` from the transcript: the first user row above the claim's mark and, for a ``completed`` turn, the last assistant row without tool calls. After a compaction inside the turn it reads neither, since copied rows also lie above the mark."""

    user_row: int | None = None
    reply_row: int | None = None


@dataclass(frozen=True, slots=True)
class CapturedResult:
    """The result this owner captured before its settlement write failed; ``resolve_unknown`` commits it."""

    outcome: Literal["completed", "interrupted", "failed"]
    result: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class QueuedReplacement:
    """``admit`` replaces the still-queued ``admission_id``."""

    admission_id: str


@dataclass(frozen=True, slots=True)
class AdmissionFacts:
    """Who wrote an input and what it may replace; ``admit`` stores them with the row. ``wake_kind`` is the ``gateway/wake_kind.py`` word. ``coalesce_key`` names what the input is about (a card, a digest): one session queues at most one row per key. A person's message takes no key, since it is never replaced."""

    author_kind: str
    wake_kind: str | None = None
    coalesce_key: str | None = None

    def __post_init__(self) -> None:
        words = [word for word in (self.wake_kind, self.coalesce_key) if word is not None]
        if (not isinstance(self.author_kind, str) or self.author_kind not in AUTHOR_KINDS
                or (self.author_kind == "person" and self.coalesce_key is not None)
                or any(not isinstance(word, str) or not 0 < len(word) <= 1024 or word.encode(errors="ignore").decode() != word
                       for word in words)):
            raise AuthorityRefusal("invalid_params", field="facts")

    @property
    def is_wake(self) -> bool:
        """Whether the row counts against ``ADMISSION_WAKE_MAX``, not ``ADMISSION_QUEUE_MAX``."""
        return _is_wake(self.author_kind)


def check_facts(facts: AdmissionFacts | None) -> None:
    """``admit``'s ``facts`` must be :class:`AdmissionFacts` or ``None``, else ``invalid_params``."""
    if facts is not None and not isinstance(facts, AdmissionFacts):
        raise AuthorityRefusal("invalid_params", field="facts")


def check_turn_cause(cause: str | None) -> None:
    """``claim``'s ``turn_cause`` must be one of ``AUTHOR_KINDS`` or ``None``, else ``invalid_params``."""
    if cause is not None and cause not in AUTHOR_KINDS:
        raise AuthorityRefusal("invalid_params", field="turn_cause")


def _is_wake(author_kind: str | None) -> bool:
    # An API client's request keeps the limit it has today: no wake of ours, though it waits behind people.
    return author_kind not in (None, "person", "api")


def budget_depth(queued: Iterable[tuple[str | None, str | None]], facts: AdmissionFacts | None) -> int:
    """How many of a session's ``queued`` rows (each its ``author_kind`` and ``coalesce_key``) count against the limit a new row with ``facts`` draws on: wakes against wakes, the rest against the rest. A digest is not counted and counts nothing; nor does a row that replaces one of its own side, since it adds none."""
    wake = facts is not None and facts.is_wake
    key = facts.coalesce_key if facts is not None else None
    if wake and (key or "").startswith(DIGEST_KEY_PREFIX):
        return 0
    side = [other for kind, other in queued if _is_wake(kind) == wake]
    if key is not None and key in side:
        return 0
    return sum(1 for other in side if not (wake and (other or "").startswith(DIGEST_KEY_PREFIX)))


def claim_order(*, intent: str | None, author_kind: str | None, rank: float | None, seq: int) -> tuple[bool, bool, float, int]:
    """The sort key of a queued row: redirects, then people, then ``rank`` (``seq`` until a move sets one), then ``seq``. A row without facts sorts with people: it may be a person's message admitted before facts were stored, and a queue of such rows keeps its ``seq`` order."""
    return intent != "redirect", author_kind not in (None, "person"), seq if rank is None else rank, seq


def passes_hold(*, principal_id: str, author_kind: str | None) -> bool:
    """Whether a queued row may start while a Stop holds older rows of its chat (``claim``'s ``past_hold``): only a person's chat message. Every other row that arrived after the Stop waits behind the held ones."""
    return principal_id.startswith("messaging:") and author_kind in (None, "person")


def moved_places(queue: Sequence[tuple[str, tuple[bool, bool, float, int]]], admission_id: str, before: str | None) -> dict[str, float] | None:
    """The new ``rank`` of each row a move changes, ``None`` when either id is not in ``queue`` (admission id and :func:`claim_order`, sorted by it).

    The moved row's own group (redirects, people, the rest) shares out the places it already had, so no other row's place changes, a row admitted later still comes last, and a row carried to another session keeps a comparable place. A target in another group moves the row to the near end of its own."""
    keys = dict(queue)
    if admission_id not in keys or (before is not None and before not in keys):
        return None
    if before == admission_id:
        return {}
    ids = [key for key in keys if key != admission_id]
    ids.insert(len(ids) if before is None else ids.index(before), admission_id)
    group = [key for key in ids if keys[key][:2] == keys[admission_id][:2]]
    return {key: place for key, place in zip(group, sorted(keys[key][2] for key in group)) if keys[key][2] != place}


class QueuedRow(NamedTuple):
    """One queued row as the order, the batch check and the hold rules read it. A row without facts has no ``author_kind``."""

    admission_id: str
    request_id: str
    intent: str
    seq: int
    author_kind: str | None = None
    coalesce_key: str | None = None
    rank: float | None = None

    @property
    def order(self) -> tuple[bool, bool, float, int]:
        """The row's :func:`claim_order`; its third part is the row's place."""
        return claim_order(intent=self.intent, author_kind=self.author_kind, rank=self.rank, seq=self.seq)


def has_facts(queue: Iterable[QueuedRow]) -> bool:
    """Whether any row was admitted with facts. A queue of rows without any keeps the rules from before facts were stored."""
    return any(row.author_kind is not None for row in queue)


def is_tail(queue: Sequence[QueuedRow], admission_id: str, skip: Collection[str]) -> bool:
    """Whether ``admission_id`` is the last row of ``queue`` (in claim order) to run, but for the rows ``skip``. A person admitted after a completion runs before it anyway, so the completion is still the tail. Without any facts the last admitted row is the tail."""
    rows = queue if has_facts(queue) else sorted(queue, key=lambda row: row.seq)
    rest = [row.admission_id for row in rows if row.admission_id not in skip or row.admission_id == admission_id]
    return rest[-1:] == [admission_id]


def overtaken(author_kind: str | None, seq: int, ahead: Iterable[tuple[str | None, int]]) -> bool:
    """Whether this row is a wake that a person's row in ``ahead`` (each its ``author_kind`` and ``seq``), admitted after it, runs ahead of. Joined, it would ride in the turn that overtook it, so it keeps its own."""
    people = (None, "person")
    return author_kind not in people and any(kind in people and other > seq for kind, other in ahead)


def batch_after(queue: Sequence[QueuedRow], size: int) -> tuple[str, ...]:
    """The ``size`` rows (fewer when the queue is short) one execution may start with the head of ``queue`` (in claim order), empty when they may not start together: a redirect starts alone, and a wake never joins the person who overtook it. Without any facts a redirect still takes the rows admitted after it."""
    head, *rest = queue
    if head.intent == "redirect":
        if has_facts(queue):
            return ()
        rest = sorted((row for row in rest if row.seq > head.seq), key=lambda row: row.seq)
    rest = rest[:size]
    ahead = [(row.author_kind, row.seq) for row in (head, *rest)]
    return () if any(overtaken(kind, seq, ahead) for kind, seq in ahead) else tuple(row.admission_id for row in rest)


def stand_in(queue: Sequence[QueuedRow], gone: Collection[str], row: QueuedRow, held: frozenset[str]) -> list[QueuedRow]:
    """``queue`` without the rows ``gone`` that ``row`` replaces, and with ``row`` where the first held one stood: that place stays stopped. When none was held, ``row`` stays where ``queue`` has it, if it does."""
    stopped = next((old.admission_id for old in queue if old.admission_id in gone and old.request_id in held), None)
    if stopped is None:
        return [old for old in queue if old.admission_id not in gone]
    return [row if old.admission_id == stopped else old for old in queue
            if old.admission_id == stopped or (old.admission_id not in gone and old.admission_id != row.admission_id)]


def before_admission(queue: Sequence[QueuedRow], gone: Collection[str], row: QueuedRow, held: frozenset[str]) -> list[QueuedRow]:
    """The queue an admission of ``row`` starts from, for :func:`overtakes_hold`: ``row`` stands in for the held row it replaces (:func:`stand_in`; not in a queue without any facts), else it waited behind every row, or behind the redirects when it is one, since a correction runs past a Stop on other rows."""
    rest = [old for old in queue if old.admission_id not in gone]
    if has_facts((*queue, row)):
        rest = stand_in(queue, gone, row, held)
    if row not in rest:
        rest.insert(sum(old.intent == "redirect" for old in rest) if row.intent == "redirect" else len(rest), row)
    return rest


def overtakes_hold(before: Sequence[QueuedRow], after: Sequence[QueuedRow], held: frozenset[str]) -> frozenset[str]:
    """The request ids a write put ahead of a held row they waited behind. ``before`` and ``after`` hold the same rows, in the order they waited and in claim order. A Stop holds the rows queued when it lands and a later row waits behind them; one put ahead must be held too, or it would run in a stopped queue. ``seq`` cannot tell: a row that took another's place is newer than the rows it stands ahead of."""
    def held_behind(order):
        behind, seen = {}, frozenset()
        for row in reversed(order):
            behind[row.admission_id] = seen
            if row.request_id in held:
                seen |= {row.admission_id}
        return behind
    earlier, now = held_behind(before), held_behind(after)
    return frozenset(row.request_id for row in after if now[row.admission_id] - earlier[row.admission_id]) - held


@dataclass(slots=True)
class AdmissionHold:
    """The queue-hold outcome of the ``admit`` write that creates the row, stamped inside that write (an exact replay leaves both False): ``held`` when the session's hold names this request id after it (a held row it replaces, folds or moves from), ``kept`` when an ``unknown`` turn or worker fencing the FIFO kept its ``resumes_hold`` from releasing the hold (whether or not a hold was stored: a Stop whose write failed holds only in its owner's view). The caller reads it only once ``admit`` returned: no second read can interleave a later write.

    ``coalesced`` is the admission ids that write cancelled because the new row took their ``coalesce_key`` and place; the caller settles their waiters, as it does for ``supersedes``."""

    held: bool = False
    kept: bool = False
    coalesced: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class QueuedFold:
    """``admit`` folds the still-queued completion ``admission_id`` into this batch: it must be the FIFO tail but for ``skip_ids`` (the finishing process's ticks, withdrawn right after)."""

    admission_id: str
    skip_ids: frozenset[str]


@dataclass(frozen=True, slots=True)
class ApiTargetClaim:
    """An API turn's target claim: one target per API request id, and the session's API settings written with the admitted turn. ``client_key`` is whether the request id came from the client, so a retired tombstone also spends it."""

    settings: Mapping[str, Any]
    client_key: bool


@dataclass(frozen=True, slots=True)
class CarrierRewind:
    """The ``/retry`` rewind of a composite compaction carrier: rewind ``target_row_id`` keeping the handoff, when the active ids are still ``expected_active_ids`` and the target content is still ``expected_target_content``."""

    session_id: str
    target_row_id: int
    expected_active_ids: tuple[int, ...]
    expected_target_content: Any


@dataclass(frozen=True, slots=True)
class ActiveReplace:
    """The ``/retry`` replacement of the active transcript: the active rows become ``messages``, when the active ids are still ``expected_active_ids``. ``archive_dropped`` keeps the replaced rows as rewound ones instead of deleting them."""

    session_id: str
    messages: tuple[Mapping[str, Any], ...]
    expected_active_ids: tuple[int, ...]
    archive_dropped: bool = False


#: The ``/retry`` transcript rewrite ``admit`` runs inside the admission write.
TranscriptRewrite = CarrierRewind | ActiveReplace


@dataclass(frozen=True, slots=True)
class UnheldMedia:
    """``unheld_media``'s answer: the given references nothing holds (``candidates``) and every held path (``held``)."""

    candidates: tuple[Mapping[str, Any], ...]
    held: frozenset[str]


class RetryRewriteRefused(Conflict, RuntimeError):
    """The planned ``/retry`` rewrite no longer applies (the transcript changed since the read, a turn lease is live, the session closed): the re-send was refused with it and nothing was written."""

    def __init__(self, session_id: str, message: str) -> None:
        super().__init__("transcript", session_id)
        self.args = (message,)

    def __str__(self) -> str:
        return str(self.args[0])


def steer_replayed(row: AdmissionRecord | Mapping[str, Any]) -> bool:
    """``row`` is a committed transfer (still in flight, or settled ``steered``): an exact retry of ``prompt.steer_queued`` replays it."""
    status = row["status"] if isinstance(row, Mapping) else row.status
    outcome = row["outcome"] if isinstance(row, Mapping) else row.outcome
    return status == "terminal" and outcome in (STEERING, "steered")


@runtime_checkable
class AdmissionRepository(Protocol):
    """The admission ledger of the handle's profile; every verb is one transaction."""

    def admit_wake(self, *, epoch: int, principal_id: str, session_id: str, request_id: str,
                   payload: Mapping[str, Any], facts: AdmissionFacts, gate: AdmissionGate,
                   hold_result: AdmissionHold, merge: Callable, select: Callable | None = None,
                   moves: str | None = None) -> tuple[AdmissionRecord, bool]:
        """Admit a wake, merging the previous queued payload for its key inside the write. ``moves`` as in ``admit``.

        Before the cap check, optional ``select(saved)`` chooses the facts for this attempt; ``saved``
        maps each coalesce key still queued in the same session to its payload, in queue order.
        """
        ...

    def replace_queued_text(self, *, epoch: int, session_id: str, admission_id: str, text: str) -> None:
        """Replace only a queued message's text; retain delivery identity, retry fingerprint, attachments and rank."""
        ...

    # Writes

    def admit(self, *, epoch: int, principal_id: str, session_id: str, request_id: str, payload: Mapping[str, Any], intent: Literal['queue', 'steer', 'redirect'] = 'queue', gate: AdmissionGate = None, replaces: QueuedReplacement | None = None, supersedes: str | None = None, api_target: ApiTargetClaim | None = None, rewrite: TranscriptRewrite | None = None, hosted: HostedMemberGuard | None = None, fold: QueuedFold | None = None, resumes_hold: bool = False, moves: str | None = None, hold_result: AdmissionHold | None = None, facts: AdmissionFacts | None = None) -> tuple[AdmissionRecord, bool]:
        """Admit one input; the bool is ``created``.

        The session's queue hold (:meth:`hold_queue`) changes only in the write that creates the row: a ``replaces``, ``supersedes`` or ``fold`` of a held request holds this request too, as does ``moves`` when the hold of the session that row leaves names this request id, and ``resumes_hold`` (a person's new input) releases the hold unless an ``unknown`` admission is pending on the session or an ``unknown`` worker on its runtime lineage. A messaging input passing a stopped messaging row keeps the hold until successful completion. An exact replay changes neither. ``hold_result`` (:class:`AdmissionHold`) receives that write's hold outcome.

        ``moves`` is the queued row of another session that this input moves here (a route wake after a reset): it is cancelled in this write, also when the input is an exact replay, so a refusal leaves it queued where it was. A row of another principal or request, or already on this session, is ``admission_conflict``; one no longer queued is ``stale_generation``. The queue limit does not refuse a moved row.

        ``facts`` are stored in the same write. A queued row of this session with the same ``coalesce_key`` is cancelled, as ``supersedes`` cancels one, and the new row takes its place and its hold. So each sender keeps its own receipt and its exact retry: the second's shows a new queued row (``created`` True), the first's a cancelled one. A claim returned, or an unread steer, whose key was admitted again meanwhile goes back beside that row until the next admission with the key. A new row that sorts ahead of a held row is held too, and where any row has facts, a held row's place stays stopped whatever replaces the row in it: a row that waited behind it and would now run first is held (:func:`overtakes_hold`).

        The digest covers the target, the payload without the owner's ``surface_v1.client`` stamp and the client's ``client_turn_id`` (``vocabulary.retry_input``) and the intent; the stored payload keeps the stamp, and keeps ``client_turn_id`` only when no other input is pending on the target at the insert.

        Order: ``facts``, identity texts, intent and payload encoding (``invalid_params``); the tombstone read on a retired target (epoch fence; an exact retry replays its tombstone with ``created`` False, an unseen identity is ``not_found``, another digest ``admission_conflict`` with :data:`ADMITTED_REQUEST_CONFLICT`); then one write: epoch, session (``not_found``), the (principal, target, request) row (another digest ``admission_conflict`` with :data:`ADMITTED_REQUEST_CONFLICT`; an exact live replay runs only the ``replaces`` check and returns ``created`` False), the queue cap (``queue_full`` at :data:`ADMISSION_QUEUE_MAX` queued rows, or :data:`ADMISSION_WAKE_MAX` for a wake, each counted by :func:`budget_depth`), ``gate`` (its refusal is raised when given; a callable is answered here, on every attempt), then the typed extras: ``replaces`` (the replaced row must still be queued, else ``admission_started``; it is cancelled and bound to this identity), ``supersedes`` (that queued row on this target is cancelled, else ``stale_generation``), ``api_target`` (another target holds this API request id, live or, for a client key, tombstoned: ``admission_conflict``; the settings are stored), ``rewrite`` (the ``/retry`` rewrite; a failure other than a refusal is ``RetryRewriteRefused``), ``hosted`` (the hosted member check, ``permission_denied``), ``fold`` (the folded row must still be queued on this target with no later queued row outside ``skip_ids``, else ``stale_generation``; it is cancelled and its payload becomes ``session_rules.automation.folded_payload`` of it); then the queued insert.
        """
        ...

    def claim(self, *, epoch: int, session_id: str, gate: AdmissionGate = None, head: str | None | AnyHead = ANY_HEAD, batch: tuple[str, ...] = (), turn_cause: str | None = None, resume_of: str | None = None, past_hold: bool = False) -> ClaimedAdmission | Literal[False] | None:
        """Start the first queued row in :func:`claim_order` with its ``batch`` siblings (:func:`batch_after`): a redirect starts alone, but in a queue without any facts takes the rows admitted after it.

        ``batch`` is the exact ordered ids of the queued admissions right after ``head`` that this execution takes too; a non-empty ``batch`` needs ``head`` to name an admission, distinct ids and no ``head`` among them, else ``invalid_params`` (checked before the epoch).
        Order: epoch, ``gate`` (its refusal is raised when given; a callable is answered here, on every attempt), session (``not_found``); an ``unknown`` admission or worker on the session is ``unknown_execution``; a started admission or a live worker is ``None``; ``head`` other than :data:`ANY_HEAD` must name the current head (``None``: none queued) else ``False``; the queued rows after it must begin with exactly ``batch`` in order (a cancelled, steered, moved or missing sibling, or one :func:`batch_after` does not let start with the head) else ``False``, claiming nothing; an empty queue is ``None``; a head or sibling whose request id the session's queue hold names refuses ``queue_held``, claiming nothing. The claim bumps ``runtime_generation`` once and starts the head and every sibling under ``epoch`` at that generation.

        ``turn_cause`` (who caused the turn, one of ``AUTHOR_KINDS``, else ``invalid_params``) also begins the execution's one turn record (``TurnFactsRepository``) in this write, and the claimed head names it (``turn_id``). A record that cannot be written is logged and never refuses the claim: ``turn_id`` is then ``None``. ``None`` begins none.

        ``past_hold`` claims ``head`` alone (no ``batch``), wherever it stands in the queue, when :func:`passes_hold` allows it, else ``False``: the rows before it keep their places and the hold stays. The claim records it as the hold's releaser (:meth:`hold_releaser`), and a ``resume_of`` claim that continues the releaser takes that over.
        ``resume_of`` requires a resume claim and a prior epoch's interrupted execution on this session,
        resolved without a reply, result or personal stop. Otherwise refuse ``invalid_params``. The store
        derives the attempt from that turn, never from the caller.
        """
        ...

    def return_claim(self, *, epoch: int, admission_id: str, generation: int, queued_owner_epoch: int | None, batch: Mapping[str, int | None] | None = None) -> AdmissionRecord:
        """Undo a claim whose turn never started (the claim's two updates reversed).

        Order: epoch (``stale_epoch``); the row (``not_found``); a row already ``queued`` with no generation is returned unchanged; otherwise the row must be ``started`` with ``owner_epoch == epoch`` and this ``generation``, the session's ``runtime_generation`` must equal ``generation``, and no worker execution and no steering transfer may be bound to ``(epoch, generation)``, else ``stale_generation``; ``batch`` (the other members' ids to their ``queued_owner_epoch``) must name exactly the execution's other members, else ``invalid_params``. Every member goes back to ``queued`` with its ``queued_owner_epoch`` and no generation (each ``seq`` unchanged) and ``runtime_generation`` back to ``generation - 1``; no revision bump. The execution's turn record goes too: that turn never ran.
        """
        ...

    def settle(self, *, epoch: int, admission_id: str, generation: int, outcome: Literal['completed', 'interrupted', 'rejected', 'failed'], result: Mapping[str, Any] | None = None, transfers: SteerTransfers | None = None, boundary: TurnBoundary | None = None, turn_rows: TurnRows | None = None) -> AdmissionRecord:
        """Settle a started admission.

        Order: outcome (``invalid_params``); epoch; the row (``not_found``); its session (``not_found``); the composite fence (started, owned by ``epoch``, at ``generation``, the session at ``generation``; else ``stale_generation``); then: its workers retire, ``boundary`` closes the turn on the current physical transcript, ``result`` is stored compacted and encoded, the row goes terminal, the steering ``transfers`` settle (delivered ones ``steered`` on ``completed`` else ``interrupted``, undelivered ones queued again), the session revision bumps. Every member of the row's execution settles identically in the same write: ``boundary`` closes the turn once, ``result`` is stored for each member (compacted against that member's own text), every member goes terminal with ``outcome``.

        The execution's turn record, if its claim began one, ends in this write with ``turn_rows`` (:class:`TurnRows`), as it does in :meth:`resolve_unknown`. A record that cannot be written is logged and never refuses the settlement.
        """
        ...

    def cancel(self, *, epoch: int, admission_id: str) -> AdmissionRecord:
        """Cancel a queued admission: ``unknown`` refuses ``unknown_execution``; ``started`` or an in-flight steer refuses ``stale_generation``; a queued row goes terminal ``cancelled``; a terminal row is returned unchanged. The session's queue hold is unchanged: the other held rows stay held."""
        ...

    def hold_queue(self, *, epoch: int, session_id: str, request_ids: Iterable[str]) -> frozenset[str]:
        """Add ``request_ids`` to the session's durable queue hold (a person's Stop): :meth:`claim` refuses ``queue_held`` for a head or sibling it names, across owner restarts, until :meth:`release_queue_hold` or an ``admit`` with ``resumes_hold``. Forgets the hold's releaser. Order: each id (``invalid_params``), epoch, session (``not_found``). Returns the whole hold."""
        ...

    def release_queue_hold(self, *, epoch: int, session_id: str, turn: str | None = None, asked: bool = False) -> bool:
        """Clear the session's queue hold (a person's Resume) and its releaser; epoch first. With ``turn`` (an admission id) only while that admission is the releaser or earned the release. ``asked`` keeps the time (``queue_release().asked_at``), also when nothing was held. True when a hold was cleared."""
        ...

    def earn_queue_release(self, *, epoch: int, session_id: str, turn: str) -> bool:
        """Store that ``turn``, the hold's releaser, earned the release (``queue_release().earned``): it stays across restarts and later turns until a :meth:`hold_queue` or a release. Epoch first. False when ``turn`` is not the releaser (a Stop came after it)."""
        ...

    def steer(self, *, epoch: int, admission_id: str, generation: int) -> tuple[AdmissionRecord, bool]:
        """Hand a queued admission to its FIFO's running claim: an already committed transfer replays ``(row, False)``; a row not queued refuses ``admission_started``; no started claim at ``(epoch, generation)`` on its target refuses ``session_idle``; else the row is terminal ``steering`` bound to the claim, ``(row, True)``."""
        ...

    def revert_steer(self, *, epoch: int, admission_id: str, generation: int) -> bool:
        """Queue a transfer whose text never reached the claim's agent again at its original ``seq``; False when the claim's settlement already decided it."""
        ...

    def mark_unknown(self, *, epoch: int, admission_id: str, generation: int, transfers: SteerTransfers | None = None) -> Literal['unknown', 'terminal']:
        """Mark this owner's started admission ``unknown`` after its settlement failed: another owner or generation refuses ``stale_generation``; a terminal or unknown row answers its status; a queued row refuses ``stale_generation``; else the row and every other started member of its execution go ``unknown``, its transfers settle (delivered ones ``interrupted``, others queued again) and the session revision bumps."""
        ...

    def rehome_queued(self, *, epoch: int, old_session_id: str, new_session_id: str, principal_prefix: str) -> builtins.list[str]:
        """Move the old owner's queued ``principal_prefix*`` admissions to ``new_session_id``, keeping ids, request ids and ``seq``, re-keying their digests; a moved row in the old session's queue hold (:meth:`queue_hold`) joins the new session's hold in the same write; where any row has facts, the new session's Stop holds a moved row that sorts ahead of a row it holds, and a moved ``coalesce_key`` leaves one queued row there, the newest, in the first one's place and hold (the others are cancelled); nothing moves behind an ``unknown`` row; both revisions bump when any moved. Returns the moved ids in FIFO order."""
        ...

    def retarget_local_automation(self, *, epoch: int, session_id: str, principal_id: str, old_targets: Iterable[str], new_target: str) -> builtins.list[str]:
        """Point the queued ``principal_id`` automation rows whose ``local_automation_v1.target`` is in ``old_targets`` at ``new_target``, re-keying their digests; nothing moves behind an ``unknown`` row; the revision bumps when any moved."""
        ...

    def recover(self, *, epoch: int) -> int:
        """Boot recovery: stale child workers retire, foreign-epoch live workers go ``unknown``, foreign-epoch in-flight steers settle ``interrupted``, and foreign-epoch started admissions go ``unknown`` (a grouped execution's members all share its epoch, so they go together); returns how many admissions it marked."""
        ...

    def resolve_unknown(self, *, epoch: int, admission_id: str, generation: int, notice: str | None = None, captured: CapturedResult | None = None, owner_settle: bool = False) -> AdmissionRecord:
        """The operator's resolution of an ``unknown`` admission.

        A row already terminal at ``generation`` (``interrupted``, or with a stored result) replays; a row not ``unknown`` at ``generation`` refuses ``stale_generation``. ``captured`` commits (outcome and stored result) when the row's ``owner_epoch`` is ``epoch``; then the discarded-turn closer runs, with ``notice`` unless ``captured`` committed; the workers retire, the row goes terminal and the revision bumps. Every ``unknown`` member of the row's execution resolves identically in the same write (one closer, ``captured`` stored for each member, each terminal with the same outcome).

        ``owner_settle`` (the owner settling a lost chat turn itself, never an operator's Discard): an already-terminal row refuses ``stale_generation`` instead of replaying, so exactly one caller wins the transition and may announce it.
        """
        ...

    def record_wait(self, *, epoch: int, admission_id: str, generation: int, first_observed_at: float, deadline_at: float) -> AdmissionWait:
        """Record that this claim's turn is waiting for its route (evidence only; grants no resume or replay). The record's ``reason`` is :data:`WAIT_ROUTE_UNREACHABLE`.

        Order: values (times finite, ``deadline_at >= first_observed_at``, else ``invalid_params``); epoch; the row (``not_found``); the composite fence of ``settle`` (``stale_generation``). A record already held at this fence keeps its earlier ``first_observed_at`` and earlier ``deadline_at``; a record of another fence is replaced. Answers the stored wait, ``claim_status`` set to ``started``.
        """
        ...

    def clear_wait(self, *, epoch: int, admission_id: str, generation: int) -> bool:
        """Drop this claim's wait before its turn continues or stops: epoch (``stale_epoch``); True when a record at ``(epoch, generation)`` was deleted, False when none was (a record of another fence is left alone). ``claim``, ``return_claim``, ``settle`` and ``resolve_unknown`` drop the row's record in their own writes (a returned claim's generation is reused; a resolved row leaves no stale record)."""
        ...

    def record_stop_cause(self, *, epoch: int, admission_id: str, generation: int, cause: str) -> None:
        """Keep why the owner stopped this claim's turn, for every member of its execution, until the claim ends: the owner may exit before the turn settles. Order: ``cause`` (non-empty text, else ``invalid_params``); epoch; the row (``not_found``); the composite fence of ``settle`` (``stale_generation``). ``claim``, ``return_claim``, ``settle`` and ``resolve_unknown`` drop it in their own writes; ``resolve_unknown`` without a committed ``captured`` first stores ``stopped_result(cause)`` as the member's result."""
        ...

    def compact_api_payloads(self, *, admission_ids: Sequence[str]) -> int:
        """One write: each given row re-read under the candidate predicate and, when ``session_rules.api_payloads.compacted_api_payload`` changes its payload, rewritten with it; ``payload_digest`` is untouched. Returns the rows written."""
        ...

    def unheld_media(self, references: Sequence[Mapping[str, Any]], *, after_id: int, retain_history: bool, media_root: str) -> UnheldMedia:
        """One write transaction that writes nothing: the held paths (live admissions' media, API media of every row, live hosted prompts' documents under ``media_root``, and transcript mentions above ``after_id`` when ``retain_history``) and the given references not held."""
        ...

    def record_retired_media(self, references: Sequence[Mapping[str, Any]]) -> None:
        """Record durable media retirement candidates, keyed by path digest, first write wins."""
        ...

    def drop_retired_candidates(self, keys: Sequence[str]) -> None:
        """Delete collected candidate keys."""
        ...

    # Reads

    def find(self, *, principal_id: str, session_id: str, request_id: str) -> AdmissionRecord | None:
        """The live row at its exact (principal, target, request) identity."""
        ...

    def match(self, *, request_id: str | None = None, admission_id: str | None = None, principal_id: str | None = None, session_id: str | None = None, include_retired: bool = False) -> builtins.list[AdmissionRecord]:
        """Live rows matching every given filter, in ``seq`` order; ``include_retired`` appends the API tombstones carrying ``request_id`` that match the other filters."""
        ...

    def list(self, *, session_id: str, pending_only: bool = True) -> builtins.list[AdmissionRecord]:
        """The session's rows in ``seq`` order; pending is ``queued``, ``started`` or ``unknown``."""
        ...

    def get(self, *, admission_id: str) -> AdmissionRecord | None:
        """The live row, else its terminal tombstone, else ``None``."""
        ...

    def queue_hold(self, *, session_id: str) -> frozenset[str]:
        """The request ids of the session's queue hold (:meth:`hold_queue`); empty when nothing is held."""
        ...

    def hold_releaser(self, *, session_id: str) -> str | None:
        """The admission whose completed turn is to release the session's queue hold (``claim``'s ``past_hold``), across restarts; ``None`` after a later :meth:`hold_queue` or a release."""
        ...

    def queue_release(self, *, session_id: str) -> QueueRelease:
        """What is stored about letting the session's saved rows run (:class:`QueueRelease`)."""
        ...

    def steer_evidence(self, *, admission_id: str) -> SteerEvidence | None:
        """The delivery evidence a transfer that reached the claim's agent and then ended ``interrupted`` settled with (``settle``/``mark_unknown`` take it as the truthy ``transfers`` value; a bare ``True`` is ``unknown``): ``consumed`` when a model response came back from a request carrying it, ``needs_confirmation`` when it was sent and none came back. ``None`` for any other admission. It never changes the outcome."""
        ...

    def latest_admission(self, *, session_id: str, payload_marker: str) -> AdmissionRecord | None:
        """The session's newest row by ``seq``, of any status, whose decoded payload holds the top-level key ``payload_marker``; ``None`` when no row does."""
        ...

    def settled_result(self, *, admission_id: str, epoch: int | None = None, generation: int | None = None) -> AdmissionResult | None:
        """The row and its stored result. Without ``epoch``: the row (``not_found``), ``None`` unless it is terminal with a stored result. With ``epoch`` and ``generation``: epoch, the row (``not_found``), its owner (``stale_generation``); a row not terminal answers with result ``None``; a terminal row without a stored result refuses ``storage_unavailable``."""
        ...

    def wait(self, *, admission_id: str) -> AdmissionWait | None:
        """The recorded wait of a matching ``started`` or ``unknown`` claim, otherwise ``None``. Writes nothing."""
        ...

    def stop_cause(self, *, admission_id: str) -> str | None:
        """The recorded Stop cause of a ``started`` or ``unknown`` row at the generation it was recorded for (a later owner may have adopted the turn), otherwise ``None``; a stored value that does not read is no cause here and in ``resolve_unknown``, with one warning. Writes nothing."""
        ...

    def retired_replay(self, *, epoch: int, principal_id: str, session_id: str, request_id: str, payload: Mapping[str, Any], intent: Literal['queue', 'steer', 'redirect'] = 'queue') -> AdmissionRecord | None:
        """``None`` for a live target; on a retired target the tombstone of the exact retry, ``not_found`` for an unseen identity, ``admission_conflict`` with :data:`ADMITTED_REQUEST_CONFLICT` for another digest."""
        ...

    def pending_targets(self, *, statuses: frozenset[str], principal_id: str | None = None) -> frozenset[str]:
        """The distinct targets holding an admission in ``statuses`` (and of ``principal_id`` when given)."""
        ...

    def list_unknown(self) -> builtins.list[AdmissionRecord]:
        """Every ``unknown`` admission in ``seq`` order."""
        ...

    def has_pending(self, *, session_ids: Sequence[str] = (), statuses: frozenset[str] | None = None) -> bool:
        """Whether a row targets one of ``session_ids`` (any target when empty) with a status in ``statuses`` (any status when ``None``)."""
        ...

    def ledger_busy(self, session_id: str, target: str) -> bool:
        """A queued, started or unknown admission on ``session_id``, or a live worker on ``session_id`` or ``target``."""
        ...

    def webhook_ingress_payloads(self, *, chat_id: str) -> builtins.list[Mapping[str, Any]]:
        """Payloads of the signed webhook ingress admissions for ``chat_id``: ``native_text_v1.source`` names the chat on platform ``webhook`` and carries no ``automation``."""
        ...

    def unfinalized_webhook_admissions(self) -> builtins.list[str]:
        """Ids of terminal webhook ingress admissions with a generation whose ``webhook`` session has not ended."""
        ...

    def terminal_ids(self, admission_ids: Sequence[str]) -> frozenset[str]:
        """The given ids that are terminal, live or tombstoned."""
        ...

    def api_compaction_candidates(self) -> builtins.list[str]:
        """Terminal API admissions carrying an inline image beside committed media, or a client history outside ``responses:``."""
        ...

    def history_mentions(self, references: Sequence[Mapping[str, Any]]) -> Optional[tuple[int, frozenset[str]]]:
        """The highest ``messages.id`` and the reference paths a transcript row up to it mentions by their ``<sha256>/<name>`` tail, raw or JSON-escaped. None while the store cannot tell yet (``SessionMaintenance.index_archives``), also without references: then any path may be mentioned."""
        ...

    def settled_media(self) -> builtins.list[Sequence[Mapping[str, Any]]]:
        """The ``attachments_v1`` and ``native_text_v1`` media lists of terminal admissions, one list per row."""
        ...

    def retired_candidates(self, kind: Literal['media', 'spillover']) -> builtins.list[tuple[str, Any]]:
        """``(key, decoded value)`` of the durable retirement candidates of ``kind`` in key order."""
        ...
