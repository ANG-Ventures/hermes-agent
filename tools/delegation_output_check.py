"""Does a brief ask for a file deliverable without saying where the durable copy goes? (t_0aab7067)

A pool-placed ``delegate_task`` child and a ``scratch`` kanban card both start in a directory that is deleted later.
A brief that says "build the site" and names no output location gets it built there.
"""
from __future__ import annotations

import re
from typing import Optional

_MAKE = (r"(?:re)?(?:build|create|make|produce|generate|render|export|draft|design|compile|assemble|write|record|"
         r"prepare)")
_THING = (r"(?:web ?sites?|sites?|web ?pages?|landing pages?|films?|videos?|movies?|trailers?|animations?|clips?|renders?|"
          r"illustrations?|posters?|logos?|icons?|mock-?ups?|pdfs?|docx|word (?:doc\w*|cop\w+)|slides?|"
          r"slide decks?|decks?|pptx|spreadsheets?|workbooks?|xlsx|csvs?|exports?|zips?|stls?|3d models?|songs?|"
          r"report files?|html(?: files?| pages?)?|games?)")
#: The verb opens a clause, the thing follows within a few words: "Build a showpiece website".
_ASK = re.compile(rf"(?:^|[.;:!?\n]\s*|\b(?:and|then|to|must|please)\s+){_MAKE}\s+(?:[\w'’\"/&+-]+,?\s+){{0,6}}?{_THING}\b",
                  re.I | re.M)
_NEGATED = re.compile(r"\b(?:no|not|never|don'?t|without|nothing|cannot|nor|how)\b[^.;\n]{0,40}$", re.I)

#: A path that something is written to: an output word, then the path, in one sentence. Temporary roots do not count.
_PATH = r"(?:~|\$HOME|/)[\w.@+<>{}$-]*/[^\s'\"`),;]+"
_WRITES = re.compile(rf"\b(?:sav\w+|writ\w+|output\w*|deliver\w*|put|cop\w+|stor\w+|plac\w+|export\w*|render\w*|work|under|into|"
                     rf"inside|in|to|at|as|folder|director(?:y|ies)|build|lives?|goes)\b[^.;\n]{{0,60}}?(?<![\w/.:~])({_PATH})", re.I)
#: The workspace roots are the pool hosts' and a Hermes home's (``kanban_db.workspaces_root``), not any folder of that name.
_TEMP = re.compile(r"^(?:/private)?/(?:tmp|var/tmp|dev/shm|run)(?:/|$)|^/Volumes/fleet-scratch/workspaces/|"
                   r"/\.hermes[\w-]*/(?:profiles/[^/]+/)?kanban/(?:boards/[^/]+/)?workspaces/")
#: The input the brief reads from is not where output goes.
_READS = re.compile(r"\b(?:read|see|follow|load|from|brief|source|input|using|open|inspect)\b[^.;\n]{0,60}$", re.I)
#: "read X and save Y to PATH": the clause that owns PATH starts here, so a read word before it does not count.
_SAVES = re.compile(r"(?:,|\b(?:and|then|to))\s+(?:then\s+|also\s+)?(?:save|write|put|copy|export|deliver|store|place|render|"
                    r"build|output)\b", re.I)
#: The work leaves the host another way (a push, an upload, an attachment; a commit alone stays in the folder), or the brief says none of it is kept.
_LEAVES = re.compile(r"\b(?:push(?:ed)?|open|draft|existing) [^.;\n]{0,40}\b(?:prs?|pull requests?|branch)\b|\bpush\b|"
                     r"kanban_attach|\battach (?:it|the|them|every|each)\b|\bupload\b|\bpublish\b|\bdeploy\b|\bscp\b|\brsync\b|"
                     r"\bgoogle (?:docs?|drive|sheets?|slides?)\b|\bnothing to keep\b", re.I)
#: The location may be in a file or skill this check does not read.
_ELSEWHERE = re.compile(r"\b(?:brief|task|instructions?|spec|rules)\b[^.;\n]{0,60}\b(?:file|is|in|at|from)\b[^.;\n]{0,40}(?:~|/)[\w.-]+/|"
                        r"\bnamed (?:in|by) (?:the|that|this|its) (?:skill|brief|card|file)\b", re.I)


def _says(pattern: re.Pattern, text: str) -> bool:
    return any(not _NEGATED.search(text[max(0, m.start() - 60):m.start()]) for m in pattern.finditer(text))


def _is_input(text: str, m: re.Match) -> bool:
    before = text[max(0, m.start() - 60):m.start(1)]
    return bool(_READS.search(_SAVES.split(before)[-1]))


def missing_output_location(goal: Optional[str], context: Optional[str] = None) -> Optional[str]:
    """The words of ``goal`` that ask for a file deliverable when neither text says where it is kept, else None."""
    goal = goal if isinstance(goal, str) else ""
    text = f"{goal}\n{context if isinstance(context, str) else ''}"
    ask = next((m for m in _ASK.finditer(goal) if not _NEGATED.search(goal[max(0, m.start() - 60):m.start() + 1])), None)
    if ask is None or _says(_LEAVES, text) or _ELSEWHERE.search(text):
        return None
    for m in _WRITES.finditer(text):
        if not _TEMP.search(m.group(1)) and not _is_input(text, m):
            return None
    return " ".join(ask.group().split()).lstrip(".;:!? ")[:120]
