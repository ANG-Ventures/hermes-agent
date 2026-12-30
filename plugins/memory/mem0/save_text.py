"""What the model is told about saving (the prompt block and memory_conclude's schema, by the live capture mode), forgetting and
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
          "Use memory_conclude for a durable fact that must be stored now.",
    False: "Auto-capture is OFF: turns are not saved, so what must persist across sessions, save "
           "deliberately with memory_conclude.",
}
_CONCLUDE_WHEN = {
    True: "Auto-capture is ON and keeps part of each turn; use this for a fact that must be stored now.",
    False: "Auto-capture is OFF, so this is the PRIMARY way memories get saved.",
}


def prompt_block(user_id: str, *, read_only: bool, capturing: bool) -> str:
    state = "Active, read-only" if read_only else "Active"
    head = (
        "# Fleet Memory\n"
        f"{state}. User: {user_id}.\n"
        "Recall with memory_search; memory_profile for an overview. "
    )
    if read_only:
        return head + _READ_ONLY
    return head + _BLOCK_WHEN[capturing] + (
        " When you learn something durable about the user or "
        "their environment — a preference, a standing decision or correction, an account/device/topology fact, a "
        "long-lived plan or constraint — save it with memory_conclude in that turn, proactively, "
        "without being asked. Do NOT save work-narration, status, or transient state."
    )


# "Word for word" on ``backend: hindsight`` is its recall setting ``fleet_saved_text`` (README "Saves"): on in production.
def conclude_schema(capturing: bool) -> dict[str, Any]:
    return {
        "name": "memory_conclude",
        "description": (
            "Deliberately store ONE durable fact about the user or their stable environment in the "
            "fleet memory store. A search returns it word for word, so put exact ids, paths and numbers in it. "
            + _CONCLUDE_WHEN[capturing] + " Save proactively "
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
    "name": "memory_forget",
    "description": (
        "SOFT, REVERSIBLE REDACTION. Mark a memory in the fleet memory store obsolete so it stops surfacing in recall, "
        "WITHOUT destroying it (it can be restored). This is the SAFE DEFAULT for "
        "'this is no longer true / superseded'. Prefer this over memory_delete unless "
        "data must genuinely not exist. By-id (read-before-forget); a gated by-filter "
        "path requires a dry-run then a confirm_token. restore=true un-forgets.\n"
        "CAVEAT (self-host): forget = reversible REDACTION, not erasure. The original "
        "content stays in the shared store as plaintext. For anything that must "
        "genuinely NOT EXIST (secrets, wrong/sensitive data), use memory_delete — it is the "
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
    "name": "memory_delete",
    "description": (
        "HARD, IRREVERSIBLE. Physically remove a memory from the fleet memory store — it "
        "CANNOT be restored. Use ONLY for wrong/sensitive data that must not exist; "
        "for 'no longer true' prefer memory_forget (reversible). By-id (read-before-"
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


def destructive_schemas(by_fact: bool, *, atomic: bool = False, config: dict | None = None) -> list[dict[str, Any]]:
    note = _FACT_IDS_NOTE if by_fact else ""
    if atomic:
        note += (" Use memory_id or memory_ids, or a literal filter (3–500 characters). "
                 "Batches stop on failure; earlier changes stand. Check each result and any unconfirmed key.")
        def keyed(schema, description):
            props = dict(schema["parameters"]["properties"])
            if schema is _DELETE_SCHEMA and (config or {}).get("hindsight_direct_delete_cap") is True:
                props["force"] = {"type": "boolean", "description": "Lift the review cap only for confirmed filters or linked deletes, not direct IDs."}
            props["filter"] = {"type": "string", "description": "Literal fact substring. Preview first, then repeat with confirm_token."}
            return {"name": schema["name"], "description": description + note,
                    "parameters": {"type": "object", "properties": props, "additionalProperties": False}}
        return [keyed(_FORGET_SCHEMA, "Hide obsolete memories from recall without erasing them. Prefer this to deletion. "
                      "restore=true takes the IDs a forget returned: a fact: ID restores that fact, a document ID ALL its forgotten "
                      "facts; never replaced or scrubbed facts."),
                keyed(_DELETE_SCHEMA, "IRREVERSIBLE: erase memories including archives. Prefer memory_forget for obsolete information. "
                      "Always preview delete_linked and repeat with confirm_token. A live inferred link stops the chain.")]
    return [{**s, "description": s["description"] + note} for s in (_FORGET_SCHEMA, _DELETE_SCHEMA)]


def write_failure_text(exc: Exception) -> str:
    """Whether a failed write was applied, for the tool reply. Names no memory id."""
    from .capture_drain import _classify_add_error, _status_from_msg
    if (getattr(exc, "facts", None) or {}).get("changed"):   # Hindsight: some facts of one memory
        return "The change was applied to a PART of the memory. Re-issue it to finish, or do the opposite (forget, restore) to undo it."
    if getattr(exc, "not_applied", False):
        return "The change was NOT applied. Re-issue it in a few minutes."
    if getattr(exc, "which_facts", {}).get("facts_unknown"):   # a restore that names them; a status guessed from the text may be wrong
        return "The change may NOT have been applied. Re-issue it when the store is back."
    code = _status_from_msg(f"{type(exc).__name__} {exc}".lower())
    why = f"HTTP {code}" if code else "no answer from the store"
    kind = _classify_add_error(exc)
    if kind == "deterministic_client_error":
        return f"The change was NOT applied: the store rejected it ({why})."
    was = "was NOT applied" if code == 503 or kind == "not_sent" else "may NOT have been applied"
    return f"The change {was} ({why}). Re-issue it when the store is back."
