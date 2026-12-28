"""A stopped landing job's status note, known by its comment id (t_b213fc7f).

A detached landing job that stops wakes a boomerang child, and the child's surfaced note then made hermes-home's approve
gate refuse the next landing of the same PR. That gate (``scripts/lib/operator_approve.py land_note``) now lets one note
through: the exact line the job wrote (``scripts/lib/landing_receipt.py``), in the comment whose id the executor recorded
here. The gateway is the only writer of that record, and it writes one only when the comment is everything the child said,
so a finding that was cut off or left in ``evidence`` never passes as a status note.
"""
from __future__ import annotations

import json
import re
from typing import Any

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


def is_whole(verdict: dict, comment: str, message: str, delegation_id: str) -> bool:
    """True when ``comment`` holds every word the child said: nothing cut from the summary, no evidence or findings beside
    it, no other key in the block, no key written twice (json.loads keeps the last one only, Prism 3200269e35d7), and no
    text outside it but the delegation ID (Prism 4ef29766edd8: a finding written there reaches neither the card nor the
    owner). ``message`` has passed ``parse_verdict``, so it holds one block around one JSON object."""
    above, _, rest = message.partition("<<<BOOMERANG-VERDICT")
    block, _, below = rest.rpartition("<<<END-VERDICT>>>")
    keys = [k for k, _ in json.loads(block[block.index("{"):block.rindex("}") + 1], object_pairs_hook=list)]
    outside = above + below
    said = re.sub(r"(?i)delegation id|[\s:`*.]", "", outside.replace(delegation_id, ""))
    return (verdict.get("summary") == comment and not said and len(keys) == len(verdict) and verdict.keys() <= {"action", "summary", "evidence", "findings"}
            and not verdict.get("evidence") and not verdict.get("findings"))


def id_row(entry: dict, comment_id: int, now: str) -> dict[str, Any]:
    """The ledger row that names the comment. A second ``close``, because hermes-home's delegation-watchdog.py pages on
    an event kind it does not know."""
    return {"event": "close", "delegation_id": entry["delegation_id"], "closed_at": now, "reason": "completed",
            "surfaced_comment": comment_id, "wake_event": int(entry["event_id"])}
