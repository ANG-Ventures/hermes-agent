"""``kanban create`` by the operator for a worker needs an explicit operator-read line (t_c2f03490).

hermes-home's landing rule (scripts/lib/operator_read.py, PR 15686) holds a PR only when its card body says
``operator-read: required``. The operator typed that line by hand and left it off three worker cards in two hours
on 2026-12-05 (t_2a41afba, t_197c36cc, t_4db30a6a); their PRs merged on a derived approve before the operator read
them.

:func:`refusal` refuses a create body that carries neither (or both) of

    operator-read: required            (with or without `` -- <why>``; FORMS says what each holds)
    operator-read: not-needed -- <reason>

when the caller holds the operator token, names no minter (``--created-by`` left at ``user``), is not a worker or
cron process, and the assignee is a worker (not ``human`` / ``human:*``). Machine minters pass ``--created-by``
and are unchanged. ``not-needed`` never matches the landing rule's FLAG (see REQUIRED_RE).
"""
from __future__ import annotations

import re
from typing import Optional

# hermes-home scripts/lib/operator_read.py FLAG, copied verbatim from ANG-Ventures/hermes-home#16170 head
# 72a7ee9fbdd033a1806b65137011bb4ed46462e1 (t_90d8166f): the marker counts ANYWHERE in the body unless a backtick or
# a quote (' " and the curly forms) sits directly before it. The approver, the lander and the handback hold read it.
REQUIRED_RE = re.compile(r"(?i)(?<![`'\"\u2018\u2019\u201c\u201d])operator-read:\s*required\b")
# hermes-home scripts/lib/operator_read.py NAMED, copied verbatim (hermes-home#20550, t_79b50dbb): the line with a
# reason holds the PR whatever paths it changes, in every repo; the bare line holds only kept-class paths.
NAMED_RE = re.compile(REQUIRED_RE.pattern + r"[ \t]*(?:--|\u2014)[^\n]*[^\W_]")
# Same placement rule as REQUIRED_RE (t_f231642e). Safe because REQUIRED_RE equals FLAG: whenever the approver sees
# `required`, this check sees it too and refuses "carries both", so a not-needed match can never let a body through
# that the approver holds. The quote guard keeps a quoted example from passing as the declaration.
# The reason needs a letter or digit on the same line: closing markup (``--**``) or ``_`` is not a reason.
NOT_NEEDED_RE = re.compile(
    r"(?im)(?<![`'\"\u2018\u2019\u201c\u201d])operator-read:\s*not-needed[ \t]*(?:--|\u2014)(?P<reason>[^\n]*)$")
_REASON_CHAR_RE = re.compile(r"[^\W_]")
# The refusal message's own placeholder, pasted as is, is not a reason either.
PLACEHOLDER = "<reason>"
# What each form does is hermes-home's landing rule (scripts/lib/merge_policy.py operator_needed); this text only names it.
FORMS = ("'operator-read: required -- <why>' (holds any PR of the card), "
         "'operator-read: required' (holds only a PR that changes a kept path, every PR while auto-approve is paused) or "
         "'operator-read: not-needed -- <reason>' (adds no hold; a kept path still waits for the operator)")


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
