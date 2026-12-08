"""Experience lane for the capture router: work-history events WITH their identifiers.

FLAG-GATED, default OFF (`mem0_capture_router.experience_lane.enabled` in mem0.json). Off => the
router never builds an ExperienceLane and its behaviour is unchanged.

Why it exists: the certified salience gate (assets/capture_gate_v3.txt), the server typer and the
router's world pass all drop PR/commit/SHA/card ids and assistant work narration by design. That is
right for durable facts and wrong for "which PR fixed X". This lane is a separate, third extraction
pass (Hindsight's `experience` fact type) whose output never enters mem0: it is staged as markdown
with the ids verbatim, `type: experience` and the turn's own time, so it can be searched, filtered
or aged out separately from durable facts. Design and volume numbers: card t_478bd052 DESIGN.md.

Flood controls, all deterministic:
  1. prefilter: the pass only runs on turns that contain an identifier-shaped token (no id in the
     turn => no event can pass rule 2, so the LLM call would be wasted);
  2. id guard: an event survives only if at least one of its `ids` is present in the turn text;
     ids that are not in the turn are dropped (no invented identifiers);
  3. cap: at most `max_events_per_turn` events per turn;
  4. secret scrub on content and ids before anything is written.
"""

from __future__ import annotations

import glob
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

EXPERIENCE_CLASS = "experience"
PROMPT_FILE = "capture_router_experience.md"
DEFAULT_STAGING_DIR = "~/.hermes/state/capture-experience-staged"
# A gbrain IMPORT root, not the inbox: inbox-filer only reads inbox/<YYYY-MM-DD>/ and routes facts into entity
# pages, and gbrain-nightly-sync imports a fixed list of brain/ dirs (add `experience` there before go-live).
DEFAULT_BRAIN_DIR = "~/gbrain/brain/experience"
DEFAULT_MAX_EVENTS = 3

# Identifier-shaped tokens. Deliberately narrow: plain numbers, times and counts do not count.
ID_RE = re.compile(
    r"(?:https?://[^\s)>\]\"'`]+)"                                   # URLs (PR, run, doc links)
    r"|(?<![\w/])t_[0-9a-f]{8}\b"                                    # kanban card ids
    r"|(?<![\w-])[\w.-]+/[\w.-]+#\d{1,7}\b"                          # owner/repo#123
    r"|(?<![\w&])#\d{2,7}\b"                                         # #123
    r"|\b(?:PR|pr|pull|issue|run|build|job)[ /#:-]{0,2}\d{2,12}\b"   # PR 123, run 4471, pull/12
    r"|\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b"          # git SHAs (hex, mixed)
    r"|\bv?\d+\.\d+\.\d+(?:[-+.][\w.]+)?\b"                          # versions 1.2.3
)
# Digit-bearing word tokens: an id the model rephrased ("hermes-agent#1320" from "PR 1320") still
# passes the guard when every such token of it occurs in the turn.
_ANCHOR_RE = re.compile(r"[A-Za-z0-9_]*\d[A-Za-z0-9_]*")


def has_identifier(text: str) -> bool:
    """True when `text` contains at least one identifier-shaped token (the prefilter)."""
    return bool(ID_RE.search(text or ""))


def _anchors(s: str) -> List[str]:
    return [a.lower() for a in _ANCHOR_RE.findall(s or "") if len(a) >= 3]


def id_in_source(ident: str, source: str, source_anchors: Optional[set] = None) -> bool:
    """An id is grounded when it occurs verbatim (case-insensitive) in the turn, or when it has at
    least one digit-bearing anchor of 3+ chars and every such anchor occurs in the turn."""
    ident = (ident or "").strip()
    if not ident:
        return False
    if ident.lower() in (source or "").lower():
        return True
    anchors = _anchors(ident)
    if not anchors:
        return False
    pool = source_anchors if source_anchors is not None else set(_anchors(source))
    return all(a in pool for a in anchors)


