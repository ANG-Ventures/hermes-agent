"""The line a ``[wake digest]`` shows for each card it folds (t_2600c6bf). Text only: ``gateway.run_busy`` decides which
wakes fold (t_fae510f4).

12-28: an operator-read hold on hermes-home#21825 reached its session as one line of an 18-card digest, cut at 160
characters inside the card title: no PR number and no reason.

Bounds: a card is one line. A line cut from the wake's own text holds ``_LINE_MAX`` characters; a mechanical wake's
line, which its producer builds with the PR first, holds ``_ACTION_LINE_MAX``.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Callable, Iterable, Optional

from agent.i18n import t
from agent.redact_cards import _card_spans, cut_like
from gateway.kanban_wake_freshness import _FOLD_NOTE, META_KEY, OBLIGATION_META_KEY

#: Event metadata: the line a digest shows for this wake instead of the first line of its text.
DIGEST_LINE_KEY = "wake_digest_line"
#: Event metadata, set by the producer (``kanban_boomerang_wake.resurface``): this wake's text is a boomerang child's
#: read, its only full copy. The display sub-kind does not say so: the read of a deadman page shows ``deadman``.
CHILD_READ_KEY = "wake_child_read"
RESURFACE_TRIGGER = "boomerang_wake_resurface"
#: Event metadata: the reads of earlier wakes that a card's slot carries under its newest notice, oldest first.
KEPT_READS_KEY = "wake_kept_reads"
#: A card keeps its newest reads, this many, in a slot, a digest line and a saved row (Prism 6497b094383b). The longest
#: read of a measured day was 3,064 characters, so about 24,500 in all. A list of reads that lost some starts with the
#: list of their ids (``_read_id``), so that one report lost in two places counts once.
MAX_READS = 8
#: What binds a wake to its conversation, and has its drop paged (``run_turn_prepare._hmwa_resolve_session``).
_PIN_KEYS = ("gateway_session_key", "gateway_session_id", "gateway_session_strict", "gateway_proven_session_id",
             "kanban_owner_wake")
_LINE_MAX = 160
_ACTION_LINE_MAX = 600
_THEN = "; then "
_PR_REF = re.compile(r"([\w.-]+/[\w.-]+)(?:#|/pull/)(\d+)")
_SENTENCE_END = re.compile(r"[.!?](?=\s+[A-Z`\"(])")


def _clip(text: str, limit: int) -> str:
    """*text* cut to *limit*, before a card number the cut would go through: no mask knows a part of one, and another copy
    of these words, masked, shows the four digits it lacks (Prism e430f3a0a9f7)."""
    if len(text) <= limit:
        return text
    cut = limit - 1
    numbers = ((groups[0][0], groups[-1][1]) for groups in _card_spans(text, strict=True, said=True))
    return text[:min((start for start, end in numbers if start < cut < end), default=cut)] + "…"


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


def whole_line(event: Any) -> dict:
    """Metadata: all that *event* says, as one line. Its handoff, review reason, red PR and unblocked children stand
    below its first line, and a combined message is the only turn that carries them (Prism 2af0fa818d3f). A line its
    producer built (PR first) leads. A child's read stands whole below the card lines: its first line is enough."""
    if is_child_read(event.metadata):
        return {DIGEST_LINE_KEY: _clip(_first_line(event.text), _ACTION_LINE_MAX)}
    text = event.text or ""
    # The paragraph the notifier ends every wake with; a deferred wake has a line below it. A quote of it stays.
    before, guidance, after = text.rpartition("\n\n" + t("gateway.kanban.wake.guidance"))
    if guidance and after[:1] in ("", "\n"):
        text = before + after
    said = " · ".join(ln.strip() for ln in text.splitlines() if ln.strip())
    built = event.metadata.get(DIGEST_LINE_KEY)
    return {DIGEST_LINE_KEY: f"{built} · {said}" if built else said}


def set_line(line: dict, event: Any, *, keep_older: Any) -> None:
    """*event* becomes the card's *line*. *keep_older*: the one it replaces is listed after it, newest first."""
    if keep_older and line["text"]:
        line["also"] = [line["text"], *line.get("also", ())]
    line["text"] = line_text(event)


