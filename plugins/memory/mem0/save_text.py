"""What the model is told about saving: the prompt block and mem0_conclude's schema, by the live capture mode."""

from __future__ import annotations

from typing import Any

_READ_ONLY = (
    "This profile cannot save memories: "
    "put a durable fact the user should keep in your reply or handoff instead."
)
# Keyed by whether turns are captured now. The gate keeps only part of a captured turn, so ON still asks for saves.
_BLOCK_WHEN = {
    True: "Auto-capture is ON: turns are captured automatically, but only in part. "
          "Use mem0_conclude for a durable fact that must be stored now.",
    False: "Auto-capture is OFF: turns are not saved, so what must persist across sessions, save "
           "deliberately with mem0_conclude.",
}
_CONCLUDE_WHEN = {
    True: "Auto-capture is ON and keeps part of each turn; use this for a fact that must be stored now.",
    False: "Auto-capture is OFF, so this is the PRIMARY way memories get saved.",
}


def prompt_block(user_id: str, *, read_only: bool, capturing: bool) -> str:
    state = "Active, read-only" if read_only else "Active"
    head = (
        "# Mem0 Memory\n"
        f"{state}. User: {user_id}.\n"
        "Recall with mem0_search; mem0_profile for an overview. "
    )
    if read_only:
        return head + _READ_ONLY
    return head + _BLOCK_WHEN[capturing] + (
        " When you learn something durable about the user or "
        "their environment — a preference, a standing decision or correction, an account/device/topology fact, a "
        "long-lived plan or constraint — save it with mem0_conclude in that turn, proactively, "
        "without being asked. Do NOT save work-narration, status, or transient state."
    )


# Not "verbatim": on ``backend: hindsight`` a save is rewritten into facts (README "Saves"). Card t_93ecfcc0 changes that
# behaviour; when it is live, this text and mem0_remember's can promise it again.
def conclude_schema(capturing: bool) -> dict[str, Any]:
    return {
        "name": "mem0_conclude",
        "description": (
            "Deliberately store ONE durable fact about the user or their stable environment. The store may "
            "rewrite it into one or more facts, so it can come back in other words and an exact id, path "
            "or number can be lost. " + _CONCLUDE_WHEN[capturing] + " Save proactively "
            "the moment you learn something durable; do not wait to be asked.\n"
            "SAVE when you learn: a preference or taste; a standing decision or directive; a correction "
            "to something previously believed; an account / device / service / credential pointer "
            "(not the secret itself); durable environment or topology (hosts, IPs, paths, tools, how "
            "things are wired); a long-lived plan, goal, or constraint. One fact per call; phrase it as "
            "a standalone declarative fact that will still make sense months from now. A rule or decision of the "
            "owner is refused without its message id in the same sentence.\n"
            "Do NOT save: work-narration or what you did this turn (built, ran, tested, committed, "
            "pushed, deployed, verified, reviewed); status / progress / ETA / cost / token counts; "
            "PR / issue / commit / SHA / phase-done / task-state; transient state that will be stale in "
            "a week; anything already obvious from a stable doc. When in doubt between a durable user "
            "fact and session exhaust, save the fact and skip the exhaust."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "conclusion": {"type": "string", "description": "The single durable fact to store, as a standalone declarative sentence."},
            },
            "required": ["conclusion"],
        },
    }
