"""Research and measure/review cards carry a "deliverable is the attachment, do not publish" line (t_20466ca9).

2026-12-21: two research cards (t_01864be6, t_fae9bdb2, assignee athena) asked for an attached report; the worker
also put both on public here.now, naming the owner's company. ``kanban create`` now appends :data:`NO_PUBLISH_LINE`
to a card whose assignee is a research profile (``athena``, ``athena-*``) or whose body has a column-0
``kind:`` line naming ``measure`` or ``review``. A card that already carries the line, or a ``publish-ok:`` line
(it asks for publication), is left as written. The publish scripts (hermes-skills here.now/publish.sh, doc-share)
refuse from a worker on their own; this line is the half the worker reads first.
"""
from __future__ import annotations

import re
from typing import Optional

NO_PUBLISH_LINE = ("Deliverable: the attached file. Do not publish to here.now, docs.ace --backend here-now, or any "
                   "other outside service unless this card explicitly asks for it.")
RESEARCH_ASSIGNEES = ("athena",)   # and their model variants: athena-opus, athena-kimi
_KIND_LINE = re.compile(r"^kind:[ \t]*(.*?)[ \t\r]*$", re.IGNORECASE | re.MULTILINE)
_PUBLISH_OK = re.compile(r"^[ \t*_`-]*publish-ok[*_`]*[ \t]*:", re.IGNORECASE | re.MULTILINE)
_KINDS = frozenset({"measure", "review"})


def wants_no_publish_line(body: Optional[str], assignee: Optional[str]) -> bool:
    a = assignee or ""   # byte-exact: assignees are stored canonical (identifier-key lint)
    if any(a == r or a.startswith(r + "-") for r in RESEARCH_ASSIGNEES):
        return True
    for m in _KIND_LINE.finditer(body or ""):
        if _KINDS & {v.strip().lower() for v in m.group(1).split(",")}:
            return True
    return False


def add_no_publish_line(body: Optional[str], assignee: Optional[str]) -> Optional[str]:
    """``body`` with :data:`NO_PUBLISH_LINE` appended when the card wants it; else ``body`` unchanged."""
    if not wants_no_publish_line(body, assignee):
        return body
    text = body or ""
    if NO_PUBLISH_LINE in text or _PUBLISH_OK.search(text):
        return body
    return (text.rstrip("\n") + "\n\n" if text.strip() else "") + NO_PUBLISH_LINE
