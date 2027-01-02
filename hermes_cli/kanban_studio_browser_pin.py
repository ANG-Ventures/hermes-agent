"""``kanban create`` refuses a Studio pin a pool host would serve (t_542759ce, Ace msg 1576465603462569995).

Measured on t_8026c5c6 (comment 493279): since 2026-11-20 a ``requires: browser-identity`` /
``browser-session`` card places on any pool host (it leases the Studio's signed-in identity over
``browser_remote``). What still put browser cards on the Studio was the author's own ``host: studio``
line: 5 of the 5 browser cards created after 11-20 had one, and 4 of the 5 were read leases. In 14 days
two cards really needed the Studio (a sign back in; a re-login with the keychain).

:func:`refusal` refuses a create body that

1. pins the Studio (a ``host:`` line the dispatcher resolves to the Studio, ``requires: studio-host``, or
   the prose "must run on the Studio") beside a browser need (``requires: browser-identity`` /
   ``browser-session``), unless the body names a Studio-only step (:data:`STUDIO_ONLY_STEPS`); or
2. declares ``requires: studio-host`` with no browser need.

``requires: browser-session`` with no pin is not refused: it places correctly. Who creates does not
matter (operator, worker, chat): the only way past is the explicit override, CLI
``--studio-pin-ok "<reason>"``, recorded as :data:`OVERRIDE_EVENT` on the card. On a card a worker runs the reason
must start with :data:`OVERRIDE_PREFIX` (:func:`accepted_override`, t_e448fb9e): on 2027-01-01 eleven worker cards
were minted past this refusal with reasons such as "the builder exists only on the Studio", which ``ssh studio`` serves,
and the Studio start line held them overnight.
The dashboard's create and body edit run the check too, with no override.
``kanban edit --body`` runs the same check, same override, but only on an edit that ADDS the pin: a card whose old
body is already refused keeps editing (t_5ef4be2f).
A card no worker runs takes any reason, so giving it to a worker asks again (:func:`assign_refusal`, t_f450885e):
assign, reassign, a send-back, a review handed to a worker, ``edit --worker-ok``, ``kanban.default_assignee`` and the
triage writers (t_ccac4ce6).

Switch: ``kanban.studio_pin_guard`` in config.yaml, read on every create (default True; non-bool ->
default).
"""
from __future__ import annotations

import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Optional

from hermes_cli.kanban_studio_capability import placement_requirements
from hermes_cli.kanban_records import RecordsUnreadable

SWITCH = "studio_pin_guard"
OVERRIDE_EVENT = "studio_pin_override"
OVERRIDE_FLAG = "--studio-pin-ok"
OVERRIDE_PREFIX = "ssh cannot:"
# The body lines that let a pool host run work on the Studio. The refusal and the start-line wake both name them.
POOL_FORM = ("`requires: none` (or the card's other words) and `reach: studio`, each on its own line; the worker runs "
             "each Studio command with `ssh -n studio '<command>'`")
BROWSER_WORDS = ("browser-identity", "browser-session")
STUDIO_HOST_WORD = "studio-host"

# The ONE list of steps that only the Studio can do for a browser card. A body naming any of them keeps its pin.
STUDIO_ONLY_STEPS = (
    # "stop at the first sign-in page" names a page, not the step (t_491df799).
    ("first sign-in", re.compile(r"\bfirst[ -]+sign(?:ing)?[ -]*in\b(?![\s-]+(?:or\b|page|screen|form|prompt|wall))",
                                 re.IGNORECASE)),
    # "sign the identity back in", "Sign id-aliexpress-kyzcreig back in" (t_6256b8f5).
    ("sign back in", re.compile(r"\bsign(?:ing|s)?(?:[ \t]+\S+){0,3}?[ \t-]+back[ \t-]+in\b", re.IGNORECASE)),
    ("identity create", re.compile(r"\bidentity[ -]+creat(?:e|ion)\b|\bcreat(?:e|ing)[ -]+(?:a[ -]+|an[ -]+|the[ -]+)?"
                                   r"(?:new[ -]+)?identity\b", re.IGNORECASE)),
    ("keychain", re.compile(r"\bkeychain\b", re.IGNORECASE)),
)
_PROSE_PIN_RE = re.compile(r"\bmust[ \t]+run[ \t]+on[ \t]+the[ \t]+(?:mac[ \t-]+)?studio\b", re.IGNORECASE)


