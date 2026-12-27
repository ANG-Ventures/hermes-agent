"""What the model is told about saving (the prompt block and mem0_conclude's schema, by the live capture mode), forgetting and
deleting."""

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


# --- Destructive tools (gated; appended only when destructive_tools_enabled) ---

# Added to both descriptions while mem0.json ``hindsight_curate`` is on (backend hindsight).
_FACT_IDS_NOTE = (
    "\nIDS: a search result's `id` (fact:...) names that one fact. Its `document_id` names everything "
    "remembered from the same conversation turn; pass that only to take all of it. An `id` without fact: "
    "names a whole saved text, as shown."
)

_FORGET_SCHEMA: dict[str, Any] = {
    "name": "mem0_forget",
    "description": (
        "SOFT, REVERSIBLE REDACTION. Mark a memory obsolete so it stops surfacing in recall, "
        "WITHOUT destroying it (it can be restored). This is the SAFE DEFAULT for "
        "'this is no longer true / superseded'. Prefer this over mem0_delete unless "
        "data must genuinely not exist. By-id (read-before-forget); a gated by-filter "
        "path requires a dry-run then a confirm_token. restore=true un-forgets.\n"
        "CAVEAT (self-host): forget = reversible REDACTION, not erasure. The original "
        "content stays in the shared store as plaintext. For anything that must "
        "genuinely NOT EXIST (secrets, wrong/sensitive data), use mem0_delete — it is the "
        "only true removal."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "memory_id": {"type": "string", "description": "Single memory id to forget (or restore)."},
            "memory_ids": {"type": "array", "items": {"type": "string"}, "description": "Batch of memory ids to forget."},
            "filter": {"type": "string", "description": "Natural-language/structured filter for bulk forget (dry-run first, returns a confirm_token)."},
            "confirm_token": {"type": "string", "description": "Token from a prior dry-run; required to execute a by-filter forget."},
            "reason": {"type": "string", "description": "Short, NON-sensitive reason (shown in the tombstone). Do not echo sensitive content."},
            "restore": {"type": "boolean", "description": "Un-forget: restore a previously-forgotten memory_id to its original text."},
            "force": {"type": "boolean", "description": "Override the soft review cap (still bounded by hard ceilings/floors)."},
        },
        "required": [],
    },
}

_DELETE_SCHEMA: dict[str, Any] = {
    "name": "mem0_delete",
    "description": (
        "HARD, IRREVERSIBLE. Physically remove a memory from the shared store — it "
        "CANNOT be restored. Use ONLY for wrong/sensitive data that must not exist; "
        "for 'no longer true' prefer mem0_forget (reversible). By-id (read-before-"
        "delete); a gated by-filter path requires a dry-run then a confirm_token and "
        "is capped. delete_linked also removes the superseded chain (counted); when "
        "there is one, a dry-run and a confirm_token come first."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "memory_id": {"type": "string", "description": "Single memory id to hard-delete."},
            "memory_ids": {"type": "array", "items": {"type": "string"}, "description": "Batch of memory ids to hard-delete."},
            "filter": {"type": "string", "description": "Natural-language/structured filter for bulk delete (dry-run first, returns a confirm_token)."},
            "confirm_token": {"type": "string", "description": "Token from a prior dry-run; required to execute a by-filter delete, or one with linked memories."},
            "delete_linked": {"type": "boolean", "description": "Also delete the superseded/linked chain (default false; full chain counted against caps)."},
            "force": {"type": "boolean", "description": "Override the soft review cap up to the hard ceiling (never beyond)."},
        },
        "required": [],
    },
}


def destructive_schemas(by_fact: bool) -> list[dict[str, Any]]:
    note = _FACT_IDS_NOTE if by_fact else ""
    return [{**s, "description": s["description"] + note} for s in (_FORGET_SCHEMA, _DELETE_SCHEMA)]
