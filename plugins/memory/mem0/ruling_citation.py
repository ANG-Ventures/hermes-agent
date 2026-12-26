"""Which sentences say the owner ruled something, and which of them name their source.

The text matcher of hermes-home's ``scripts/lints/ruling-citation-lint.py`` as of hermes-home#20782, which checks kanban cards,
without that file's board, git and command-line parts. Change a pattern there first, then here: a card and a memory must
judge the same sentence alike. One difference: a card may cite a mem0 id, a memory may not, because a memory does not
prove another one. ``tests/plugins/memory/test_mem0_owner_rule.py`` holds its self-test cases.
"""

from __future__ import annotations

import json
import os
import re

KILL_ENV = "RULING_CITATION_LINT"

_ACE = r"\bace\b"
# "the owner" (t_c798e65f), with fewer words after it than his name: "that is the owner's call", "the owner decides" and
# "if it is wrong, the owner says stop" name who decides, not something he said.
_OWNER = r"\bthe\s+owner\b"
_DATE = r"\d{4}-\d{2}-\d{2}"
CLAIM_RE = re.compile(
    r"(?:"
    + _ACE + r"(?:'s|’s)\s+(?:call|ruling|decision|words|rule)\b"
    + r"|" + _ACE + r"\s+(?:said|says|told|ruled|rules|decided|decides|wants|wanted|approved|instructed|ruling)\b"
    + r"|" + _OWNER + r"(?:'s|’s)\s+(?:ruling|words|rule)\b"
    + r"|" + _OWNER + r"\s+(?:said|told|ruled|decided|wants|wanted|approved|instructed|ruling)\b"
    + r"|\b(?:ruling|ruled|decided|decision|call)\s+(?:by|from)\s+(?:ace|the\s+owner)\b"
    + r"|\bper\s+(?:ace|the\s+owner)\b"
    + r"|\(\s*(?:ace|the\s+owner)\s*,?\s+" + _DATE
    + r")",
    re.IGNORECASE,
)
MSG_ID_RE = re.compile(r"(?<!\d)\d{17,20}(?!\d)")
# A t.me link names a message only with its number: t.me/<chat>/<n> or t.me/c/<id>/<n>, not a bare t.me/<chat>.
LINK_RE = re.compile(r"https?://(?:[\w.-]*\.)?(?:discord(?:app)?\.com/channels/\S|t\.me/(?:c/\d+|(?!c/)\w+)/\d+\b"
                     r"|[\w-]+\.slack\.com/archives/\S)\S*", re.IGNORECASE)
# Telegram numbers messages per chat from 1, so a bare short number proves nothing: require the platform word and
# "msg"/"message" beside it (Agora 2026-12-13: every card citing an owner ruling given in a Telegram DM was refused).
TELEGRAM_MSG_RE = re.compile(r"\btelegram\b[^\n]{0,24}?\b(?:msg|message)[ \t]*#?[ \t]*\d{1,12}\b", re.IGNORECASE)
REGISTER_ID_RE = re.compile(r"\bsr_[a-z0-9_]{3,60}\b")
REGISTER = os.path.join("config", "owner-rules.jsonl")  # written by scripts/settled.py record, which checks the quote
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_QUOTES = "\"'“”‘’"
# Group 1 is a full stop that ends a sentence; an abbreviation's ("Dr.", "e.g.", "vs.", "No. 5") is consumed before it.
_SENTENCE_END_RE = re.compile(r"\b(?:Dr|Mrs?|Ms|Prof|[Vv]s|[Cc]f|[Ee]\.g|[Ii]\.e)\.|\bNo\.(?=\s*\d)|([.!?])(?=\s|$)")


def _strip_code(text: str, inline: bool = True) -> list:
    """Lines of text with fenced blocks and (inline) code spans blanked; line numbers and columns are kept."""
    out, fence = [], None
    for line in str(text or "").splitlines():
        m = _FENCE_RE.match(line)
        if fence is not None:
            if m and m.group(1) == fence:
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
    """The owner-rule register under ``root`` holds this id. No register there, or an unreadable one: False."""
    try:
        with open(os.path.join(root, REGISTER), encoding="utf-8-sig", errors="replace") as fh:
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
    return bool(MSG_ID_RE.search(window) or LINK_RE.search(window) or TELEGRAM_MSG_RE.search(window)
                or any(registered(i, root) for i in REGISTER_ID_RE.findall(window)))


_CONDITIONAL_RE = re.compile(r"\b(?:if|unless|whether|should|ask|asks|asked)\s+$", re.IGNORECASE)
# Temporal words are a condition only before a present/future claim (`when Ace wants it`); before a past-tense one
# they report what happened (`When Ace said ship it, we released`) and the claim needs its citation (Prism aa6894a817f1).
_TEMPORAL_RE = re.compile(r"\b(?:until|once|when|whenever)\s+$", re.IGNORECASE)
# A ruling that is still to come: `needs the owner's ruling`, `waiting for the owner's words`.
_PENDING_RE = re.compile(r"\b(?:needs?|awaits?|awaiting|pending|without|(?:wait|waits|waiting|ask|asks|asked)\s+for)\s+$", re.IGNORECASE)
_PAST_RE = re.compile(r"\b(?:said|told|ruled|decided|wanted|approved|instructed)\b", re.IGNORECASE)


def _is_mention(line: str, m) -> bool:
    """The bare phrase wrapped in quotes ("Ace said") is the phrase named, not a claim; `if Ace wants it`,
    `ask Ace`, `when Ace wants it` are conditions, not an attribution."""
    before = line[m.start() - 1] if m.start() > 0 else ""
    after = line[m.end()] if m.end() < len(line) else ""
    if before and after and before in _QUOTES and after in _QUOTES:
        return True
    head = line[:m.start()]
    if _CONDITIONAL_RE.search(head):
        return True
    if _PENDING_RE.search(head) and m.group(0).lower().startswith("the"):
        return True
    return bool(_TEMPORAL_RE.search(head)) and not _PAST_RE.search(m.group(0))


def claims(text: str) -> list:
    """[(line_no 1-based, phrase, window)] for every attribution claim outside code."""
    lines = _strip_code(text)
    cited = _strip_code(text, inline=False)  # same columns; an id inside backticks still cites
    out = []
    for i, line in enumerate(lines):
        for m in CLAIM_RE.finditer(line):
            if _is_mention(line, m):
                continue
            # Only this sentence or the immediately following line can cite a claim.
            # URL hostname dots are not followed by whitespace, so do not split them.
            boundaries = [x.end() for x in _SENTENCE_END_RE.finditer(line) if x.group(1)]
            start = max([0] + [b for b in boundaries if b <= m.start()])
            end = min([len(line)] + [b for b in boundaries if b >= m.end()])
            nxt = cited[i + 1] if i + 1 < len(cited) else ""
            out.append((i + 1, m.group(0), cited[i][start:end] + "\n" + nxt))
    return out


def unsourced(text: str, root: str) -> list:
    """[(line_no, phrase)] for every claim without a source. A card comment ref is none: there is no board here."""
    return [(ln, phrase) for ln, phrase, window in claims(text) if not direct_citation(window, root)]


def disabled() -> bool:
    v = os.environ.get(KILL_ENV)
    return v is not None and str(v).strip().lower() in ("0", "off", "false", "no")