class StudioPinRefused(RuntimeError):
    """A card pinned to the Studio for its human was given to a worker with no reason that counts for a worker."""


def enabled() -> bool:
    """``kanban.studio_pin_guard`` (default True). Non-bool -> default."""
    try:
        from hermes_cli.config import load_config_readonly
        value = (load_config_readonly().get("kanban") or {}).get(SWITCH, True)
    except Exception:
        return True
    return value if isinstance(value, bool) else True


# Markdown emphasis is not wording: "**first sign-in** or verification page" is the same stop condition.
_EMPHASIS_RE = re.compile(r"[*_`~]+")
# "Do not sign back in", "never use the keychain": a negated step is a stop condition, not the step.
_NEGATED_RE = re.compile(r"\b(?:not|never|no|don'?t|without)[ \t]+(?:\S+[ \t]+){0,2}$", re.IGNORECASE)


def studio_step(body: Optional[str]) -> Optional[str]:
    """The first Studio-only step the body names (not negated), or None."""
    text = _EMPHASIS_RE.sub("", body or "")
    for name, pattern in STUDIO_ONLY_STEPS:
        for m in pattern.finditer(text):
            line_start = text.rfind("\n", 0, m.start()) + 1
            if not _NEGATED_RE.search(text[line_start:m.start()]):
                return name
    return None


def studio_pins(body: Optional[str], *, requirements=None) -> list:
    """How the body pins the Studio: ``host: studio``, ``requires: studio-host``, prose. ``[]`` = no pin."""
    from hermes_cli import kanban_host_capabilities as khc
    from hermes_cli import kanban_worker_pool as kwp
    pins = []
    host = requirements.host if requirements is not None else kwp.card_pin(body)
    if host is not None:
        from hermes_cli import kanban_db as kb
        fleet = kb.kanban_home() / "fleet"     # the dispatcher's registry: the Studio's hostname is the Studio
        if kwp.effective_pin(body, kwp.known_host_ids(fleet), kwp.pin_aliases(fleet),
                             requirements=requirements)[0] == kwp.PIN_STUDIO:
            pins.append("host: studio")
    words = requirements.hard if requirements is not None else khc.declared_words(body)
    if STUDIO_HOST_WORD in words:
        pins.append(f"requires: {STUDIO_HOST_WORD}")
    if _PROSE_PIN_RE.search(body or ""):
        pins.append('"must run on the Studio"')
    return pins


def verdict(body: Optional[str], *, requirements=None) -> Optional[str]:
    """``browser`` | ``studio-host`` (the rule that refuses) or None. Ignores the switch."""
    if not body and requirements is None:
        return None
    from hermes_cli import kanban_host_capabilities as khc
    words = requirements.hard if requirements is not None else khc.declared_words(body)
    pins = studio_pins(body, requirements=requirements)
    if pins and any(w in words for w in BROWSER_WORDS):
        return None if studio_step(body) else "browser"
    if STUDIO_HOST_WORD in words:
        return "studio-host"
    return None


def _no_worker_runs(card) -> bool:
    """``default`` and ``aegis`` are not exempt: they are profiles, and the dispatcher starts a worker on them."""
    from hermes_cli import kanban_db as kb
    assignee = getattr(card, "assignee", None) or ""
    return bool(getattr(card, "no_worker", False) or kb.is_human_reviewer(assignee)
                or kb.is_review_hold_assignee(assignee))


def accepted_override(reason: Optional[str], card) -> str:
    """The ``--studio-pin-ok`` reason when it counts for ``card`` (a task, or create's args), else ``""``: then the
    refusal stands. A card no worker runs takes any reason; an unassigned one is a worker card that has no lane yet."""
    reason = (reason or "").strip()
    if _no_worker_runs(card):
        return reason
    prefix, why = reason[:len(OVERRIDE_PREFIX)], reason[len(OVERRIDE_PREFIX):]
    return reason if prefix.lower() == OVERRIDE_PREFIX and len(why.split()) >= 3 else ""


