"""Shape gate for a block that waits on a human (t_2fecb5d0).

A ``needs_input`` block is a question for a person. On board default, 6 of 44
sampled human-wait blocks (30 days to 2026-11-25) did not say what was needed,
why, or how to answer, so the operator had to open the card to find out.
The worker-facing entrypoints (``kanban_block`` and ``hermes kanban block``) refuse
such a block unless the reason carries ``Need:``, ``Why:`` and ``How to reply:``.

Untouched: every other kind, and a ``needs_input`` block whose ``unblock_when:``
lines all name a non-human predicate (a PR merge, a card finishing, a time).
Internal callers of ``kanban_db.block_task`` (dispatcher parks) never pass here.

Kill switch: ``kanban.human_ask_shape: off`` in the board home or profile config.
Idea mined from dellanio/hermes-kanban-empowered (ke/worker_guard.py, ke/asks.py);
no code taken.
"""

from __future__ import annotations

import re
from typing import Optional

HUMAN_WAIT_KIND = "needs_input"

# unblock_when predicates that clear without a person answering.
NON_HUMAN_PREDICATES = frozenset({"pr_merged", "card_done", "after"})

_UNBLOCK_WHEN = re.compile(r"(?im)^[ \t]*unblock_when:(.*)$")
# A predicate exempts only with a target: ``pr_merged:o/r#1``, not ``pr_merged`` or ``pr_merged:``.
_NON_HUMAN_PRED = re.compile(r"(?i)^[ \t]*(" + "|".join(sorted(NON_HUMAN_PREDICATES)) + r"):[ \t]*\S")
# A field counts only when its value (up to the next label or line end) holds a word,
# so an empty field, ``Need: | Why: ...`` or ``Need: - Why: ...`` is still missing.
_LABELS = ("Need:", "Why:", "How to reply:")
_NOT_LABEL = r"(?!need:|why:|how to reply:)"
_FIELDS = tuple(
    (label, re.compile(r"(?i)(?:^|[\s.;|/])" + re.escape(label.lower())
                       + r"(?:" + _NOT_LABEL + r"[^\n])*?" + _NOT_LABEL + r"\w"))
    for label in _LABELS
)
# The refusal's own placeholders: a field still holding one was copied, not filled in.
_PLACEHOLDERS = (
    "<the one decision or action you need from the operator>",
    "<what it unblocks, or what breaks without it>",
    "<the exact reply, e.g. 'A' or 'B', a time, or a command to run>",
)


def _missing(reason: str) -> list:
    for placeholder in _PLACEHOLDERS:
        reason = reason.replace(placeholder, "")
    return [label for label, rx in _FIELDS if not rx.search(reason)]


REFUSAL = (
    "refused: a needs_input block waits on a human, so its reason must say what you need, "
    "why, and how to answer. Missing: {missing}. Use this shape:\n"
    f"  Need: {_PLACEHOLDERS[0]}\n"
    f"  Why: {_PLACEHOLDERS[1]}\n"
    f"  How to reply: {_PLACEHOLDERS[2]}\n"
    "    A) <option>   B) <option>   (optional lettered options)\n"
    "  unblock_when: ruling:<card>-<topic>\n"
    "A wait on a PR, a card or a time is not a human wait: use kind=dependency, "
    "kind=deferred, or unblock_when: pr_merged:<o/r#n> / card_done:<id>."
)


def enabled() -> bool:
    """``kanban.human_ask_shape`` (board home first, then profile); default on."""
    try:
        from hermes_cli import kanban_db as kb

        value, _src = kb._kanban_review_setting("human_ask_shape", "on")
    except Exception:
        return True
    return str(value).strip().lower() not in {"off", "false", "0", "no"}


def is_human_wait(kind: Optional[str], reason: Optional[str], wait=None) -> bool:
    if kind != HUMAN_WAIT_KIND:
        return False
    preds = _UNBLOCK_WHEN.findall(reason or "")
    if wait:
        machine = NON_HUMAN_PREDICATES | {'pr_deployed', 'host_up', 'episode_closed', 'router_health',
                                         'event', 'obligation_resolved', 'placement_rule_cleared', 'job', 'host_load'}
        specs = [wait] if isinstance(wait, str) else wait
        if any(str(spec).partition(':')[0] not in machine for spec in specs):
            return True
        if not preds:
            return False
    return not (preds and all(_NON_HUMAN_PRED.match(p) for p in preds))


def shaped_for_machine(reason: str) -> str:
    """Append the missing Need/Why/How lines to a block a program (not a model it can
    re-prompt) files on a worker's behalf, e.g. the native-worker handback, which gets ONE
    board call. The worker's own reason stays first, so a pager or a one-line board view
    still shows it."""
    if refusal(HUMAN_WAIT_KIND, reason) is None:
        return reason
    filler = {
        "Need:": "Need: an answer to the block above.",
        "Why:": "Why: the worker stopped and cannot ask again this run.",
        "How to reply:": "How to reply: comment the answer on the card, then unblock it.",
    }
    missing = [filler[label] for label in _missing(reason)]
    return reason.rstrip() + "\n" + "\n".join(missing)


def refusal(kind: Optional[str], reason: Optional[str], wait=None) -> Optional[str]:
    """The house refusal text for a malformed human-wait block, else ``None``."""
    if not is_human_wait(kind, reason, wait) or not enabled():
        return None
    missing = _missing(reason or "")
    if not missing:
        return None
    return REFUSAL.format(missing=", ".join(missing))