def ground_events(cands: Iterable[Dict[str, Any]], source: str, *,
                  max_events: int = DEFAULT_MAX_EVENTS,
                  is_secret: Optional[Callable[[str], bool]] = None) -> Dict[str, Any]:
    """Apply the class filter, id guard, secret scrub and cap. Pure; returns
    {kept, dropped_no_id, dropped_secret, dropped_cap, ids_dropped}."""
    source_anchors = set(_anchors(source))
    kept: List[Dict[str, Any]] = []
    out = {"kept": kept, "dropped_no_id": 0, "dropped_secret": 0, "dropped_cap": 0,
           "dropped_class": 0, "ids_dropped": 0}
    for c in cands:
        if (c.get("class") or "").strip() != EXPERIENCE_CLASS:
            out["dropped_class"] += 1
            continue
        raw_ids = c.get("ids") if isinstance(c.get("ids"), list) else []
        ids: List[str] = []
        for i in raw_ids:
            s = str(i).strip()
            if s and s not in ids and id_in_source(s, source, source_anchors):
                ids.append(s)
            elif s:
                out["ids_dropped"] += 1
        if not ids:
            out["dropped_no_id"] += 1
            continue
        content = str(c.get("content", "")).strip()
        if is_secret and (is_secret(content) or any(is_secret(i) for i in ids)):
            out["dropped_secret"] += 1
            continue
        if len(kept) >= max_events:
            out["dropped_cap"] += 1
            continue
        occurred = c.get("occurred")
        occurred = str(occurred) if isinstance(occurred, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", occurred.strip()) else None
        kept.append({"content": content, "class": EXPERIENCE_CLASS, "ids": ids,
                     "outcome": str(c.get("outcome") or "other")[:32],
                     "occurred": occurred, "confidence": c.get("confidence")})
    return out


def _yaml_str(s: str) -> str:
    """Double-quoted YAML scalar (ids may contain ':' '#' etc.)."""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ") + '"'


def render_markdown(events: List[Dict[str, Any]], *, turn_id: str, session: str,
                    occurred_at: str, staged_at: str) -> str:
    all_ids: List[str] = []
    for e in events:
        for i in e["ids"]:
            if i not in all_ids:
                all_ids.append(i)
    lines = [
        "---",
        f"type: {EXPERIENCE_CLASS}",
        f"session: {session}",
        f"occurred_at: {occurred_at}",
        f"source_turn: {turn_id}",
        "routed_by: capture-router-experience",
        f"staged_at: {staged_at}",
        "ids: [" + ", ".join(_yaml_str(i) for i in all_ids) + "]",
        "---",
        "",
        f"# Work history: turn {turn_id}",
        "",
    ]
    for e in events:
        ids = ", ".join(f"`{i}`" for i in e["ids"])
        when = f"; occurred {e['occurred']}" if e.get("occurred") else ""
        lines.append(f"- **[experience/{e['outcome']}]** {e['content']} (ids: {ids}{when})")
    return "\n".join(lines) + "\n"


class ExperienceLane:
    """The lane's state: prompt, destinations, cap. The extractor call is made by the router so it
    shares the router's bridge, secrets and fallback."""

    def __init__(self, *, prompt: str, staging_dir: str = DEFAULT_STAGING_DIR,
                 brain_dir: str = DEFAULT_BRAIN_DIR, staging_mode: bool = True,
                 max_events_per_turn: int = DEFAULT_MAX_EVENTS, prefilter: bool = True):
        self.prompt = prompt
        self.staging_dir = os.path.expanduser(staging_dir)
        self.brain_dir = os.path.expanduser(brain_dir)
        self.staging_mode = bool(staging_mode)
        self.max_events = max(1, int(max_events_per_turn))
        self.prefilter = bool(prefilter)
        self.stats = {"turns_seen": 0, "turns_prefiltered": 0, "turns_extracted": 0,
                      "events_staged": 0, "events_dropped_no_id": 0, "events_dropped_secret": 0,
                      "events_dropped_cap": 0, "extract_errors": 0}

    @property
    def dest_dir(self) -> str:
        return self.staging_dir if self.staging_mode else self.brain_dir

    def system_prompt(self, event_date: str) -> str:
        return f"{self.prompt.rstrip()}\n\nEvent Date: {event_date}\n"

    def already_staged(self, turn_id: str) -> Optional[str]:
        for root in (self.staging_dir, self.brain_dir):
            hits = sorted(Path(root).glob(f"*/{glob.escape(turn_id)}.md"))
            if hits:
                return str(hits[0])
        return None


def occurred_iso(occurred_at: Any, now: datetime) -> str:
    """The turn's own time (queue enqueue time, epoch seconds) as ISO UTC; `now` when absent."""
    try:
        if occurred_at is not None:
            return datetime.fromtimestamp(float(occurred_at), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        pass
    return now.isoformat()
