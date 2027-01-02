"""Which sentences say the owner ruled something, and which of them name their source.

The text matcher of hermes-home's ``scripts/lints/ruling-citation-lint.py`` at b985c05e5547, which checks kanban cards,
without that file's board, git and command-line parts. Change a pattern there first, then here: a card and a memory must
judge the same sentence alike. One difference: a card may cite a mem0 id, a memory may not, because a memory does not
prove another one. ``tests/plugins/memory/test_mem0_owner_rule.py`` holds its self-test cases.
"""

from __future__ import annotations

import json
import os
import re

KILL_ENV = "RULING_CITATION_LINT"

# A name in bold or italics is still the name: `**Ace** said`, `_Ace_ ruled`, `**Ace's** call`, `per *Ace*`.
def _name(words: str) -> str:
    return r"(?<!\w)_{0,3}" + words + r"(?:_{1,3}(?!\w)|(?!\w)\*{0,3})"


_ACE = _name("ace")
# "the owner" (t_c798e65f), with fewer words after it than his name: "that is the owner's call", "the owner decides" and
# "if it is wrong, the owner says stop" name who decides, not something he said.
_OWNER = _name(r"the\s+owner")
_DATE = r"\d{4}-\d{2}-\d{2}"
# "Ace's standing worker-lane policy": up to two words before the first noun; not "it is Ace's to rule".
_ADJ = r"\s+(?:(?!(?:to|in)\s)[\w-]+\s+){0,2}?"
CLAIM_RE = re.compile(
    r"(?:"
    + _ACE + r"(?:'s|’s)[*_]{0,3}" + _ADJ + r"(?:call|ruling|decision|words|rule|policy)\b"
    + r"|" + _ACE + r"\s+(?:has\s+)?(?:said|says|told|ruled|rules|decided|decides|wants|wanted|approved|instructed|ruling)\b"
    + r"|" + _OWNER + r"(?:'s|’s)[*_]{0,3}\s+(?:ruling|words|rule)\b"
    + r"|" + _OWNER + r"\s+(?:has\s+)?(?:said|told|ruled|decided|wants|wanted|approved|instructed|ruling)\b"
    + r"|\b(?:ruling|ruled|decided|decision|call)\s+(?:by|from)\s+\*{0,3}(?:" + _ACE + "|" + _OWNER + r")"
    + r"|\bper\s+\*{0,3}(?:" + _ACE + "|" + _OWNER + r")"
    + r"|\(\s*\*{0,3}(?:" + _ACE + "|" + _OWNER + r")\s*,?\s+" + _DATE
    + r")",
    re.IGNORECASE,
)
MSG_ID_RE = re.compile(r"(?<!\d)\d{17,20}(?!\d)")
# A t.me link names a message only with its number: t.me/<chat>/<n>, t.me/c/<id>/<n>, or either with a topic number before
# <n>; not a bare t.me/<chat>, nor t.me/<chat>/<n>-draft. After <n>: a query, a fragment, or what ends a link in prose.
_TG_MSG = r"t\.me/(?:c/\d+|(?!c/)\w+)(?:/\d+){1,2}(?=/?[.*_-]*(?:[\s?#()\[\]{}<>\"'`|,;:!”’—–…]|$))"
LINK_RE = re.compile(r"https?://(?:[\w.-]*\.)?(?:discord(?:app)?\.com/channels/[^/\s]+/\d+/\d|" + _TG_MSG
                     + r"|[\w-]+\.slack\.com/archives/\S)\S*", re.IGNORECASE)