def why_combined(state: dict) -> str:
    return ("These wakes waited a short time to reach you as one message" if state.get("waited")
            else "These wakes arrived past the session's wake budget")


def as_reads(stored: Any) -> list:
    """Stored reads as a list. A saved row or digest line from before t_649f0706 holds them as one text: one read."""
    return [stored] if stored and isinstance(stored, str) else list(stored or [])


def _read_id(read: str) -> str:
    return hashlib.sha256(read.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def join_reads(kept: Any, more: Any, *, head: Optional[str] = None) -> list:
    """The children's reads a waiting wake carries, with *more*: each whole and once, by its last arrival (Prism
    5d3b7d45f25e), the newest ``MAX_READS``, after the ids of those dropped, if any. *head*: the read shown above
    them, one of the eight; None when the text there is a notice, also one that says the same as a read (Prism
    37bdb50a70e8). A read is its bare text (``base_text``), never a rendered slot."""
    both = [*as_reads(kept), *as_reads(more)]
    reads = list(dict.fromkeys(read for read in reversed(both) if isinstance(read, str) and read != head))[::-1]
    over = max(0, len(reads) - (MAX_READS - (head is not None)))
    shown = {_read_id(read) for read in (head, *reads[over:]) if read is not None}
    ids = [i for part in both if isinstance(part, list) for i in part] + [_read_id(read) for read in reads[:over]]
    dropped = [i for i in dict.fromkeys(ids) if i not in shown]
    return [dropped, *reads[over:]] if dropped else reads


def _dropped_note(n: int) -> str:
    """A read's comment holds its summary, and a comment lint can refuse it: the note says where to look, no more."""
    return (f"[{n} earlier report{'s' if n != 1 else ''} of this card {'were' if n != 1 else 'was'} dropped here, the "
            f"newest {MAX_READS} are kept: look for the summaries in the card's '[boomerang-wake] surfaced:' comments "
            "('complete:' for a completed card)]")


def child_read_meta(items: Iterable[dict]) -> dict:
    """Metadata for an owner wake that re-surfaces a boomerang child's read; ``{}`` for any other."""
    return {CHILD_READ_KEY: True} if any(i.get("trigger") == RESURFACE_TRIGGER for i in items) else {}


def is_child_read(meta: dict) -> bool:
    """THE test for a child's read, in every store: the producer's marker; without one, the sub-kind ``boomerang``.
    That is an owner wake queued before the marker existed, or a control-socket wake that names itself so."""
    if CHILD_READ_KEY in meta:
        return bool(meta[CHILD_READ_KEY])
    return meta.get("wake_sub") == "boomerang"


def base_text(event: Any) -> str:
    """The text of *event* without the folded-notices line and the reads its slot added. A folded wake that a restart
    queued again has only the whole text, which ends with them."""
    base = getattr(event, "_wake_base_text", None)
    if base is not None:
        return base
    meta = getattr(event, "metadata", None) or {}
    block = reads_block(meta.get("card_id"), meta.get(KEPT_READS_KEY))
    text = (event.text or "").removesuffix(f"\n\n{block}") if block else event.text or ""
    return _FOLD_NOTE.sub("", text) if meta.get("wake_folded") else text


def _own_read(event: Any) -> list:
    return [base_text(event)] if is_child_read(getattr(event, "metadata", None) or {}) else []


def child_reads(event: Any) -> list:
    """Every child's read *event* carries: those its slot kept, then its own text if it is one."""
    return join_reads((getattr(event, "metadata", None) or {}).get(KEPT_READS_KEY), _own_read(event))


def line_reads(waiting: Any, event: Any, *, released: bool) -> list:
    """The reads of a card's digest line, *waiting* there, with those of *event*. An event that arrives brings kept
    reads only from before a restart, so they are older than the line's (Prism abfe63e01daa); its own text is the
    newest. *released*: it waited behind the line, and all it carries is newer."""
    if released:
        return join_reads(waiting, child_reads(event))
    kept = (getattr(event, "metadata", None) or {}).get(KEPT_READS_KEY)
    return join_reads(kept, [*as_reads(waiting), *_own_read(event)])


def reads_block(card: Any, reads: Any) -> str:
    """The reads as a turn shows them, below its notice or its card lines; "" for none."""
    shown = [_dropped_note(len(read)) if isinstance(read, list) else read for read in as_reads(reads)]
    return f"--- {card}, the child's read:\n" + "\n\n".join(shown) if shown else ""


def with_reads(text: str, card: Any, reads: list) -> str:
    """One card's slot: the newest notice first, the reads it replaced after it."""
    return f"{text}\n\n{reads_block(card, reads)}" if reads else text


def repeats(meta: dict) -> dict:
    """What *meta* repeats of a wake's words, beside the reads it keeps: of a card entry its text, not its ids."""
    found = {key: meta[key] for key in (OBLIGATION_META_KEY, DIGEST_LINE_KEY) if meta.get(key)}
    if cards := meta.get(META_KEY):
        found[META_KEY] = [card.get("text") for card in cards]
    return found


def masked_cards(meta: dict, text: str, masked: str, hide: Callable[[str], str]) -> dict:
    """Metadata: the card entries with their texts as *masked* shows them, *text* masked at the same length. So the
    replay still finds the two equal and drops a wake that went stale (``kanban_wake_freshness.filter_event``). Where
    *text* does not start with them (a combined message), each goes through *hide*."""
    cards = meta.get(META_KEY)
    if not cards:
        return {}
    texts = [card.get("text") or "" for card in cards]
    shown = cut_like(masked, texts) if text.startswith("\n\n".join(texts)) else [hide(one) for one in texts]
    return {META_KEY: [{**card, "text": one} for card, one in zip(cards, shown, strict=True)]}


def masked_reads(meta: dict, text: str, masked: str, hide: Callable[[str], str]) -> list:
    """The reads *meta* keeps, as *masked* shows them: *text*, which ends with them, masked at the same length. So the
    replay still finds its block (``base_text``). In a text that does not end with them, each goes through *hide*."""
    reads = as_reads(meta.get(KEPT_READS_KEY))
    if not text.endswith(reads_block(meta.get("card_id"), reads)):
        return [hide(read) if isinstance(read, str) else read for read in reads]
    out, end = [], len(masked)
    for read in reversed(reads):   # the ids of dropped reads, if any, come first
        out.append(masked[end - len(read):end] if isinstance(read, str) else read)
        end -= len(read) + len("\n\n")
    return out[::-1]


def keep_reads(meta: dict, old: Any, text: str) -> list:
    """*meta*, of the wake with *text* that takes the slot of *old*, takes over the reads waiting there; returns all
    it carries. The turn then reports a result, so a chat that hides warnings must not mute it (Prism c698d7787586), and it stays
    with the conversation the read is for: a /new ends it with the dropped-wake page, as in the saved queue."""
    own = as_reads(meta.get(KEPT_READS_KEY))   # a folded wake that a restart queued again
    waiting = child_reads(old)
    head = text if is_child_read(meta) else None
    if any(isinstance(read, str) and read != head and read not in own for read in waiting):
        meta.pop("notification_category", None)
        if not meta.get("gateway_session_id"):
            meta.update({k: v for k, v in old.metadata.items() if k in _PIN_KEYS})
    reads = join_reads(own, waiting, head=head)
    if reads:
        meta[KEPT_READS_KEY] = reads
    return reads


def merge_card_line(cards: dict, card: str, line: dict) -> None:
    """Fold another digest's *line* for *card* into *cards*: what the earlier digest says, then what the later one
    adds, since a line can be the only turn that says it (Prism dce53bd1a16a). ``full`` holds the children's reads,
    the only full copies: the merge never replaces one (Prism 4fbb1ac36284)."""
    mine = cards.setdefault(card, {"text": "", "kinds": []})
    mine["kinds"].extend(line["kinds"])
    said = [*dict.fromkeys(text for one in (mine, line) for text in (one["text"], *one.get("also", ())))]
    mine["text"], *mine["also"] = [text for text in said if text] or [""]
    if line.get("full"):
        mine["full"] = join_reads(mine.get("full"), line["full"])
