"""Does a brief need the host that dispatches it? (t_b6b1d3c8)

A ``delegate_task`` child runs its commands on a pool host unless its task says otherwise. A brief that names a path in
this host's home, or says it runs on the Studio, was written for a child that runs here.
"""
from __future__ import annotations

import re
from typing import Optional

#: The brief says where it runs. Its subject is the child, or a clause starts there, so "the gateway will run on the
#: Studio" and "do not run pytest on the Studio" do not count.
_RUNS_ON_STUDIO = re.compile(
    r"(?:(?:^|[.;:!?(\"'\n])\s*|\bplease\s+|\b(?:you|it|this|(?:this|the) (?:task|job|child|brief|work)|"
    r"(?:your|all)\s+(?:(?:terminal|shell)\s+)?(?:commands?|terminal|shell|tools|work))\s+)"
    r"(?:must\s+|should\s+|will\s+)?"
    r"((?:(?:run|work|execute)s?|(?:are\s+)?(?:running|working)|are)\s+(?:only\s+|directly\s+|locally\s+)?"
    r"on\s+(?:the\s+|this\s+)?[*_`]*(?:Mac\s+)?Studio\b)", re.I)

#: A path a pool host can read, not the far side of ``host:/mnt/...``.
_POOL_PATH = r"(?<![\w:/])(?<!:['\"])/mnt/"
_ARROW = r"(?:->|=>|→|\s=\s)"
#: What may stand between the two sides of a mapping: marks and one bracketed note, no words. So a mapping covers only the
#: two paths it joins; a mount named elsewhere in the sentence, as in "copy A, the share is mounted at /mnt/B", does not.
_JOIN = r"[^\w/\n(]{0,6}(?:\([^()\n]{0,80}\)[^\w/\n]{0,6})?"
#: ``A -> /mnt/B``, ``A ; pool host: /mnt/B``, ``A is mounted at /mnt/B``.
_MAPPED_AFTER = re.compile(
    rf"{_JOIN}(?:{_ARROW}|\(?pool(?:\s+(?:host|path|side))?[*_`]*\s*:|"
    rf"\(?(?:(?:which\s+)?(?:is|are)\s+)?(?:mounted|mapped|visible)\b[^/\n.,;]{{0,60}}\s(?:at|as|to|under)\s)"
    rf"[^\w/\n]{{0,6}}{_POOL_PATH}", re.I)
#: ``/mnt/B = A``, ``/mnt/B (Studio: A)``, and a fallback: ``/mnt/B (if that mount is missing: ... A)``.
_MAPPED_BEFORE = re.compile(
    rf"{_POOL_PATH}[^\s'\"`),;]*{_JOIN}(?:{_ARROW}|<-|←|\(?studio(?:\s+(?:host|path|side))?[*_`]*\s*:|"
    rf"\(?if (?:that|the|this) mount\b[^/\n]{{0,80}})[^\w/\n]{{0,6}}$", re.I)


def needs_this_host(goal: object, context: object, home: str, on_studio: bool) -> Optional[str]:
    """What in the brief exists only on this host, as words for a refusal (``names /Users/a/x``), else None.

    ``home`` is this host's home directory. A path in it does not count where the brief maps it to a ``/mnt/`` path.
    ``on_studio``: this host is the Studio, so a brief that says it runs there means here."""
    text = "\n".join(t for t in (goal, context) if isinstance(t, str))
    home = home.rstrip("/")
    if home:
        for m in re.finditer(rf"(?<![\w.~-]){re.escape(home)}(?![\w]|-(?!>)|\.\w)(?:(?!->|=>|→)[^\s'\"`),;])*", text):
            if not (_MAPPED_AFTER.match(text, m.end()) or _MAPPED_BEFORE.search(text[max(0, m.start() - 300):m.start()])):
                return f"names {m.group().rstrip('.:')[:120]}"
    said = _RUNS_ON_STUDIO.search(text) if on_studio else None
    return f"says \"{' '.join(said.group(1).split())}\"" if said else None
