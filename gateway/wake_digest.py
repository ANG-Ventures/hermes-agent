"""The line a ``[wake digest]`` shows for each card it folds (t_2600c6bf). Text only: ``gateway.run_busy`` decides which
wakes fold (t_fae510f4).

12-28: an operator-read hold on hermes-home#21825 reached its session as one line of an 18-card digest, cut at 160
characters inside the card title: no PR number and no reason.

Bounds: a card is one line. A line cut from the wake's own text holds ``_LINE_MAX`` characters; a mechanical wake's
line, which its producer builds with the PR first, holds ``_ACTION_LINE_MAX``.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Iterable

#: Event metadata: the line a digest shows for this wake instead of the first line of its text.
DIGEST_LINE_KEY = "wake_digest_line"
_LINE_MAX = 160
_ACTION_LINE_MAX = 600
_THEN = "; then "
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
        said.append(sentence or " ".join(describe(item).split()))
        if pr and pr not in prs:
            prs.append(pr)
    if not said:
        return {}
    head = f"{', '.join(prs)}: " if prs else ""
    line = head + _THEN.join(said + others)
    if len(line) > _ACTION_LINE_MAX:   # share the room, so one long reason does not push the others past the cut
        room = max(1, (_ACTION_LINE_MAX - len(head)) // len(said) - len(_THEN))
        line = head + _THEN.join([_clip(s, room) for s in said] + others)
    return {DIGEST_LINE_KEY: _clip(line, _ACTION_LINE_MAX)}


def line_text(event: Any) -> str:
    """The text of *event*'s card line in a digest."""
    meta = getattr(event, "metadata", None) or {}
    return meta.get(DIGEST_LINE_KEY) or _clip(_first_line(event.text), _LINE_MAX)


def join_reads(kept: str, read: str) -> str:
    """The children's reads a waiting wake carries, with *read*: each once, none dropped."""
    if not read or read in kept:
        return kept
    return f"{kept}\n\n{read}" if kept else read


def merge_card_line(cards: dict, card: str, line: dict) -> None:
    """Fold another digest's *line* for *card* into *cards*. ``full`` is a child's read, the only full copy: the
    merge never drops or replaces one (Prism 4fbb1ac36284)."""
    mine = cards.setdefault(card, {"text": line["text"], "kinds": []})
    mine["kinds"].extend(line["kinds"])
    full = line.get("full")
    if full and not mine.get("full"):
        mine.update(text=line["text"], full=full)
    elif full and full != mine["full"]:
        mine["full"] += f"\n\n{full}"
