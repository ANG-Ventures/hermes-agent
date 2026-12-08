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
  2. id guard: an event survives only if at least one of its `ids` occurs in the turn as a whole
     token with the same spelling (case aside); the turn's own spelling is stored (an exact-case
     occurrence first). Other ids are
     dropped (no invented, shortened or re-qualified identifiers);
  3. cap: at most `max_events_per_turn` events per turn;
  4. `outcome` is held to the prompt's enum (anything else becomes `other`) and every written
     model-controlled field (content, ids, outcome, occurred) goes through the secret scrubber
     plus an http(s) user:password@ URL check.

Files: `<dest>/<date>/<turn_id>.experience.md`, a name the world lane (`<turn_id>.md`) never uses;
a lane whose roots overlap the world lane's roots is refused at build time. The default staging
dir lives under the owning profile's HERMES_HOME.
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
# Relative to the owning profile's HERMES_HOME (see staging_dir_for_home); an explicit
# `staging_dir` in config is used as written.
STAGING_SUBDIR = os.path.join("state", "capture-experience-staged")
FILE_SUFFIX = ".experience.md"
OUTCOMES = ("merged", "shipped", "fixed", "failed", "reverted", "decided", "blocked", "closed",
            "measured", "other")
# A gbrain IMPORT root, not the inbox: inbox-filer only reads inbox/<YYYY-MM-DD>/ and routes facts into entity
# pages, and gbrain-nightly-sync imports a fixed list of brain/ dirs (add `experience` there before go-live).
DEFAULT_BRAIN_DIR = "~/gbrain/brain/experience"
DEFAULT_MAX_EVENTS = 3

# Identifier-shaped tokens. Deliberately narrow: plain numbers, times and counts do not count.
ID_RE = re.compile(
    r"(?:https?://[^\s)>\]\"'`]+)"                                   # URLs (PR, run, doc links)
    r"|(?<![\w/])t_[0-9a-f]{8}\b"                                    # kanban card ids
    r"|(?<![\w-])[\w.-]+/[\w.-]+#\d{1,7}\b"                          # owner/repo#123
    r"|(?<![\w&])#\d{1,7}\b"                                         # #123, #7
    r"|\b(?:PR|pr|pull|issue)[ /#:-]{0,2}\d{1,12}\b"                 # PR 123, PR #7, pull/12
    r"|\b(?:run|build|job)[ /#:-]{0,2}\d{2,12}\b"                    # run 4471, build 12
    r"|\b(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b"          # git SHAs (hex, mixed)
    r"|(?i:\b(?:commit|sha)[ :#]{1,2}[0-9a-f]{7,40}\b)"              # commit 1234567, SHA ABCDEF0
    r"|\bv?\d+\.\d+\.\d+(?:[-+.][\w.]+)?\b"                          # versions 1.2.3
)
# Characters that continue an identifier token. A match of an id must not be glued to one of these
# on either side ("#132" is not in "#1320", "repo#5" is not in "owner/repo#5"). A trailing "." is
# allowed when it ends a sentence (not followed by a word character); ":" and "," never glue.
_TOKEN_CH = re.compile(r"[\w#/@.\-]")
# An http(s) URL carrying a password in its userinfo (user:pass@host). capture_scrub only checks
# userinfo for database schemes, so the experience lane (which keeps URLs verbatim) checks this too.
_URL_PASSWORD_RE = re.compile(r"https?://[^\s/@:]+:[^\s/@]+@", re.IGNORECASE)


def has_identifier(text: str) -> bool:
    """True when `text` contains at least one identifier-shaped token (the prefilter)."""
    return bool(ID_RE.search(text or ""))


def source_spelling(ident: str, source: str) -> Optional[str]:
    """The turn's own spelling of `ident` when it occurs there as a whole token (case-insensitive
    match, same characters otherwise), else None. Whole token: the match is not preceded by an
    identifier character and not followed by one (a sentence-ending "." excepted)."""
    ident = (ident or "").strip()
    source = source or ""
    if not ident:
        return None
    # An exact-case whole-token match wins over an earlier case-variant (BuildA vs builda).
    for flags in (0, re.IGNORECASE):
        for m in re.finditer(re.escape(ident), source, flags=flags):
            a, b = m.start(), m.end()
            if a > 0 and _TOKEN_CH.match(source[a - 1]):
                continue
            if b < len(source) and _TOKEN_CH.match(source[b]):
                nxt = source[b + 1] if b + 1 < len(source) else ""
                if not (source[b] == "." and not re.match(r"\w", nxt)):
                    continue
            return m.group(0)
    return None