def _worker_reason(conn, task_id: str) -> bool:
    """Whether the card has a recorded override whose reason counts for a worker."""
    from hermes_cli.kanban_db_graph import events_of_kind
    return any(accepted_override((e.payload or {}).get("reason"), None)
               for e in events_of_kind(conn, task_id, OVERRIDE_EVENT))


def _after_edit(rows, old_body, body, by_hand=frozenset()):
    """The placement an edit will leave (``kanban_db_attrs.after_edit``), or None (judge the text) with no rows."""
    from hermes_cli import kanban_db_attrs as attrs
    return None if rows is None else attrs.from_attrs(attrs.after_edit(rows, old_body, body, by_hand))


def _had_by_worker(card, profile: str) -> bool:
    """Whether ``profile`` takes the card over from a worker. ``default`` and ``aegis`` took any reason before they
    counted as workers, so a card they hold is judged when it goes to another one."""
    from hermes_cli import kanban_db as kb
    if not card.assignee or _no_worker_runs(card):
        return False
    return card.assignee == profile or card.assignee not in kb.OPERATOR_PROFILES


def assign_refusal(conn, task_id: str, profile: Optional[str], body: Optional[str] = None, *,
                   sends_back: bool = False) -> Optional[str]:
    """Why ``profile`` may not have the card: it is a worker, no worker holds the card yet, and the Studio pin has no
    recorded reason that counts for a worker. Else None. ``body``: the text the same write stores. A move from one
    worker to another is not judged again, unless the card ``sends_back``: then its holder is the reviewer."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_records import placement_edit_view
    if not profile or _no_worker_runs(SimpleNamespace(assignee=profile)):
        return None
    card = kb.get_task(conn, task_id)
    if card is None or (not sends_back and _had_by_worker(card, profile)):
        return None
    text = card.body if body is None else body
    try:
        if body is None:
            req = placement_requirements(conn, task_id)
        else:
            rows, by_hand = placement_edit_view(conn, task_id) or (None, frozenset())
            req = _after_edit(rows, card.body, body, by_hand)
    except RecordsUnreadable:
        req = None
    why = refusal(text, requirements=req)
    if not why or _worker_reason(conn, task_id):
        return None
    return (f"{why} On this card, write either one with `hermes kanban edit {task_id} --body-file <file>` (the "
            f"override: the same body and {OVERRIDE_FLAG}).")


def check_assign(conn, task_id: str, profile: Optional[str], body: Optional[str] = None, *,
                 sends_back: bool = False) -> None:
    """Raise :class:`StudioPinRefused` with :func:`assign_refusal`."""
    if why := assign_refusal(conn, task_id, profile, body, sends_back=sends_back):
        raise StudioPinRefused(f"cannot assign {task_id} to {profile}: {why} Then assign again.")


def review_refusal(conn, task_id: str, reviewer: Optional[str], run_id: Optional[int]) -> Optional[str]:
    """:func:`assign_refusal` for a card handed to ``reviewer``. The handback of a worker's run (``run_id``) is not
    judged: a refusal would strand its work. A run that claimed a review may be a person's (``operator_claim``)."""
    from hermes_cli import kanban_db as kb
    if run_id is not None and kb._retry_status_for_run(conn, task_id, run_id) != "review":
        return None
    return assign_refusal(conn, task_id, reviewer)


def worker_or_kept(conn, task_id: str, profile: Optional[str], body: Optional[str] = None) -> tuple[Optional[str], str]:
    """``(profile, "")``, or ``(None, <a sentence for the card's comment>)`` when the card may not go to ``profile``.
    For the triage writers: their other changes stand, and the card stays with whoever holds it."""
    if why := assign_refusal(conn, task_id, profile, body):
        return None, f" Not assigned to {profile}: {why}"
    return profile, ""


