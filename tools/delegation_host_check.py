"""Does a brief need the host that dispatches it? (t_b6b1d3c8)

A ``delegate_task`` child runs its commands on a pool host unless its task says otherwise. A brief that names a path in
this host's home, or says it runs on the Studio, was written for a child that runs here.
"""
from __future__ import annotations

import re
from typing import Optional

#: The brief says where it runs. A subject or a clause start comes first, so "the gateway process runs on the Studio" and
#: "do not run pytest on the Studio" do not count.
_RUNS_ON_STUDIO = re.compile(
    r"(?:(?:^|[.;:!?(\"'\n])\s*|\b(?:you|it|this (?:task|job|child|brief|work)|must|should|will)\s+)"
    r"(?:must\s+|should\s+|will\s+)?"
    r"((?:(?:run|work|execute)s?|(?:are\s+)?(?:running|working)|are)\s+(?:only\s+|directly\s+|locally\s+)?"
    r"on\s+(?:the\s+|this\s+)?[*_`]*(?:Mac\s+)?Studio\b)", re.I)

#: A path a pool host can read, not the far side of ``host:/mnt/...``.
_POOL_PATH = r"(?<![\w:/])(?<!:['\"])/mnt/"
#: Between the two paths of a mapping. A bare copy ("rsync A /mnt/B") has none of these.
_MAPS = r"(?:->|=>|→|\s=\s|\bpool\b|\bmount(?:ed|s)?\b|\bmap(?:s|ped)?\b|\bvisible\b)"
#: The gap stays in one sentence.
_GAP = r"(?:(?!\.\s)[^\n]){0,120}?"
_MAPPED_AFTER = re.compile(rf"{_GAP}{_MAPS}{_GAP}{_POOL_PATH}", re.I)
_MAPPED_BEFORE = re.compile(rf"{_POOL_PATH}{_GAP}{_MAPS}{_GAP}$", re.I)


def needs_this_host(goal: object, context: object, home: str, on_studio: bool) -> Optional[str]:
    """What in the brief exists only on this host, as words for a refusal (``names /Users/a/x``), else None.

    ``home`` is this host's home directory. A path in it does not count where the brief maps it to a ``/mnt/`` path.
    ``on_studio``: this host is the Studio, so a brief that says it runs there means here."""
    text = "\n".join(t for t in (goal, context) if isinstance(t, str))
    home = home.rstrip("/")
    if home:
        for m in re.finditer(rf"(?<![\w.~-]){re.escape(home)}(?![\w-]|\.\w)[^\s'\"`),;]*", text):
            if not (_MAPPED_AFTER.match(text, m.end()) or _MAPPED_BEFORE.search(text[max(0, m.start() - 300):m.start()])):
                return f"names {m.group().rstrip('.:')[:120]}"
    said = _RUNS_ON_STUDIO.search(text) if on_studio else None
    return f"says \"{' '.join(said.group(1).split())}\"" if said else None
