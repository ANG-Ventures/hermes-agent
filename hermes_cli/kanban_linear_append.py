"""Linear comment append: offline coordinator over the pending-operation store (t_33130aa2).

OFFLINE, opt-in. Nothing calls it yet: no network, no credentials, no CLI, config or dispatch wiring. It drives
one comment append through :mod:`hermes_cli.kanban_linear_comment_ops` (reserve / lookup / list_pending /
confirm; it adds no storage of its own) and a transport the caller injects.

Rules it enforces:

* **Begin is always a first send.** :meth:`AppendCoordinator.begin` mints a fresh one-use invocation UUID
  (``uuid4``, never derived from the body, a task or a run) and reserves it. Because nobody else can hold that
  UUID, the reservation is necessarily new, so ``begin`` never mistakes a resumed operation for a first send.
  ``reserve`` alone cannot tell the two apart (a replay returns the same pending row), which is why the caller
  does not supply the invocation id here.
* **Target verified before anything is reserved or sent.** ``begin`` asks the transport where the issue lives
  (``locate``). An unknown issue, an issue in another workspace or team, or a lookup failure is
  :data:`CONFLICT` with ``handle=None``: nothing reserved, nothing sent, zero ``create`` calls.
* **The write carries the enrolled scope.** ``create`` receives the same :class:`ReadScope` the readback uses,
  never a bare issue id, so the transport can refuse a write outside the enrollment.
* **Durable before send.** ``create`` is called only after ``reserve`` has committed. A storage failure raises
  before any transport call.
* **One send, ever.** ``create`` is called at most once per operation, inside ``begin``. :meth:`resume` never
  sends: not after a dropped response, not on a missing or lagged readback, not after process loss.
* **Readback is the receipt.** The ``create`` return value and its exceptions are ignored. Only a scoped
  :class:`~hermes_cli.kanban_linear_comment_ops.CommentReadback` that matches the reservation exactly (comment
  id, workspace, team, issue, expected provider actor, exact body bytes) followed by a committed ``confirm``
  yields :data:`COMMITTED`.
* **Provider actor is not the worker.** ``provider_actor`` is the identity the provider shows as the comment's
  author (for example the app user). ``worker_id`` is who asked; it is never stored as, or compared to, the
  author, and a ``worker_id`` equal to ``provider_actor`` is refused.
* **Mismatch is not retried.** A readback with the wrong scope, author or body (including a provider-normalised
  body) is :data:`CONFLICT`. Nothing is resent; the operation stays pending in the store for an operator.
* **Foreign handles reveal nothing.** :meth:`resume` of a handle owned by another enrollment or provider actor
  returns :data:`CONFLICT` with no handle and no comment id, and calls no transport callback.
* **No text in errors.** Outcomes carry fixed reason codes; transport exception messages are dropped.

Transport (three narrow callbacks, all supplied by the caller):

* ``locate(issue_id) -> ReadScope | None`` reads where the issue lives now (workspace, team, issue). ``None``
  means unknown or not visible to these credentials; raising means "cannot verify". Read-only.
* ``create(scope, comment_id, body) -> object`` sends one comment with the client-chosen id to ``scope.issue_id``.
  Its result is ignored; raising means "uncertain", not "failed".
* ``read(scope, comment_id) -> CommentReadback | None`` reads ONE comment by id inside ``scope``
  (:class:`ReadScope`: workspace, team, issue). ``None`` means "not visible (yet)"; raising means "read outage".

What ``create`` MUST enforce itself (the coordinator cannot): ``locate`` runs before the write, so an issue can
move to another team or workspace between the check and the send. The transport must make the write
conditional on ``scope`` at the provider, in the same request (the provider refuses or the request names the
team/workspace it must land in), and raise without writing when the issue is no longer in ``scope``. A
transport that can only post by bare issue id does not meet this contract and must not be used. If the issue
moves after a successful write, the scoped read stops seeing the comment: the operation stays :data:`PENDING`
(``readback_absent``) and is never resent; reconciling it is an operator decision.

Adapter contract (future CLI / worker; their current signatures are unchanged by this module):

1. Build one :class:`AppendCoordinator` per store path, enrollment, provider actor and transport.
2. ``out = coord.begin(issue_id, body, worker_id=...)``. ``COMMITTED``: done. ``PENDING``: persist or print
   ``out.handle`` and stop; never call ``begin`` again for the same intent (that is a second comment by design).
   ``CONFLICT`` with ``out.handle is None`` (``target_*``): nothing was reserved or sent. ``CONFLICT`` with a
   handle: surface ``out.reason`` to an operator; do not resend.
3. Later (another process, after a restart): ``coord.resume(handle)`` until ``COMMITTED`` or ``CONFLICT``.
   :meth:`pending_handles` lists every unfinished handle in this coordinator's scope.

Limits: an operation whose process died between ``reserve`` and ``create`` reads back absent forever and stays
``PENDING``; abandoning or re-sending it is an operator decision this module does not make. ``body`` must be
passed to ``begin`` only; the store keeps its hash, never the text.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Callable, List, Optional

from hermes_cli import kanban_linear_comment_ops as ops
from hermes_cli.kanban_linear_comment_ops import CommentReadback, StorePath
from hermes_cli.kanban_linear_intake import Enrollment

COMMITTED = "committed"
PENDING = "pending"
CONFLICT = "conflict"

# Reason codes: fixed strings, never provider or body text.
R_CONFIRMED = "confirmed"
R_SEND_UNCERTAIN = "send_uncertain"          # create raised; readback did not settle it
R_READBACK_ABSENT = "readback_absent"        # comment not visible in scope (yet)
R_READ_OUTAGE = "read_outage"                # read callback raised
R_READBACK_INVALID = "readback_invalid"      # read callback returned something that is not a CommentReadback
R_READBACK_MISMATCH = "readback_mismatch"    # wrong id, scope, author or body: not confirmed, not resent
R_CONFIRM_FAILED = "confirm_failed"          # remote matched, local commit failed: resume to finish
R_FOREIGN_SCOPE = "foreign_scope"            # handle belongs to another enrollment or provider actor
R_UNKNOWN_HANDLE = "unknown_handle"
R_TARGET_UNKNOWN = "target_unknown"          # locate found no such issue: nothing reserved or sent
R_TARGET_MISMATCH = "target_mismatch"        # issue lives outside the enrollment: nothing reserved or sent
R_TARGET_UNVERIFIED = "target_unverified"    # locate raised or returned garbage: nothing reserved or sent


@dataclass(frozen=True)
class ReadScope:
    """The only place the read callback may look: one issue in one workspace and team."""
    workspace_id: str
    team_id: str
    issue_id: str


LocateFn = Callable[[str], Optional[ReadScope]]
CreateFn = Callable[[ReadScope, str, str], object]
ReadFn = Callable[[ReadScope, str], Optional[CommentReadback]]


@dataclass(frozen=True)
class AppendTransport:
    locate: LocateFn
    create: CreateFn
    read: ReadFn


@dataclass(frozen=True)
class AppendOutcome:
    """Result of begin/resume. ``handle`` is the invocation UUID to pass to :meth:`AppendCoordinator.resume`."""
    status: str                  # COMMITTED | PENDING | CONFLICT
    reason: str                  # one of the R_* codes
    handle: Optional[str]
    comment_id: Optional[str]
    sent: bool                   # True only when THIS call invoked create


class AppendCoordinatorError(ValueError):
    """Coordinator misconfiguration or a refused argument. Nothing was reserved or sent."""


class AppendCoordinator:
    def __init__(self, store: StorePath, enrollment: Enrollment, provider_actor: str,
                 transport: AppendTransport) -> None:
        if not isinstance(transport, AppendTransport) or not callable(transport.locate) \
                or not callable(transport.create) or not callable(transport.read):
            raise AppendCoordinatorError("linear append: transport needs locate, create and read callbacks")
        if not isinstance(provider_actor, str) or not provider_actor:
            raise AppendCoordinatorError("linear append: provider_actor is required")
        self._store = store
        self._enr = enrollment
        self._actor = provider_actor
        self._t = transport

    # -- public -------------------------------------------------------------------------------------------

    def begin(self, issue_id: str, body: str, *, worker_id: str) -> AppendOutcome:
        """Reserve a fresh operation, send it once, read it back. Every call is a NEW comment."""
        if not isinstance(worker_id, str) or not worker_id:
            raise AppendCoordinatorError("linear append: worker_id is required")
        if worker_id.strip().lower() == self._actor.strip().lower():
            raise AppendCoordinatorError("linear append: worker_id must not be the provider actor")
        target = ReadScope(self._enr.workspace_id, self._enr.team_id, issue_id)
        try:
            where = self._t.locate(issue_id)
        except Exception:  # noqa: BLE001 - cannot verify the target; message dropped on purpose
            return AppendOutcome(CONFLICT, R_TARGET_UNVERIFIED, None, None, False)
        if where is None:
            return AppendOutcome(CONFLICT, R_TARGET_UNKNOWN, None, None, False)
        if not isinstance(where, ReadScope):
            return AppendOutcome(CONFLICT, R_TARGET_UNVERIFIED, None, None, False)
        if where != target:
            return AppendOutcome(CONFLICT, R_TARGET_MISMATCH, None, None, False)
        handle = str(uuid.uuid4())  # fresh and one-use: the reservation below is necessarily new
        op = ops.reserve(self._store, handle, self._enr, issue_id, self._actor, body)  # commits before send
        send_failed = False
        try:
            self._t.create(ReadScope(op.workspace_id, op.team_id, op.issue_id), op.comment_id, body)
        except Exception:  # noqa: BLE001 - outcome is uncertain, never "failed"; message dropped on purpose
            send_failed = True
        out = self._settle(op, sent=True)
        if out.status == PENDING and send_failed and out.reason == R_READBACK_ABSENT:
            return AppendOutcome(PENDING, R_SEND_UNCERTAIN, handle, op.comment_id, True)
        return out

    def resume(self, handle: str) -> AppendOutcome:
        """Read-only reconciliation of an existing operation. Never calls create."""
        op = ops.lookup(self._store, handle)
        if op is None:
            return AppendOutcome(CONFLICT, R_UNKNOWN_HANDLE, None, None, False)
        if (op.enrollment_id, op.workspace_id, op.team_id, op.actor) != (
                self._enr.enrollment_id, self._enr.workspace_id, self._enr.team_id, self._actor):
            return AppendOutcome(CONFLICT, R_FOREIGN_SCOPE, None, None, False)  # reveal nothing, call nothing
        if op.status == ops.CONFIRMED:
            return AppendOutcome(COMMITTED, R_CONFIRMED, op.invocation_id, op.comment_id, False)
        return self._settle(op, sent=False)

    def pending_handles(self) -> List[str]:
        """Unfinished handles in this coordinator's enrollment and provider actor, oldest first."""
        return [o.invocation_id for o in ops.list_pending(self._store)
                if (o.enrollment_id, o.workspace_id, o.team_id, o.actor)
                == (self._enr.enrollment_id, self._enr.workspace_id, self._enr.team_id, self._actor)]

    # -- internal -----------------------------------------------------------------------------------------

    def _settle(self, op: ops.CommentOp, *, sent: bool) -> AppendOutcome:
        def out(status: str, reason: str) -> AppendOutcome:
            return AppendOutcome(status, reason, op.invocation_id, op.comment_id, sent)

        scope = ReadScope(op.workspace_id, op.team_id, op.issue_id)
        try:
            rb = self._t.read(scope, op.comment_id)
        except Exception:  # noqa: BLE001 - outage; message dropped on purpose
            return out(PENDING, R_READ_OUTAGE)
        if rb is None:
            return out(PENDING, R_READBACK_ABSENT)
        if not isinstance(rb, CommentReadback):
            return out(PENDING, R_READBACK_INVALID)
        try:
            ops.confirm(self._store, op.invocation_id, rb)
        except (ops.CommentReceiptMismatch, ops.CommentOpInputError):
            return out(CONFLICT, R_READBACK_MISMATCH)
        except ops.CommentOpStorageError:
            return out(PENDING, R_CONFIRM_FAILED)
        return out(COMMITTED, R_CONFIRMED)
