"""A stopped landing job's status note, known by its comment id (t_b213fc7f).

A detached landing job that stops wakes a boomerang child, and the child's surfaced note then made hermes-home's approve
gate refuse the next landing of the same PR. That gate (``scripts/lib/operator_approve.py land_note``) now lets one note
through: the exact line the job wrote (``scripts/lib/landing_receipt.py``), in the comment whose id the executor recorded
here. The gateway is the only writer of that record, and it writes one only when the comment is everything the child said,
so a finding that was cut off or left in ``evidence`` never passes as a status note.

The card comment is one line of at most 300 characters, so almost no real note is whole there. What the child said is kept
beside it, in the claim's terminal record (``surfaced_text``, t_bd061fc5): the gate already reads that record to learn what
woke the child, and it outlives the claim. The comment stays short on purpose: card readers act on quoted text anywhere in
a comment, and a later line may forge a wake (t_718e6208).
"""
from __future__ import annotations

import json
import re
from itertools import chain
from typing import Any, Iterator, Optional

#: The most characters of child text one claim keeps. A longer text is left out whole, never cut: the gate then treats the
#: note as cut, as it does for a claim of an older gateway.
SURFACED_TEXT_MAX = 8000

MECHANICAL_WAKE_STEPS = (
    "1. Read the card: `hermes kanban --board {board} show {task_id}` (status, the comment thread, any "
    "`mechanical_wake` event's payload: its `source`, `episode` and `text`).",
    "2. Read what the event points at (a detached job's log path, the obligation rows it lists) read-only.",
    "3. Return `acknowledge` ONLY when nothing in it needs the card owner: the outcome is expected, already "
    "handled on the card, or already re-queued. Your summary becomes the one card comment. If anything needs a "
    "decision (fix and re-queue, claim an obligation, answer a question), return `surface`. You cannot claim or "
    "resolve an obligation; acknowledging never stops its escalation clock.",
    # t_b213fc7f: hermes-home scripts/lib/landing_receipt.py writes that line; operator_approve.land_note reads it back.
    "4. When the card's newest `[detached-run]` comment ends with a line `<job> ended rc=<n> and reported no merge: "
    "...` and you have NOTHING to report beyond that line (no finding, no red check, no order, no open question), "
    "return `surface` with that line, copied exactly, as the whole summary and `\"evidence\": []` and nothing above the "
    "block but `Delegation ID: <id>`. With anything else to say, write your own summary and do not start from that line.",
)


def mechanical_wake_brief(entry: dict) -> str:
    fields = {"board": entry.get("board") or "default", "task_id": entry["task_id"]}
    return "Do this read:\n" + "\n".join(s.format(**fields) for s in MECHANICAL_WAKE_STEPS) + "\n"


def _split(message: str, delegation_id: str) -> tuple:
    """``(pairs, outside)`` of a message that passed ``parse_verdict``: the block's keys and values as written, a key
    written twice included, and the text around the block, empty when that is only the delegation ID."""
    above, _, rest = message.partition("<<<BOOMERANG-VERDICT")
    block, _, below = rest.rpartition("<<<END-VERDICT>>>")
    pairs = json.loads(block[block.index("{"):block.rindex("}") + 1], object_pairs_hook=list)
    outside = f"{above}\n{below}".strip()
    said = re.sub(r"(?i)delegation id|[\s:`*.]", "", outside.replace(delegation_id, ""))
    return pairs, outside if said else ""


def is_whole(verdict: dict, comment: str, message: str, delegation_id: str) -> bool:
    """True when ``comment`` holds every word the child said: nothing cut from the summary, no evidence or findings beside
    it, no other key in the block, no key written twice (json.loads keeps the last one only, Prism 3200269e35d7), and no
    text outside it but the delegation ID (Prism 4ef29766edd8: a finding written there reaches neither the card nor the
    owner). ``message`` has passed ``parse_verdict``, so it holds one block around one JSON object."""
    pairs, outside = _split(message, delegation_id)
    return (verdict.get("summary") == comment and not outside and len(pairs) == len(verdict) and verdict.keys() <= {"action", "summary", "evidence", "findings"}
            and not verdict.get("evidence") and not verdict.get("findings"))


def _said(value: Any, name: str = "") -> Iterator[str]:
    """Every value in a verdict value, one string each, under its own key (``name: value``). Two values are never joined:
    ``["send", "back"]`` is no send-back (Prism 04571096f603). A pair of the block is a tuple (``_split``); the key it sits
    under is a string of its own. No recursion: json reads deeper than a recursive walk can go (Prism c7edb1b8fea6)."""
    todo = [(value, name)]
    while todo:
        value, name = todo.pop()
        if isinstance(value, list) and value:
            todo += [(item, name) for item in reversed(value)]
            continue
        if isinstance(value, tuple):
            todo.append((value[1], value[0].strip()))
            value = None
        text = "" if value is None or value == [] else str(value).strip()
        text = f"{name}: {text}" if name and text else name or text
        if text:
            # A lone surrogate stays escaped: stored as is, the claim and its handback would be lost (Prism d7aa1da9fdb6).
            yield text.encode("utf-8", "backslashreplace").decode("utf-8")


def surfaced_text(action: str, message: str, delegation_id: str) -> Optional[list[str]]:
    """Everything the child said, for the claim's terminal record: the summary with all its lines, each value of the
    evidence and the findings, any other key, and the text outside the block. One string each (``_said``), so that a
    reader never joins words of two values into a phrase nobody wrote. None when it is longer than ``SURFACED_TEXT_MAX``. ``message`` has passed
    ``parse_verdict``."""
    pairs, outside = _split(message, delegation_id)
    parts = [(value, "" if key in ("summary", "evidence", "findings") else key.strip())
             for key, value in sorted(pairs, key=lambda pair: pair[0] != "summary")   # stable: the summary first
             if key != "action" or value != action]
    said, size = [], 0
    for text in chain.from_iterable(_said(*part) for part in [*parts, (outside, "")]):
        said.append(text)
        size += len(text)
        if size > SURFACED_TEXT_MAX:   # stop here: a long key over many values is large only once it is written out
            return None
    return said or None


def text_field(entry: dict, result: dict, message: Any) -> dict[str, Any]:
    """The claim field for a surfaced verdict, empty when there is nothing whole to keep. Mechanical wakes only: no other
    row has a reader, and the claim archive is read whole. ``whole`` is in ``result`` only when the child's own verdict was
    read, so the executor's own error text is never passed off as the child's."""
    if entry.get("row") != "mechanical_wake" or "whole" not in result:
        return {}
    text = surfaced_text(result["action"], str(message), str(entry["delegation_id"]))
    return {"surfaced_text": text} if text else {}


def id_row(entry: dict, comment_id: int, now: str) -> dict[str, Any]:
    """The ledger row that names the comment. A second ``close``, because hermes-home's delegation-watchdog.py pages on
    an event kind it does not know."""
    return {"event": "close", "delegation_id": entry["delegation_id"], "closed_at": now, "reason": "completed",
            "surfaced_comment": comment_id, "wake_event": int(entry["event_id"])}