def staging_dir_for_home(home: Any) -> str:
    """The lane's default staging dir under one profile's HERMES_HOME."""
    return os.path.join(str(home), STAGING_SUBDIR)


def _real(p: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(p)))


def dirs_overlap(a: str, b: str) -> bool:
    """True when one directory is the other or contains it."""
    ra, rb = _real(a), _real(b)
    return ra == rb or ra.startswith(rb + os.sep) or rb.startswith(ra + os.sep)


def ground_events(cands: Iterable[Dict[str, Any]], source: str, *,
                  max_events: int = DEFAULT_MAX_EVENTS,
                  is_secret: Optional[Callable[[str], bool]] = None) -> Dict[str, Any]:
    """Apply the class filter, id guard, secret scrub and cap. Pure; returns
    {kept, dropped_no_id, dropped_secret, dropped_cap, ids_dropped}."""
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
            spelled = source_spelling(str(i), source)
            if spelled and spelled not in ids:
                ids.append(spelled)          # the turn's spelling, never the model's
            elif not spelled and str(i).strip():
                out["ids_dropped"] += 1
        if not ids:
            out["dropped_no_id"] += 1
            continue
        content = str(c.get("content", "")).strip()
        outcome = str(c.get("outcome") or "").strip().lower()
        if outcome not in OUTCOMES:
            outcome = "other"
        occurred = c.get("occurred")
        occurred = occurred.strip() if isinstance(occurred, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", occurred.strip()) else None
        conf = c.get("confidence")
        conf = float(conf) if isinstance(conf, (int, float)) and not isinstance(conf, bool) else None
        written = [content, outcome, *ids] + ([occurred] if occurred else [])
        if any(_URL_PASSWORD_RE.search(v) for v in written) or (
                is_secret and any(is_secret(v) for v in written)):
            out["dropped_secret"] += 1
            continue
        if len(kept) >= max_events:
            out["dropped_cap"] += 1
            continue
        kept.append({"content": content, "class": EXPERIENCE_CLASS, "ids": ids,
                     "outcome": outcome, "occurred": occurred, "confidence": conf})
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

    def __init__(self, *, prompt: str, staging_dir: Optional[str] = None,
                 brain_dir: str = DEFAULT_BRAIN_DIR, staging_mode: bool = True,
                 max_events_per_turn: int = DEFAULT_MAX_EVENTS, home: Optional[str] = None):
        self.prompt = prompt
        if staging_dir is None:  # default: under the owning profile's HERMES_HOME
            if home is None:
                from hermes_constants import get_hermes_home
                home = str(get_hermes_home())
            staging_dir = staging_dir_for_home(home)
        self.staging_dir = os.path.expanduser(staging_dir)
        self.brain_dir = os.path.expanduser(brain_dir)
        self.staging_mode = bool(staging_mode)
        self.max_events = max(1, int(max_events_per_turn))

    @property
    def dest_dir(self) -> str:
        return self.staging_dir if self.staging_mode else self.brain_dir

    def path_for(self, date: str, turn_id: str) -> str:
        return os.path.join(self.dest_dir, date, f"{turn_id}{FILE_SUFFIX}")

    def overlaps(self, *world_dirs: str) -> List[str]:
        """World-lane roots that collide with this lane's roots (empty = safe)."""
        return [w for w in world_dirs if w and any(
            dirs_overlap(mine, w) for mine in (self.staging_dir, self.brain_dir))]

    def system_prompt(self, event_date: str) -> str:
        return f"{self.prompt.rstrip()}\n\nEvent Date: {event_date}\n"

    def already_staged(self, turn_id: str) -> Optional[str]:
        for root in (self.staging_dir, self.brain_dir):
            hits = sorted(Path(root).glob(f"*/{glob.escape(turn_id)}{FILE_SUFFIX}"))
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
