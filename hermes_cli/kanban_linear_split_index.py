"""The split (``ci3``) comment index: one card's index over several Linear attachments (t_e4777f23).

One attachment holds about 3,000 index entries. On a board with ``enrollment_profile: split`` the card's record keeps
its newest entries inline and names the others by slot and digest::

    <root>/<namespace>/<card>             comments: "ci3:<slot>.<sha256>[,...]:<ci2 payload of the inline entries>"
    <root>/<namespace>/<card>/ci3-<slot>  {"schema": PART_SCHEMA, "task_id": <card>, "part": "ci2:<payload>"}

The record alone says what the index is. A part is only ever written to a slot that no record names, and the record that
names it goes after it, so a run that dies between the two leaves the old index whole; the next one reuses the slot.
A part whose digest is not the one named is not that part. This module is pure: no request, no database.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional

from hermes_cli import kanban_linear_comment_index as ci

PREFIX, PART_SCHEMA = "ci3:", "hermes-kanban-linear/1-index"
PART_CHARS = 240_000      # one part's text: with its record around it, under the measured metadata and request bytes
FULL_CHARS = 180_000      # a shorter part is opened again when the record fills up, so parts stay few
MAX_SLOTS = 40            # an issue read lists 50 attachments
REFS_RESERVED = 1_100     # what a record leaves free for its references: 16 parts, over 40,000 comments
SIZING = PREFIX + " " * REFS_RESERVED   # stands for the index where only the rest of the record is measured
_REF = r"(?:0|[1-9][0-9]?)\.[0-9a-f]{64}"
_VALUE = re.compile(rf"ci3:((?:{_REF}(?:,{_REF})*)?):([A-Za-z0-9_-]*)")
_SLOT_URL = re.compile(r"/ci3-(?:0|[1-9][0-9]?)")


class Index(dict):
    """A decoded index. Its entries are never changed in place, so a copy of it shares them: the transport copies an
    issue for every comment it sends."""

    def __deepcopy__(self, memo: dict) -> "Index":
        return Index(self)


@dataclass(frozen=True)
class Part:
    slot: int
    digest: str
    entries: Index
    size: int


def is_split(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def part_url(record_url: str, slot: int) -> str:
    return f"{record_url}/ci3-{slot}"


def is_part_url(url: Any, record_url: str) -> bool:
    return (isinstance(url, str) and url.startswith(record_url)
            and _SLOT_URL.fullmatch(url[len(record_url):]) is not None)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _encode(entries: dict) -> str:
    return ci.encode(entries, max_labels=ci.MAX_ENTRIES)


def _decode(text: str) -> Index:
    return Index(ci.decode(text, max_labels=ci.MAX_ENTRIES))


def read(value: str, part_text: Callable[[int], Optional[str]], cache: dict) -> Optional[tuple[Index, list]]:
    """``(index, parts)`` of a record's ``comments`` value; ``part_text(slot)`` is what that slot holds now. None: a part
    the record names is not there. :class:`~hermes_cli.kanban_linear_comment_index.IndexRefused`: malformed. ``cache``
    keeps decoded parts by digest."""
    match = _VALUE.fullmatch(value)
    if match is None:
        raise ci.IndexRefused("split_shape")
    refs = [(int(slot), digest) for slot, _, digest in (r.partition(".") for r in match[1].split(",") if r)]
    if len({slot for slot, _ in refs}) != len(refs):
        raise ci.IndexRefused("split_slot")
    inline, parts = _decode(ci.PREFIX + match[2]), []
    for slot, digest in refs:
        text = part_text(slot)
        if not isinstance(text, str) or not text.isascii() or _digest(text) != digest:
            return None
        if digest not in cache:
            cache[digest] = _decode(text)
        parts.append(Part(slot, digest, cache[digest], len(text)))
    index = Index()
    for entries in (*(p.entries for p in parts), inline):
        index.update(entries)
    if len(index) != sum(len(p.entries) for p in parts) + len(inline):
        raise ci.IndexRefused("duplicate_id")
    return index, parts


def _value(parts: Iterable[Part], inline: dict) -> str:
    return f"{PREFIX}{','.join(f'{p.slot}.{p.digest}' for p in parts)}:{_encode(inline)[len(ci.PREFIX):]}"


def _varint(n: int) -> int:
    return max(1, (n.bit_length() + 6) // 7)


def _chunks(entries: dict) -> list:
    """``entries`` by local id, cut where the next one might pass :data:`PART_CHARS`. The same entries, or the same with
    newer ones after them, are cut at the same places."""
    out: list = []
    room = last = 0
    labels: set = set()
    for key in sorted(entries, key=int):
        entry, author = entries[key], entries[key].get("a")
        label = 1 + len(author) if author else 0
        fixed = 48 + 3 + 5   # uuid and digest, label number, time; at most
        cost = fixed + _varint(int(key) - last) + (label if author not in labels else 0)
        if cost > room:
            out.append({})
            room, labels, cost = PART_CHARS * 3 // 4 - 16, set(), fixed + _varint(int(key)) + label
        out[-1][key] = entry
        room, last = room - cost, int(key)
        labels.add(author)
    return out


def plan(index: dict, held: list, busy: set, fits: Callable[[str], bool]) -> tuple[str, list]:
    """``(comments value, [(slot, part text)])``: how to write ``index`` over a record that now has the parts ``held``.
    The parts go first, each to a slot not in ``busy``. ``fits``: whether a record with that value is small enough. A part
    whose entries did not change is kept, so most writes are the record alone."""
    kept = [p for p in held if all(index.get(k) == e for k, e in p.entries.items())]
    named = {k for p in kept for k in p.entries}
    loose = {k: e for k, e in index.items() if k not in named}
    if len(loose) <= PART_CHARS // 65:   # an entry takes at least 65 characters: more cannot fit
        value = _value(kept, loose)
        if fits(value):
            return value, []
    for part in kept:
        if part.size < FULL_CHARS:
            loose.update(part.entries)
    kept = [p for p in kept if p.size >= FULL_CHARS]
    free = iter(sorted(set(range(MAX_SLOTS)) - busy))
    new, chunks = [], _chunks(loose)
    while chunks:
        if len(chunks) == 1:
            value = _value(kept, chunks[0])
            if fits(value):
                return value, new
        slot, text = next(free, None), _encode(chunks[0])
        if slot is None:
            raise ci.IndexRefused("no_free_slot")
        kept.append(Part(slot, _digest(text), Index(chunks.pop(0)), len(text)))
        new.append((slot, text))
    value = _value(kept, {})
    if not fits(value):
        raise ci.IndexRefused("record_full")
    return value, new


class Layout:
    """What one run knows of a card's attachments. Reads lag writes, so a slot is free only when no record that may be in
    Linear names it: not the one last read, nor any sent since a read showed the last one sent."""

    def __init__(self) -> None:
        self.held: list = []       # the parts of the record as last read
        self.sent: dict = {}       # slot -> digest, as the last record sent names them
        self.named: set = set()    # every slot a record sent since then names
        self.wrote: dict = {}      # slot -> digest of the last part sent to it

    def was_read(self, parts: list) -> None:
        self.held = parts
        if {p.slot: p.digest for p in parts} == self.sent:
            self.named = set()

    def nothing_sent(self) -> None:
        """A dry run: what :meth:`write` laid out never left."""
        self.sent, self.named, self.wrote = {}, set(), {}

    def write(self, index: dict, fits: Callable[[str], bool]) -> tuple[str, list]:
        """:func:`plan` over the record as last read, without a part of it that this run has written over since."""
        held = [p for p in self.held if self.wrote.get(p.slot, p.digest) == p.digest]
        value, parts = plan(index, held, {p.slot for p in self.held} | self.named, fits)
        self.sent = {int(slot): digest for slot, _, digest in (
            r.partition(".") for r in value[len(PREFIX):].partition(":")[0].split(",") if r)}
        self.named |= set(self.sent)
        self.wrote.update((slot, _digest(text)) for slot, text in parts)
        return value, parts