# A link to a channel or a chat names no message, and an id in it can be as long as a message id: dropped before
# MSG_ID_RE reads the text.
CHANNEL_LINK_RE = re.compile(r"\bdiscord(?:app)?\.com/channels/[^/\s]+(?:/\d+)?(?![\d]|/\d)|\b(?!" + _TG_MSG + r")t\.me/\S+",
                             re.IGNORECASE)
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
# Telegram numbers messages per chat from 1, so a bare short number proves nothing: require the platform word and
# "msg"/"message" beside it (Agora 2026-12-13: every card citing an owner ruling given in a Telegram DM was refused).
TELEGRAM_MSG_RE = re.compile(r"\btelegram\b[^\n]{0,24}?\b(?:msg|message)[ \t]*#?[ \t]*\d{1,12}\b", re.IGNORECASE)
COMMENT_REF_RE = re.compile(r"\bcomment\s*#?\s*(\d{1,12})\b", re.IGNORECASE)
REGISTER_ID_RE = re.compile(r"\bsr_[a-z0-9_]{3,60}\b")
# scripts/settled.py record, which checks the quote, appends to the first; a release brings the second.
REGISTERS = (os.path.join("state", "config", "owner-rules.jsonl"), os.path.join("config", "owner-rules.jsonl"))
_FENCE_RE = re.compile(r"^\s*(?:(?:[-*+]|\d+[.)])\s+)*(`{3,}|~{3,})")  # a fence may open on a list item's own line
_INLINE_CODE_RE = re.compile(r"(?<!`)(`+)(?!`)[^\n]*?(?<!`)\1(?!`)")  # it closes on a run as long as its opener
_QUOTES = "\"'“”‘’"
# Group 1 is a full stop that ends a sentence; an abbreviation's ("Dr.", "e.g.", "vs.", "No. 5") is consumed before it.
_SENTENCE_END_RE = re.compile(r"\b(?:Dr|Mrs?|Ms|Prof|[Vv]s|[Cc]f|[Ee]\.g|[Ii]\.e)\.|\bNo\.(?=\s*\d)|([.!?])(?=\s|$)")


def _strip_code(text: str, inline: bool = True) -> list:
    """Lines of text with fenced blocks and (inline) code spans blanked; line numbers and columns are kept."""
    out, fence = [], None
    for line in str(text or "").splitlines():
        m = _FENCE_RE.match(line)
        if fence is not None:
            if line.lstrip().startswith(fence):  # a run at least as long as the opener
                fence = None
            out.append("")
            continue
        if m:
            fence = m.group(1)
            out.append("")
            continue
        out.append(_INLINE_CODE_RE.sub(lambda s: " " * len(s.group(0)), line) if inline else line)
    return out


def registered(rule_id: str, root: str) -> bool:
    """An owner-rule register under ``root`` holds this id. No register there, or an unreadable one: False."""
    for register in REGISTERS:
        try:
            with open(os.path.join(root, register), encoding="utf-8-sig", errors="replace") as fh:
                for line in fh:
                    if rule_id in line:
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        if isinstance(row, dict) and row.get("op") == "record" and row.get("id") == rule_id:
                            return True
        except OSError:
            pass
    return False


def direct_citation(window: str, root: str) -> bool:
    """A message id (Discord, or a named Telegram one), a message link or a register id in this text."""
    window = CHANNEL_LINK_RE.sub(" ", window)
    return bool(MSG_ID_RE.search(window) or LINK_RE.search(window) or TELEGRAM_MSG_RE.search(window)
                or any(registered(i, root) for i in REGISTER_ID_RE.findall(window)))


_CONDITIONAL_RE = re.compile(r"\b(?:if|unless|whether|should|ask|asks|asked)\s+$", re.IGNORECASE)
# Temporal words are a condition only before a present/future claim (`when Ace wants it`); before a past-tense one
# they report what happened (`When Ace said ship it, we released`) and the claim needs its citation (Prism aa6894a817f1).
_TEMPORAL_RE = re.compile(r"\b(?:until|once|when|whenever)\s+$", re.IGNORECASE)
# A ruling that is still to come: `needs the owner's ruling`, `waiting for Ace's final decision`.
_PENDING_RE = re.compile(r"\b(?:needs?|awaits?|awaiting|pending|without|(?:wait|waits|waiting|ask|asks|asked)\s+for)\s+$", re.IGNORECASE)
# `once Ace has approved it`: still to come, unlike `when Ace said`.
_PERFECT_PENDING_RE = re.compile(r"\b(?:until|once|when|whenever|after|before)\s+$", re.IGNORECASE)
_PAST_RE = re.compile(r"\b(?:said|told|ruled|decided|wanted|approved|instructed)\b", re.IGNORECASE)


def _is_mention(line: str, m, prev: str = "") -> bool:
    """The bare phrase wrapped in quotes ("Ace said") is the phrase named, not a claim; `if Ace wants it`,
    `ask Ace`, `when Ace wants it` are conditions, not an attribution. prev: the line this one continues."""
    before, after = line[:m.start()].rstrip("*_")[-1:], line[m.end():].lstrip("*_")[:1]
    if before and after and before in _QUOTES and after in _QUOTES:
        return True
    head = (prev + "\n" + line[:m.start()]).rstrip("*")
    if _CONDITIONAL_RE.search(head):
        return True
    if _PERFECT_PENDING_RE.search(head) and re.search(r"\shas\s", m.group(0), re.IGNORECASE):
        return True
    if _PENDING_RE.search(head) and re.match(r"[*_]*(?:the\b|ace[*_]*['’]s)", m.group(0), re.IGNORECASE):
        return True
    return bool(_TEMPORAL_RE.search(head)) and not _PAST_RE.search(m.group(0))