def check_child(conn, root_id: str, child: dict) -> None:
    """Raise :class:`StudioPinRefused` for a decomposed card that pins the Studio, unless its root has a worker's
    reason."""
    if (why := refusal(child.get("body"))) and not _worker_reason(conn, root_id):
        raise StudioPinRefused(f"child card {child['title']!r}: {why}")


def edit_preflight(conn, card, body: Optional[str], reason: Optional[str],
                   no_worker: Optional[bool] = None) -> tuple[str, Optional[str], bool]:
    """``(accepted override, refusal, whether to record the override)`` of a CLI edit (:func:`record_override` writes
    none for a body with no pin). ``no_worker``: what the same edit sets the flag to. Lifting it gives the card to the
    worker it names, so that is judged like an assign."""
    from hermes_cli.kanban_records import placement_edit_view

    after = card if card is None or no_worker is None else replace(card, no_worker=no_worker)
    override = accepted_override(reason, after)
    if card is None or not enabled():
        return override, None, False
    if body is not None:
        try:
            rows, by_hand = placement_edit_view(conn, card.id) or (None, frozenset())
            why = edit_refusal(rows, body, card.body, by_hand)
        except RecordsUnreadable:
            return override, "attrs_unreadable", False
        if override:
            return override, None, True
        if why:
            return override, why, False
    if card.no_worker and not after.no_worker:
        return override, assign_refusal(conn, card.id, card.assignee, body), False
    return override, None, False


def check_body(body: Optional[str], old_body: Optional[str] = None) -> None:
    """Raise ``ValueError`` with the refusal for the text a door with no override is about to store in place of
    ``old_body`` (None: a new card)."""
    if why := edit_refusal(None, body, old_body):
        raise ValueError(why)


def edit_refusal(rows, body, old_body, by_hand=frozenset()):
    """Judge the rows the edit will leave (``kanban_db_attrs.after_edit``), or the text when there are none to read."""
    if verdict(old_body, requirements=_after_edit(rows, old_body, old_body, by_hand)) is not None:
        return None
    return refusal(body, requirements=_after_edit(rows, old_body, body, by_hand))


def refusal(body: Optional[str], *, requirements=None) -> Optional[str]:
    """The refusal text for this create body, or None (allowed, or the switch is off)."""
    rule = verdict(body, requirements=requirements)
    if rule is None or not enabled():
        return None
    pins = ", ".join(studio_pins(body, requirements=requirements))
    override = (f"Override (operator, recorded on the card): `hermes kanban create ... {OVERRIDE_FLAG} "
                f"\"{OVERRIDE_PREFIX} <why>\"`, only for work `ssh studio` cannot do (data that must not leave the Studio, "
                "a timing of the Studio itself). A file, tool or key that exists only on the Studio is no reason: ssh "
                "reaches it.")
    if rule == "browser":
        steps = ", ".join(name for name, _ in STUDIO_ONLY_STEPS)
        return (f"studio-pin: this card pins the Studio ({pins}) beside a browser need, and names no Studio-only "
                f"step ({steps}). Pool route: drop the pin and keep the `requires:` browser line as it is; a pool "
                "worker leases the Studio's signed-in identity. " + override)
    return (f"studio-pin: `requires: {STUDIO_HOST_WORD}` pins the card to the Studio, and the Studio start line "
            f"can hold it for hours. Write this instead: {POOL_FORM}. " + override)


def record_override(conn, task_id: str, body: Optional[str], reason: str, *,
                    actor: Optional[str] = None) -> Optional[dict]:
    """One :data:`OVERRIDE_EVENT` when the body really would have been refused; else nothing. When the rows cannot
    be read nobody can tell, and the override was used: the event says so, with the pins the text names."""
    try:
        req = placement_requirements(conn, task_id)
        rule = verdict(body, requirements=req)
    except RecordsUnreadable:
        req, rule = None, "attrs_unreadable"
    if rule is None:
        return None
    from hermes_cli import kanban_db as kb
    payload = {"rule": rule, "pins": studio_pins(body, requirements=req),
               "reason": reason.strip(), "by": actor or "operator"}
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, OVERRIDE_EVENT, payload)
    return payload
