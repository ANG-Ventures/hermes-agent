"""``kanban create`` by the operator for a worker needs an explicit operator-read line (t_c2f03490).

hermes-home's landing rule (scripts/lib/operator_read.py, PR 15686) holds a PR only when its card body says
``operator-read: required``. The operator typed that line by hand and left it off three worker cards in two hours
on 2026-12-05 (t_2a41afba, t_197c36cc, t_4db30a6a); their PRs merged on a derived approve before the operator read
them.

:func:`refusal` refuses a create body that carries neither (or both) of

    operator-read: required
    operator-read: not-needed -- <reason>

when the caller holds the operator token, names no minter (``--created-by`` left at ``user``), is not a worker or
cron process, and the assignee is a worker (not ``human`` / ``human:*``). Machine minters pass ``--created-by``
and are unchanged. ``not-needed`` never matches the landing rule's FLAG (``^\\W*operator-read:\\s*required\\b``).
"""
from __future__ import annotations

import re
from typing import Optional

# Same line shape as hermes-home operator_read.FLAG (leading markup allowed, line-anchored).
REQUIRED_RE = re.compile(r"(?im)^\W*operator-read:\s*required\b")
# The reason needs a letter or digit on the same line: closing markup (``--**``) or ``_`` is not a reason.
NOT_NEEDED_RE = re.compile(r"(?im)^\W*operator-read:\s*not-needed[ \t]*(?:--|\u2014)(?P<reason>[^\n]*)$")
_REASON_CHAR_RE = re.compile(r"[^\W_]")
# The refusal message's own placeholder, pasted as is, is not a reason either.
PLACEHOLDER = "<reason>"
FORMS = "'operator-read: required' or 'operator-read: not-needed -- <reason>'"


def _is_reason(text: str) -> bool:
    """A reason holds a letter or digit and is not the ``<reason>`` placeholder."""
    return bool(_REASON_CHAR_RE.search(text)) and PLACEHOLDER not in text.casefold()


def applies(assignee: Optional[str], created_by: Optional[str]) -> bool:
    """True for an operator-token, human-typed (no minter) create of a worker card."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_parser import HUMAN_CREATED_BY

    if not (assignee or "").strip() or kb.is_human_reviewer(assignee):
        return False
    if (created_by or HUMAN_CREATED_BY) != HUMAN_CREATED_BY:
        return False
    if kb.classify_create_origin() in (kb.CREATE_ORIGIN_WORKER, kb.CREATE_ORIGIN_CRON):
        return False
    return kb._operator_token_state() == "ok"


def refusal(body: Optional[str], assignee: Optional[str], created_by: Optional[str]) -> Optional[str]:
    """The one-line refusal, or None when the create may proceed."""
    if not applies(assignee, created_by):
        return None
    required = bool(REQUIRED_RE.search(body or ""))
    not_needed = any(_is_reason(m.group("reason")) for m in NOT_NEEDED_RE.finditer(body or ""))
    if required != not_needed:
        return None
    what = "carries both" if required else "carries neither"
    return f"an operator-minted worker card needs exactly one of {FORMS} in the body; this one {what}"
