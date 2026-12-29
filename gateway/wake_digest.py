"""What a ``[wake digest]`` turn says about each card it folds, and the release rows it owes (t_2600c6bf).

``gateway.run_busy`` decides WHICH wakes fold (t_fae510f4). This module builds the text and the metadata.

12-28: an operator-read hold on hermes-home#21825 reached its session as one line of an 18-card digest, cut at 160
characters inside the card title: no PR number, no reason, and no row in ``logs/kanban-wake-releases``.

Bounds: a card is one line. A line cut from the wake's own text holds ``_LINE_MAX`` characters; a mechanical wake's
line, which its producer builds with the PR first, holds ``_ACTION_LINE_MAX``.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Iterable

from gateway.kanban_wake_freshness import META_KEY, card_entry

#: Event metadata: the line a digest shows for this wake instead of the first line of its text.
DIGEST_LINE_KEY = "wake_digest_line"
_LINE_MAX = 160
_ACTION_LINE_MAX = 600
_PR_REF = re.compile(r"([\w.-]+/[\w.-]+)(?:#|/pull/)(\d+)")
_SENTENCE_END = re.compile(r"[.!?](?=\s+[A-Z`\"(])")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _first_line(text: Any) -> str:
    return next((ln.strip() for ln in str(text or "").splitlines() if ln.strip()), "")


def _pr_ref(text: Any) -> str:
    match = _PR_REF.search(str(text or ""))
    return f"{match[1]}#{match[2]}" if match else ""


def _mechanical_parts(item: dict) -> tuple[str, str]:
    """``(PR reference, first sentence of the reason)``. The PR comes from the producer's own fields; one that only
    the reason's text names is marked ``names``, since it can be another card's PR."""
    payload = item.get("payload") or {}
    reason = str(item.get("reason") or "")
    line = _first_line(reason)
    end = _SENTENCE_END.search(line)
    pr = payload.get("pr")
    own = _pr_ref(f"{payload['repo']}#{pr}" if payload.get("repo") else pr) or _pr_ref(payload.get("episode"))
    named = "" if own else _pr_ref(reason)
    return own or (named and f"names {named}"), line[:end.end()] if end else line


def mechanical_line_meta(items: Iterable[dict], describe: Callable[[dict], str]) -> dict:
    """Metadata for a one-card owner wake that carries a mechanical wake: every PR reference first, then the first
    sentence of each reason, then the wake's other events. ``{}`` for any other wake."""
    prs: list[str] = []
    said: list[str] = []
    others: list[str] = []
    for item in items:
        if item.get("trigger") != "mechanical_wake":
            others.append(_clip(" ".join(describe(item).split()), _LINE_MAX))
            continue
        pr, sentence = _mechanical_parts(item)
        said.append(sentence or describe(item))
        if pr and pr not in prs:
            prs.append(pr)
    if not said:
        return {}
    head = f"{', '.join(prs)}: " if prs else ""
    return {DIGEST_LINE_KEY: _clip(head + "; then ".join(said + others), _ACTION_LINE_MAX)}


def _entries(event: Any) -> list[dict]:
    """The wake's release-log entries. Their text is left out: the digest carries it, and a digest is never narrowed."""
    cards = (getattr(event, "metadata", None) or {}).get(META_KEY)
    return [{**c, "text": ""} for c in cards if isinstance(c, dict)] if isinstance(cards, list) else []


def set_line(line: dict, event: Any, card: str, kind: str) -> None:
    """Make *event* the wake this card's digest line shows and logs."""
    meta = getattr(event, "metadata", None) or {}
    entries = _entries(event)
    line["text"] = meta.get(DIGEST_LINE_KEY) or _clip(_first_line(event.text), _LINE_MAX)
    # A boomerang turn's text is the child's read, the only full copy (Prism c4c851944a6d). The release log counts a
    # wake with a delegation as that read delivered, so it is kept whole whatever its sub-kind says.
    keep = meta.get("wake_sub") == "boomerang" or any(e.get("delegation_id") for e in entries)
    line["full"] = (event.text or "") if keep else ""
    line["entries"] = entries or [card_entry(None, card, [kind], None, "")]   # a wake sent with a card id only


def add_other(state: dict, event: Any) -> None:
    """A wake that names no single card keeps its whole text and the entries of every card it carries."""
    state["other"].append(getattr(event, "text", None) or "")
    state["other_entries"].extend(_entries(event))


def refresh(digest: Any) -> None:
    """Rebuild the digest's text and its per-card release entries from its state."""
    state = digest._wake_digest
    digest.text = _render(state)
    digest.metadata[META_KEY] = [e for line in state["cards"].values() for e in line["entries"]] + state["other_entries"]


def _render(state: dict) -> str:
    """``[wake digest] N more cards need you: t_a, t_b`` + one line per card + the whole text of
    every folded wake that names no card."""
    cards, other = state["cards"], state["other"]
    n = len(cards)
    head = f"[wake digest] {n} more card{'s' if n != 1 else ''} need you: {', '.join(cards) or '-'}"
    if other:
        head += f" (+{len(other)} other wake{'s' if len(other) != 1 else ''} below)"
    lines = [head, "These wakes arrived past the session's wake budget; each card is named once. Read a card "
                   "with `hermes kanban show <id>` before acting on it."]
    for card, line in cards.items():
        lines.append(f"- {card} ({', '.join(line['kinds'])}): {line['text']}")
    for card, line in cards.items():   # the child's read, kept whole (Prism c4c851944a6d)
        if line["full"]:
            lines.append(f"--- {card}, the child's read:\n{line['full']}")
    for text in other:
        lines.append(f"---\n{text}")
    return "\n".join(lines)