_ITEM_RE = re.compile(r"^(\s*)(?:[-*+]|\d+[.)])\s+")
_NEW_BLOCK_RE = re.compile(r"^\s*(?:[-*+]\s|\d+[.)]\s|#{1,6}\s|>|\||$)")
_HEADING_RE = re.compile(r"^\s*#{1,6}\s")  # `#dgx-spark` at the start of a line is a channel name
# Text that opens with a citation: `(Discord msg 1568...)`, `Source: https://discord...`, `[message](https://discord...)`.
# A date, with or without a time, may stand before or after the label. It is not a citation itself, nor is another number
# or a link to another site.
_CITE_FIRST_RE = re.compile(r"^[\s(\[<*_`]*(?:(?:(?:source|see|card|discord|telegram|slack|dm|msg|message|id|link|mem0)\b|"
                            + _DATE + r"(?:[T\s,]+\d{1,2}:\d{2}(?::\d{2})?)?)[\s,:#`*<(\[]*)*"
                            r"(?:" + "|".join((MSG_ID_RE.pattern, TELEGRAM_MSG_RE.pattern, COMMENT_REF_RE.pattern, UUID_RE.pattern))
                            + r"|(?:\[[^\]\n]*\]\()?" + LINK_RE.pattern + r"|sr_)", re.IGNORECASE)


def _next_line(cited: list, i: int) -> str:
    """The line after line i when it can cite a claim on line i, else "". The next table row cannot, nor the next item
    of the same list, unless that item opens with the citation."""
    nxt = cited[i + 1] if i + 1 < len(cited) else ""
    if nxt.lstrip().startswith("|") and cited[i].lstrip().startswith("|"):
        return ""
    item, own = _ITEM_RE.match(nxt), _ITEM_RE.match(cited[i])
    if item and not _CITE_FIRST_RE.match(nxt[item.end():]):
        indent = len(cited[i]) - len(cited[i].lstrip())
        if len(item.group(1)) < indent or (own and len(item.group(1)) == indent):
            return ""
    return nxt


def claims(text: str) -> list:
    """[(line_no 1-based, phrase, window)] for every attribution claim outside code. A phrase that a soft wrap splits
    (`Ace` / `ruled that`) is a claim on its first line."""
    lines = _strip_code(text)
    cited = _strip_code(text, inline=False)  # same columns; an id inside backticks still cites
    out = []
    for i, line in enumerate(lines):
        wraps = i + 1 < len(lines) and not _NEW_BLOCK_RE.match(lines[i + 1])
        para = line + "\n" + lines[i + 1] if wraps else line
        prev = lines[i - 1] if i and not _NEW_BLOCK_RE.match(line) and not _HEADING_RE.match(lines[i - 1]) else ""
        for m in CLAIM_RE.finditer(para):
            if m.start() >= len(line) or _is_mention(para, m, prev):
                continue
            split = m.end() > len(line)
            here, src = (para, cited[i] + "\n" + cited[i + 1]) if split else (line, cited[i])
            # Only this sentence, a citation right after it, or the immediately following line can cite a claim.
            # URL hostname dots are not followed by whitespace, so do not split them.
            boundaries = [x.end() for x in _SENTENCE_END_RE.finditer(here) if x.group(1)]
            start = max([0] + [b for b in boundaries if b <= m.start()])
            end = min([len(here)] + [b for b in boundaries if b >= m.end()])
            if _CITE_FIRST_RE.match(src[end:]):
                end = min([len(here)] + [b for b in boundaries if b > end])
            out.append((i + 1, " ".join(re.sub(r"[*_]", "", m.group(0)).split()), src[start:end] + "\n" + _next_line(cited, i + split)))
    return out


def unsourced(text: str, root: str) -> list:
    """[(line_no, phrase)] for every claim without a source. A card comment ref is none: there is no board here."""
    return [(ln, phrase) for ln, phrase, window in claims(text) if not direct_citation(window, root)]


def disabled() -> bool:
    v = os.environ.get(KILL_ENV)
    return v is not None and str(v).strip().lower() in ("0", "off", "false", "no")
