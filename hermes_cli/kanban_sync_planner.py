"""Pure, bounded change planner over one :func:`kanban_db_capture.read_batch` result.

Offline building block for a later one-way sync backend. It opens no connection, reads no file,
sends nothing, persists nothing and acknowledges nothing. Its only input is what one capture read
returned (``revision`` and up to ``limit`` items) plus the enrollment that read was made under; its
output is a :class:`Plan`:

* ``groups``: the batch grouped by affected card, one targeted read per card (``reads``). A link
  change appears in the group of BOTH endpoints. Each group keeps every source key
  ``(kind, key, generation)`` it was built from, the typed link (``link_kind``) when the link still
  exists, and the endpoints of a removed link (taken from the key, which survives the delete).
* ``unresolved``: items whose affected card cannot be named from the capture API. A comment
  tombstone is the standing case: :func:`kanban_db_capture.read_batch` returns ``state=None`` and
  the key is only the comment id, so the owning card is not representable. The planner does not
  guess an owner, does not drop the item and never offers it for acknowledgement.
* ``starved``: the batch was full (``len(items) == limit``) and nothing in it was resolvable.
  ``read_batch`` is ordered oldest generation first and has no cursor or offset, and unresolved
  keys are never acknowledged here, so once ``limit`` of them sit at the head every later batch
  returns the same keys and newer changes are never reached. The plan says so explicitly instead of
  spinning; widening the read or resolving those keys is a decision for the caller.
* ``paused``: the enrollment's sender flag. Capture continues while paused; the plan still
  classifies the batch (nothing is lost) but emits no reads and offers nothing for acknowledgement.

Cost: the planner is linear in the batch, never in the board. A sender that reads one batch, runs
``plan.reads`` and acknowledges ``plan.ackable()`` after delivery touches only changed cards; an
unchanged board yields an empty batch and an empty plan.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import islice
from typing import Iterable, Optional

from hermes_cli.kanban_db_capture import KINDS, Enrollment, Item

LINK_SEP = ">"
SQLITE_ROWID_MAX = 2**63 - 1


class PlanError(ValueError):
    """The input is not a single bounded capture batch this planner can trust."""


@dataclass(frozen=True)
class SourceKey:
    kind: str
    key: str
    generation: int


@dataclass(frozen=True)
class CardChange:
    source: SourceKey
    removed: bool


@dataclass(frozen=True)
class CommentChange:
    source: SourceKey
    comment_id: int
    retained: bool  # kept by a retention move, still logically present


@dataclass(frozen=True)
class LinkChange:
    source: SourceKey
    parent_id: str
    child_id: str
    link_kind: Optional[str]  # None when the link is removed
    removed: bool


@dataclass(frozen=True)
class CardGroup:
    card_id: str
    card: Optional[CardChange]
    comments: tuple[CommentChange, ...]
    links: tuple[LinkChange, ...]

    def sources(self) -> tuple[SourceKey, ...]:
        out = [] if self.card is None else [self.card.source]
        out += [c.source for c in self.comments]
        out += [link.source for link in self.links]
        return tuple(out)


@dataclass(frozen=True)
class Unresolved:
    source: SourceKey
    reason: str


@dataclass(frozen=True)
class Plan:
    namespace: str
    enrollment_id: str
    revision: int
    paused: bool
    limit: int
    batch_size: int
    groups: tuple[CardGroup, ...]
    unresolved: tuple[Unresolved, ...]

    @property
    def batch_full(self) -> bool:
        return self.batch_size >= self.limit

    @property
    def starved(self) -> bool:
        """Full batch and nothing resolvable: the next read returns the same head."""
        return self.batch_full and not self.groups and bool(self.unresolved)

    @property
    def reads(self) -> tuple[str, ...]:
        """Targeted card reads, one per affected card; none while paused."""
        return () if self.paused else tuple(g.card_id for g in self.groups)

    def resolved_sources(self) -> tuple[SourceKey, ...]:
        """Every resolved source key, each once (a link sits in two groups)."""
        seen: dict[SourceKey, None] = {}
        for group in self.groups:
            for src in group.sources():
                seen.setdefault(src, None)
        return tuple(seen)

    def ackable(self) -> tuple[tuple[str, str, int], ...]:
        """Triples a sender MAY pass to ``ack`` after it delivered the groups. Never includes
        unresolved keys; empty while paused. The planner itself acknowledges nothing."""
        if self.paused:
            return ()
        return tuple((s.kind, s.key, s.generation) for s in self.resolved_sources())


def _link_endpoints(key: str) -> Optional[tuple[str, str]]:
    # The capture key is ``parent || '>' || child`` with no escaping: a key with more than one
    # separator cannot be split back into its endpoints unambiguously.
    if key.count(LINK_SEP) != 1:
        return None
    parent_id, _, child_id = key.partition(LINK_SEP)
    if not parent_id or not child_id:
        return None
    return parent_id, child_id


def _comment_id(key: str) -> Optional[int]:
    # A comment key is the SQLite rowid as canonical ASCII decimal (``str(int)``). ``str.isdigit``
    # also accepts non-ASCII digits (superscripts raise in ``int``; other scripts' decimals convert
    # and could alias a real id), so require exactly ASCII 0-9, no sign, no leading zero, in range.
    if not key or len(key) > 19 or not (key.isascii() and key.isdecimal()) or key[0] == "0":
        return None
    value = int(key)
    return value if value <= SQLITE_ROWID_MAX else None


def plan_batch(
    revision: int,
    items: Iterable[Item],
    *,
    enrollment: Enrollment,
    limit: int,
) -> Plan:
    """Plan targeted reads for one ``read_batch(..., limit=limit)`` result. Pure."""
    if not isinstance(limit, int) or limit < 1:
        raise PlanError(f"limit must be a positive int: {limit!r}")
    # Read at most limit + 1 items: one past the bound is enough to reject an oversized input
    # without consuming the rest of it.
    batch = list(islice(items, limit + 1))
    if len(batch) > limit:
        raise PlanError(f"batch exceeds limit {limit}")
    if revision < 1:
        raise PlanError(f"revision must be >= 1: {revision!r}")

    cards: dict[str, CardChange] = {}
    comments: dict[str, list[CommentChange]] = {}
    links: dict[str, list[LinkChange]] = {}
    unresolved: list[Unresolved] = []
    seen: set[tuple[str, str]] = set()

    for item in batch:
        if item.kind not in KINDS:
            raise PlanError(f"unknown kind {item.kind!r}")
        if (item.kind, item.key) in seen:
            raise PlanError(f"duplicate key {item.kind}:{item.key} (not one read_batch result)")
        seen.add((item.kind, item.key))
        if item.generation < 1 or item.generation > revision:
            raise PlanError(
                f"{item.kind}:{item.key} generation {item.generation} outside 1..{revision}"
            )
        src = SourceKey(item.kind, item.key, item.generation)
        state = item.state

        if item.kind == "card":
            if state is not None and state.get("id") != item.key:
                unresolved.append(Unresolved(src, "card state id does not match key"))
                continue
            cards[item.key] = CardChange(src, removed=state is None)
            continue

        if item.kind == "comment":
            comment_id = _comment_id(item.key)
            if comment_id is None:
                unresolved.append(Unresolved(src, "comment key is not a comment id"))
                continue
            if state is None:
                unresolved.append(Unresolved(
                    src, "comment removed: owning card is not in the capture key or state"))
                continue
            owner = state.get("task_id")
            if not owner:
                unresolved.append(Unresolved(src, "comment state has no owning card"))
                continue
            comments.setdefault(owner, []).append(
                CommentChange(src, comment_id, bool(state.get("retained"))))
            continue

        ends = _link_endpoints(item.key)
        if ends is None:
            unresolved.append(Unresolved(src, "link key does not split into two endpoints"))
            continue
        parent_id, child_id = ends
        if state is not None and (state.get("parent_id"), state.get("child_id")) != ends:
            unresolved.append(Unresolved(src, "link state endpoints do not match key"))
            continue
        change = LinkChange(
            src, parent_id, child_id,
            link_kind=None if state is None else state.get("kind"),
            removed=state is None,
        )
        links.setdefault(parent_id, []).append(change)
        if child_id != parent_id:
            links.setdefault(child_id, []).append(change)

    affected = sorted(set(cards) | set(comments) | set(links))
    groups = tuple(
        CardGroup(
            card_id=cid,
            card=cards.get(cid),
            comments=tuple(sorted(comments.get(cid, ()), key=lambda c: c.comment_id)),
            links=tuple(sorted(links.get(cid, ()), key=lambda link: link.source.key)),
        )
        for cid in affected
    )
    return Plan(
        namespace=enrollment.namespace,
        enrollment_id=enrollment.enrollment_id,
        revision=revision,
        paused=enrollment.paused,
        limit=limit,
        batch_size=len(batch),
        groups=groups,
        unresolved=tuple(sorted(unresolved, key=lambda u: (u.source.generation, u.source.kind, u.source.key))),
    )
