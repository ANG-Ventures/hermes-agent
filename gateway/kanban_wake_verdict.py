"""The verdict block a wake helper ends with: its actions, its shape and the parser (RC-1)."""
from __future__ import annotations

import json
import re
import secrets
from typing import Any

from gateway import kanban_wake_wide as wake_wide

ACTIONS = frozenset({"complete", "request_changes", "redispatch", "retry", "surface", "handled",
                     "comment_why_waits", "acknowledge", "approve"})
WHY_WAITS_FIELDS = ("pr_state", "last_operator_action", "flips_when")
_VERDICT_OPEN = "<<<BOOMERANG-VERDICT"
_VERDICT_RE = re.compile(
    r"<<<BOOMERANG-VERDICT\s+nonce=(?P<nonce>[0-9a-f]+)>>>\s*(?P<body>.*?)\s*<<<END-VERDICT>>>", re.S)


def _first_line(text: Any, limit: int = 300) -> str:
    lines = str(text or "").strip().splitlines()
    return lines[0][:limit] if lines else ""


class VerdictError(ValueError):
    pass


#: t_93adb918: the fixed reason each parse_verdict check raises (plus "<n> verdict blocks"). Parser strings
#: only: the child's text and the nonce never reach a reason, since a reason lands in the owner's chat.
VERDICT_REASONS = frozenset({
    "no verdict block", "malformed verdict block", "text after the verdict block", "nonce mismatch",
    "verdict body is not JSON", "verdict body is not a JSON object", "unknown action", "findings is not a list",
    "send-back without findings", "why_waits incomplete"})


def parse_verdict(entry: dict, final_message: Any) -> dict:
    """The one verdict block of the child's OWN final message, or :class:`VerdictError`.
    Exactly one block, last in the message, carrying this claim's nonce, valid JSON,
    a known action (and >= 1 finding on a send-back). Each check raises its own fixed reason."""
    text = final_message if isinstance(final_message, str) else ""
    blocks = text.count(_VERDICT_OPEN)
    if blocks == 0:
        raise VerdictError("no verdict block")
    if blocks != 1:
        raise VerdictError(f"{blocks} verdict blocks")
    m = _VERDICT_RE.search(text)
    if m is None:
        raise VerdictError("malformed verdict block")
    if "<<<" in text[m.end():] or "```" in text[m.end():]:
        raise VerdictError("text after the verdict block")
    if not secrets.compare_digest(m.group("nonce"), str(entry.get("verdict_nonce") or "")):
        raise VerdictError("nonce mismatch")
    body = m.group("body").strip()
    if body.startswith("```"):
        body = body.strip("`").strip()
        body = body[4:].strip() if body.startswith("json") else body
    try:
        verdict = json.loads(body)
    except ValueError as exc:
        raise VerdictError("verdict body is not JSON") from exc
    # Prism 5b4459d62a74: a non-string action (unhashable) or non-list findings would raise TypeError below.
    if not isinstance(verdict, dict):
        raise VerdictError("verdict body is not a JSON object")
    if not isinstance(verdict.get("action"), str) or verdict["action"] not in ACTIONS and not (
            verdict["action"] in wake_wide.ACTIONS and wake_wide.on(entry)):
        raise VerdictError("unknown action")
    if not isinstance(verdict.get("findings") or [], list):
        raise VerdictError("findings is not a list")
    if verdict["action"] == "request_changes" and not [
            f for f in verdict.get("findings") or [] if str(f).strip()]:
        raise VerdictError("send-back without findings")
    if verdict["action"] == "comment_why_waits":
        ww = verdict.get("why_waits")
        if not isinstance(ww, dict) or not all(_first_line(ww.get(k)) for k in WHY_WAITS_FIELDS):
            raise VerdictError("why_waits incomplete")
    return verdict
