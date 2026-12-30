"""memory_update: a memory's new text, in the store's one transaction. No state here: the client of atomic_delete does the asking.

The store hides the old text as superseded by the new one (its own successor relation) and writes the receipt with both ids.
"""
from . import atomic_delete as single
from . import owner_rule
from .capture_scrub import scan

MAX_CHARS = 3000   # the store's own limit (fleet_edit.MAX_CHARS)
SCHEMA = {
    "name": "memory_update",
    "description": (
        "Correct or reword ONE stored memory. In one step the old text stops surfacing and the new text can be found; the reply's "
        "new_id names it from then on. Prefer this to a forget and a new save. To undo it, memory_forget with the OLD id and "
        "restore=true. An id with fact: replaces that one fact; a document id replaces the whole saved text. If the reply says "
        "unconfirmed, do not repeat it."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "memory_id": {"type": "string", "description": "The memory to edit, an id from memory_search."},
            "text": {"type": "string", "description": f"The whole new text, a standalone statement of at most {MAX_CHARS} characters. "
                                                      "Never a secret."},
            "reason": {"type": "string", "description": "Short, NON-sensitive reason, kept with the old text."},
        },
        "required": ["memory_id", "text", "reason"],
        "additionalProperties": False,
    },
}


def _refused(args) -> str:
    if set(args) != {"memory_id", "text", "reason"} or not all(isinstance(v, str) and v.strip() for v in args.values()):
        return "supply memory_id, text and reason, each a text that is not empty; one memory per call"
    if len(args["text"]) > MAX_CHARS:
        return f"the new text is over {MAX_CHARS} characters"
    if hits := sorted(set(scan(args["text"]) + scan(args["reason"]))):
        return f"the text or the reason looks like it contains a secret ({', '.join(hits)}). Store a pointer, never the secret"
    return owner_rule.refusal(args["text"])


def change(provider, client, args) -> dict:
    if not provider._updates():   # off: as if there were no such tool
        return {"error": "Unknown tool: memory_update"}
    if why := _refused(args):
        return {"tool": "memory_update", **single._no(why)}
    meta = provider._conclude_metadata({"dedup_hash": provider._bgr_norm_hash(args["text"])}, args["text"])
    # The store takes 500 characters of each; a longer list of citations is in the text itself.
    return single.change_one(provider, client, "memory_update", {"memory_id": args["memory_id"], "reason": args["reason"]},
                             edit={"text": args["text"], "metadata": {k: v for k, v in meta.items() if v and len(v) <= 500}})
