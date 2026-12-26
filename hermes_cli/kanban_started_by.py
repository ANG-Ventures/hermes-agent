"""What started a card, and what the owner will notice when it is done (t_959718ee). Measurement only.

Two optional facts, stored as ``task_attrs`` rows by :mod:`hermes_cli.kanban_records_schema` (``started_by`` with
the owner's message id in ``reason``, and ``owner_notices``). Nothing reads them to decide anything: no gate, no order, no refusal. A create without them
succeeds and prints :func:`ask_line`; hermes-home ``scripts/work-origin-report.py`` counts them.

``started_by`` is filled in when the source is known (:func:`derive`): a main-red or CI producer is ``pipeline-repair``,
a body that cites an owner message id is ``owner-ask``. The row's ``source`` says who decided: ``flag`` (the minter),
``producer`` / ``body`` (derived), ``inherited`` (a decomposition child).
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Optional

STARTED_BY = "started_by"
OWNER_NOTICES = "owner_notices"
OWNER_ASK = "owner-ask"
PIPELINE_REPAIR = "pipeline-repair"
CLASSES = {
    OWNER_ASK: "the owner asked for it (add his message id: owner-ask:<id>)",
    "owner-fault": "a fault the owner reported (owner-fault:<id>)",
    "found-fault": "a fault we found",
    PIPELINE_REPAIR: "repair of our own CI, deploy or agent pipeline",
    "upkeep": "pins, copies, routine maintenance",
    "agent-idea": "an agent's own idea",
}
NOTHING = "nothing"
FLAG_HELP = ("What started this card, for the weekly work report (never a gate): "
             + "; ".join(f"{name} = {what}" for name, what in CLASSES.items()) + ".")
NOTICE_HELP = "One line: what the owner will notice when this is done, or 'nothing'."

# Machine minters of main-red and CI cards: by author, by dedup key or signature, by title.
_CI_AUTHORS = frozenset({"main-green-streak", "ci-red-owner", "main-tip-red", "main_tip_red", "main-tip-red-rollup",
                         "main-red-watch", "landing-queue", "landing-advisory", "gate-C", "ci-fail-owner-route",
                         "ci-wall-weekly"})
_CI_KEY_RE = re.compile(r"(?:main-red|main-tip-red|main-tip-red-rollup|main-green-streak|ci-red-owner|"
                        r"ci-fail-owner-route|ci-advisory-landed)[:-]")
_CI_TITLE_RE = re.compile(r"(?i)\bmain(?:[- ]|\s+ci\s+)red\b")
# "Discord 1586290210092748841", "Discord msg 158...", "msg158...". A bare, thread or channel number is not a message.
# The runs are bounded: this reads every new card's body, and two open runs are quadratic on a long gap.
_MESSAGE_RE = re.compile(r"(?i)(?:discord|\bmsg|\bmessage)[\s:#(]{0,8}(?:msg|message|id)?[\s:#]{0,8}"
                         r"(\d{17,20})(?!\d)")
# A standing order cited as the RIGHT to mint, not as the request. On 200 hand-labelled merges (t_e54b05a8) skipping
# these took the rule from 60 right of 85 to 59 right of 75.
_AUTHORITY_RE = re.compile(r"(?i)mint authority|\bang\b.{0,12}\bloop|alerts round|goal order")
# The id is stated, not guessed, so it may be a short Telegram one.
_CLASS_RE = re.compile(r"([a-z]+(?:[ _-]+[a-z]+)*)\s*(?::\s*(\d{1,20}))?", re.IGNORECASE)

# ``((class, message id, source) or None, the owner-notices line or None)``
Facts = tuple[Optional[tuple[str, Optional[str], str]], Optional[str]]


def parse(value: Optional[str]) -> Optional[tuple[str, Optional[str]]]:
    """``(class, message id)`` of a ``CLASS[:MESSAGE_ID]`` value; None when it names no known class."""
    match = _CLASS_RE.fullmatch((value or "").strip())
    name = re.sub(r"[ _]+", "-", match.group(1).lower()) if match else ""
    return (name, match.group(2)) if match and name in CLASSES else None


def notice(value: Optional[str]) -> Optional[str]:
    """The one stored line, or None when empty."""
    line = " ".join((value or "").split())
    return NOTHING if line.lower().rstrip(".") in (NOTHING, "none") else line or None


def tool_facts(args: Mapping[str, Any], redact: Callable[[str], str]) -> dict[str, Optional[str]]:
    """The two facts of a ``kanban_create`` call. A value that is not text counts as absent, never as a refusal."""
    return {k: redact(v) if isinstance(v := args.get(k), str) else None for k in (STARTED_BY, OWNER_NOTICES)}


def owner_message_id(body: Optional[str]) -> Optional[str]:
    """The first owner message id the body cites as its request. The ``origin:`` line holds a chat id, not a message."""
    for line in (body or "").splitlines():
        if line.lower().startswith("origin:"):
            continue
        authority = _AUTHORITY_RE.search(line)
        for match in _MESSAGE_RE.finditer(line):
            if not authority or match.start() < authority.start():
                return match.group(1)
    return None


def derive(card: Mapping[str, Any]) -> Optional[tuple[str, Optional[str], str]]:
    """``(class, message id, source)`` known from the card row itself, else None."""
    keys = (card.get("signature") or "", card.get("idempotency_key") or "")
    if (card.get("created_by") in _CI_AUTHORS or any(_CI_KEY_RE.match(k) for k in keys)
            or _CI_TITLE_RE.search(card.get("title") or "")):
        return PIPELINE_REPAIR, None, "producer"
    message = owner_message_id(card.get("body"))
    return (OWNER_ASK, message, "body") if message else None


def facts(card: Mapping[str, Any], started_by: Optional[str] = None, owner_notices: Optional[str] = None) -> Facts:
    """What to store for a new card; what the minter said wins over what is derived. It scans the whole body, so
    ``create_task`` calls it before it takes the board write lock."""
    said = parse(started_by)
    if not said:
        return derive(card), notice(owner_notices)
    cited = owner_message_id(card.get("body")) if said[0].startswith("owner-") else None
    return (said[0], said[1] or cited, "flag"), notice(owner_notices)


def check_edit(started_by: Optional[str], owner_notices: Optional[str]) -> None:
    """Raise ``ValueError`` on a value an edit cannot store. The value is the whole request there, unlike on create."""
    if started_by is not None and parse(started_by) is None:
        raise ValueError(f"kanban edit: --started-by {started_by!r}: expected one of {', '.join(CLASSES)}, "
                         "with :<message id> if he asked")
    if owner_notices is not None and notice(owner_notices) is None:
        raise ValueError("kanban edit: --owner-notices is empty (say 'nothing' when the owner will notice nothing)")


def ask_line(have: Mapping[str, Optional[str]], task_id: str, given: Optional[str] = None,
             given_notice: Optional[str] = None) -> Optional[str]:
    """The one line a create prints when ``have`` lacks a fact. ``given`` / ``given_notice``: what the caller typed.
    They differ from ``have`` when the create returned an existing card (idempotency key, signature)."""
    flags = []
    said, line = parse(given), notice(given_notice)
    unknown = bool(given) and said is None
    lost_start = said is not None and (said[0] != have[STARTED_BY] or said[1] not in (None, have["message_id"]))
    lost_notice = line is not None and line != have[OWNER_NOTICES]
    if unknown or lost_start or not have[STARTED_BY]:
        flags.append(f"--started-by <{'|'.join(CLASSES)}>")
    if lost_notice or not have[OWNER_NOTICES]:
        flags.append('--owner-notices "<one line, or nothing>"')
    if not flags:
        return None
    return ((f"started-by {given!r} is not a known class; " if unknown else "")
            + ("this card already existed and what you gave was not stored; " if lost_start or lost_notice else "")
            + "please say what started this card and what the owner will notice: "
            + f"hermes kanban edit {task_id} {' '.join(flags)}")


def show_line(have: Mapping[str, Optional[str]]) -> str:
    """The recorded facts in words: ``owner-ask (message 158..., from body); owner will notice: ...``, or ``-``."""
    if not have[STARTED_BY] and not have[OWNER_NOTICES]:
        return "-"
    message = f"message {have['message_id']}, " if have["message_id"] else ""
    started = f"{have[STARTED_BY]} ({message}from {have['started_by_source']})" if have[STARTED_BY] else "not recorded"
    return f"{started}; owner will notice: {have[OWNER_NOTICES] or 'not recorded'}"
