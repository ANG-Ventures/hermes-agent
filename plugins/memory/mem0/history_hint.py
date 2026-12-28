"""Identifier detector plus an lcm_grep hint for memory_search (default off; card t_1d8d5081).

The capture gate keeps durable facts and deliberately drops work narration (PR numbers, SHAs,
card ids), so mem0 cannot answer "what happened on PR 1320". The session store (LCM) can, through
its own ``lcm_grep`` tool. When the switch is on and a ``memory_search`` query carries an
identifier, the result gains one additive key, ``history_hint``, naming the identifiers and
telling the model to call ``lcm_grep`` with them. This module reads no session text: lcm_grep
searches the store under the normal tool-result path and its masking (operator ruling 3 on
PR #738 removed the plugin's own retrieval leg).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Pattern

# Loaded from the `mem0_history_hint` block of mem0.json. `enabled` defaults False:
# merging this changes nothing live.
HISTORY_HINT_DEFAULTS: Dict[str, Any] = {
    "enabled": False,
    "max_terms": 6,
}

# Identifier shapes the plugin's exact-token detector does not cover. A number counts only
# after PR/pull/issue or `#` and only with 3+ digits: "run 10 times", "build 2026 failed"
# and "#12" are ordinary numbers, not history lookups (operator ruling 1 on PR #738).
_EXTRA_ID_RE = re.compile(
    r"(?<![\w.-])([a-z0-9][\w.-]*/[\w.-]+#\d{3,7})\b"                                # owner/repo#1320, kept whole
    r"|(?:\b(?:pr|prs|pull|issue|issues)\s*#?\s*|(?<!&)#)(\d{3,7})\b"               # PR 1320, #1320, repo#1320
    r"|\b(t_[0-9a-f]{8})\b"                                                          # kanban card id
    r"|\b((?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7})\b",                          # 7-char short SHA
    re.I,
)
# Matches of the shared detector that are not identifiers for a history lookup: calendar dates
# and clock times (gateway turns open with "[Mon 2026-12-07 15:02 ...]", which made 2,089 of
# the newest 4,000 user turns on the Studio "identifier-shaped") and plain hyphenated words
# ("end-to-end", "follow-up-card").
_NOT_AN_ID_RE = re.compile(
    r"^(?:\d{4}[-./]\d{1,2}[-./]\d{1,2}|\d{1,2}[:.]\d{2}(?:[:.]\d{2})?|[a-z]+(?:-[a-z]+)+)$", re.I)
_PORT_RE = re.compile(r"^port\s+(\d{2,5})$", re.I)


def load_history_hint_config(raw: Optional[dict]) -> Dict[str, Any]:
    """Merge a `mem0_history_hint` block over the defaults. Missing block -> defaults (off)."""
    cfg = dict(HISTORY_HINT_DEFAULTS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in cfg and v is not None:
                cfg[k] = v
    return cfg


def identifier_terms(query: str, exact_re: Pattern[str], max_terms: int = 6) -> List[str]:
    """Identifier-shaped tokens of `query`, in order, deduplicated as exact tokens
    (case-insensitive; "PR 1320 and PR 320" keeps both). Empty list = no identifier."""
    if not query:
        return []
    found: List[tuple] = []
    for m in exact_re.finditer(query):
        tok = m.group(0)
        pm = _PORT_RE.match(tok)
        found.append((m.start(), pm.group(1) if pm else tok))
    for m in _EXTRA_ID_RE.finditer(query):
        tok = next(g for g in m.groups() if g)
        found.append((m.start(), tok))
    out: List[str] = []
    seen = set()
    for _, tok in sorted(found, key=lambda x: x[0]):
        tok = tok.strip().strip(".-_").replace('"', "")
        key = tok.lower()
        if len(tok) < 2 or key in seen or _NOT_AN_ID_RE.match(tok):
            continue
        seen.add(key)
        out.append(tok)
        if len(out) >= max(1, int(max_terms)):
            break
    return out


_SHA_RE = re.compile(r"^(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}$", re.I)


def lcm_query(term: str) -> str:
    """The lcm_grep query for one identifier. The session store indexes whole tokens, so a short
    SHA only finds the full commit hash as an FTS prefix query (`8f415da*`, measured on the Studio
    store: the bare token returned 0 hits, the prefix form matched); everything else is quoted."""
    if _SHA_RE.match(term):
        return f"{term}*"
    return f'"{term}"'


def lcm_grep_match_any_advertised() -> bool:
    """True when lcm_grep advertises ``match`` (lcm.grep_agent_window_chars > 0, t_0bfb2615). Any failure -> False."""
    try:
        from plugins.context_engine.lcm.config import grep_agent_window_chars_setting

        return grep_agent_window_chars_setting() > 0
    except Exception:
        return False


def history_hint(terms: List[str], match_any: bool = False) -> str:
    """The text of the `history_hint` key for these identifiers (\"\" when there are none). ``match_any`` (only
    when lcm_grep advertises ``match``) adds the plain-words any-term search sentence (t_0bfb2615)."""
    if not terms:
        return ""
    queries = ", ".join(repr(lcm_query(t)) for t in terms)
    text = (
        f"Memory does not keep work identifiers. For exact session history, call lcm_grep "
        f"once per identifier with these queries: {queries}, "
        f"e.g. lcm_grep(query={lcm_query(terms[0])!r}, session_scope='all')."
    )
    if match_any:
        text += (" For questions about past work, decisions or what happened, call lcm_grep with "
                 "session_scope='all' and match='any', the question in plain words as the query.")
    return text
