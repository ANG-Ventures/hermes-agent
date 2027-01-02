"""Who wrote which part of the text a turn runs with (``MessageEvent._written``), for its row's ``origin``.

``_written`` holds ``session_rules.origin.Part`` s in text order. The adapter that received a person's message writes it
(``MessageEvent.record_said``), ``inbound_record.mark_merged`` adds the parts of every message merged into the event, and
the admission envelope and the restart spool carry it. None: nobody recorded the writer, so only the producer's own
flags name one. ``()``: a hook or an edit replaced the text, so nobody is named.

The parts are checked against the text the turn runs with (``fit_parts``). Text they do not account for has no known
writer, and a reader then judges the row by its wording, as before the stamp."""
from __future__ import annotations

from typing import Any, Iterable, Optional

from gateway import wake_kind as wakes
from session_rules.automation import automation_descriptor
from session_rules.origin import (
    HOSTS, OPENERS, ORIGIN_SPANS, Part, fit_parts, join_parts, known_origin, parts_of, request_parts, span_list)

_AUTHOR_ORIGINS = {"wake": "wake", "plugin": "wake", "goal": "continuation", "resume": "continuation", "cron": "cron",
                   "api": "client"}
_HOST_PROMPTS_MAX = 32
# Who can have written a text a TUI command hands its client, as the backend tells the chat's owner (``host_prompt``).
# /goal resume: ``continuation``. A hosted room's task: ``client``. /retry: the writer of the row it sends again, and
# every origin here is one of a row it can pick. Not ``human``: the backend sends no field for a person's text. Not
# ``review``: a background review's transcript is never stored, and /retry passes over an imported one.
COMMAND_ORIGINS = frozenset({"steer", "client", "wake", "cron", "continuation", "branch_task", "summary", "context_note"})


def recorded(text: Any, typed: Any, source: Any) -> tuple:
    """``_written`` of a message as its adapter received it: *typed* is what its sender typed in it, None when his words
    cannot be told from others'. A bot is no person, and no origin names one."""
    text = text if isinstance(text, str) else ""
    if isinstance(typed, str) and not getattr(source, "is_bot", False):
        if typed.strip() == text.strip():
            return (Part("human", None, text),)
        if fitted := fit_parts(text, [Part("human", None, typed.strip())]):
            return tuple(fitted)
    return (Part(None, None, text),)


def flagged_origin(event: Any) -> Optional[str]:
    """The origin the event's producer flagged. A person is never the default."""
    from gateway.session_results import _WAKE_AUTHORS
    if getattr(event, "_leftover_steer", False):
        return "steer"
    if not (getattr(event, "internal", False) or getattr(event, "_heartbeat_session_id", None)):
        return None
    kind = getattr(event, "wake_kind", None)
    return None if kind == wakes.BOT else _AUTHOR_ORIGINS[_WAKE_AUTHORS.get(kind, "wake")]


def parts(event: Any) -> list[Part]:
    """The recorded parts, else the whole text as its producer flagged it."""
    text = getattr(event, "text", None)
    text = text if isinstance(text, str) else ""
    held = getattr(event, "_written", None)
    if held is None:
        return [Part(flagged_origin(event), None, text)]
    return [Part(*part) for part in held] or [Part(None, None, text)]


def merged(target: Any, others: Iterable[Any]) -> tuple:
    """``_written`` of *target* once *others* are merged into it. Call it before the texts are joined."""
    return tuple(part for event in (target, *others) for part in parts(event))


def without_first(event: Any, text: str) -> Optional[tuple]:
    """``_written`` of *event* once its leading part *text* was cut."""
    held = parts(event)
    return tuple(held[1:]) if len(held) > 1 and held[0].text == text else ()


def of_command(event: Any, text: str) -> tuple:
    """``_written`` of the turn that runs the *text* a person typed behind a command."""
    held = parts(event)
    mine = {part.origin for part in held} == {"human"} and isinstance(text, str) and any(text in p.text for p in held)
    return (Part("human" if mine else None, None, text),)


def of_row(row: Any, text: str) -> tuple:
    """``_written`` of a turn that sends the stored *row*'s *text* again."""
    if held := parts_of(row):
        # All of it, or what /retry leaves of a row the host joined: the request, or all but what the host put around it.
        for sent in (held, request_parts(held), [part for part in held if part.origin not in HOSTS]):
            fit = fit_parts(text, sent)
            if fit and len(fit) == sum(bool(part.text.strip()) for part in sent):
                return tuple(part._replace(uid=None) for part in fit)
        return ()
    return (Part(known_origin(row.get("origin")), None, text),) if row.get("content") == text else ()


def fitted(event: Any) -> tuple[Optional[str], Optional[list[Part]]]:
    """``(origin, parts)`` of the text *event* runs with: the one origin of all of it, else the parts, else neither."""
    if event is None:
        return None, None
    text, held = getattr(event, "text", None), parts(event)
    origins = {part.origin for part in held}
    if len(held) == 1 and held[0].text == text:
        return held[0].origin, None
    # A part without text is an attachment's: what the host writes for it later cannot be placed.
    if len(origins) > 1 and any(not part.text.strip() for part in held):
        return None, None
    if not (found := fit_parts(text, held)):
        return None, None
    origins = {part.origin for part in found}
    return (origins.pop(), None) if len(origins) == 1 else (None, found)


def masked(held: Iterable[Part], text: Any, hidden: Any) -> tuple:
    """The parts *held* of *text* as they stand in *hidden*, the same text with card numbers masked: cut from it, so they
    show nothing it hides. ``()`` when they do not tile *text*, or the mask put JSON quotes in a text of several."""
    found = fit_parts(text, held) or []
    if len(found) < 2:
        return tuple(part._replace(text=hidden) for part in found)
    if len(hidden) != len(text):
        return ()
    out, at = [], 0
    for part in found:
        at += part.gap if out else 0
        out.append(part._replace(text=hidden[at:at + len(part.text)]))
        at += len(part.text)
    return tuple(out)


def envelope_spans(event: Any) -> Optional[list]:
    """The layout a durable admission commits beside its text; None when nobody is named."""
    if getattr(event, "_written", None) is None:
        return None
    origin, found = fitted(event)
    if found is None:
        found = [Part(origin, None, event.text)] if origin else None
    return span_list(found) if found else None


def from_spans(text: Any, spans: Any) -> tuple:
    return tuple(parts_of({"content": text, "display_metadata": {ORIGIN_SPANS: spans}}) or ())


def note_host_prompt(prompts: dict, text: Any, origin: Optional[str] = None) -> None:
    """A command handed *text* to a client, which sends it as its next input: it is not what the person typed. Each
    command adds its own note, and one submission uses one up: two commands can hand out the same text."""
    if isinstance(text, str) and text.strip():
        prompts[_key(text)] = (*prompts.pop(_key(text), ()), known_origin(origin))[-_HOST_PROMPTS_MAX:]
        while len(prompts) > _HOST_PROMPTS_MAX:
            prompts.pop(next(iter(prompts)))


def note_directive(prompts: dict, result: Any, arg: Any, origin: Optional[str] = None) -> None:
    """``note_host_prompt`` for a command's *result*, unless it hands back the *arg* the person typed."""
    if isinstance(result, dict) and result.get("type") in ("send", "skill") and result.get("message") != arg:
        note_host_prompt(prompts, result.get("message"), "continuation" if result.get("goal_resume") else origin)


def note_rewound(prompts: dict, result: Any) -> None:
    """A rewind hands its client the row it took back, and the client's /retry sends that text again: what a wake or a
    continuation wrote stays theirs. A person's text needs no note."""
    row = (result.get("target_message") if isinstance(result, dict) else None) or {}
    # The rewind has committed by now, so a stored layout nobody can read names nobody instead of failing it.
    spans = (row.get("display_metadata") or {}).get(ORIGIN_SPANS) or [[row.get("origin")]]
    readable = isinstance(spans, list) and all(isinstance(span, list) and span for span in spans)
    writers = {known_origin(span[0]) for span in spans} - HOSTS if readable else set()
    if len(writers) == 1 and (writer := writers.pop()) in OPENERS:
        note_host_prompt(prompts, row.get("content"), writer)


def host_prompt(prompts: Any, text: Any) -> Optional[dict]:
    """``{"origin": ...}`` when *text* is one a command handed the client and the client has not sent yet. Commands that
    name different writers of one text leave it without an origin: nothing says which of them this one is."""
    if not prompts or not isinstance(text, str) or not (noted := prompts.get(_key(text))):
        return None
    return {"origin": noted[0] if len(set(noted)) == 1 else None}


def take_host_prompt(prompts: Any, text: Any) -> None:
    """The client sent *text* for one command: once every note is used up, the same words are the person's own. While
    the notes name different writers, nothing says which one was used, so those left name nobody."""
    if prompts and isinstance(text, str) and (noted := prompts.pop(_key(text), ()))[1:]:
        prompts[_key(text)] = noted[1:] if len(set(noted)) == 1 else (None,) * (len(noted) - 1)


def client_origin(prompts: Any, text: Any) -> Optional[str]:
    """Who wrote the *text* a person's own client submitted."""
    if not isinstance(text, str):
        return None
    return known_origin(noted["origin"]) if (noted := host_prompt(prompts, text)) else "human"


def command_may_name(sent: Any) -> bool:
    """Whether the ``host_prompt`` *sent* names a writer in ``COMMAND_ORIGINS``, or none this release knows (a newer
    backend's origin is stored as unknown). Its shape is ``session_cli_turn.admit_cli_turn``'s to check."""
    origin = known_origin(sent.get("origin")) if isinstance(sent, dict) else None
    return origin is None or origin in COMMAND_ORIGINS


def _key(text: str) -> str:
    from hermes_cli.input_sanitize import sanitize_user_prompt_text
    return sanitize_user_prompt_text(text).strip()


def claimed(row: dict, peer: Any = None) -> tuple:
    """``_written`` of an admitted input: each member of its batch in the order ``session_queue_batch._join`` puts them.
    *peer*: the bot whose words this session's client forwards (``session_a2a.forward_author``)."""
    from gateway.session_queue_batch import batch_label
    rows = row.get("origin_rows") or [row]
    mixed = len({bool(automation_descriptor(r["payload"])) for r in rows}) > 1
    out: list[Part] = []
    for member in rows:
        found = _admitted(member, peer)
        if mixed:
            out.append(Part("context_note", None, batch_label(member["payload"])))
            found = [found[0]._replace(gap=1), *found[1:]]
        out += found
    return tuple(out)


def _admitted(row: dict, peer: Any = None) -> list[Part]:
    from gateway.session_operator import is_viewer_input
    from gateway.session_results import input_facts
    payload = row["payload"]
    text = payload["text"]
    if not isinstance(text, str):
        return [Part(None, None, "")]
    if writer := row.get("resumed_writer"):  # the claim rebuilt it (``goal_command.refresh_resume``)
        return [Part(writer[0], None, text)]
    if automation_descriptor(payload):
        facts = input_facts(payload, principal_id=row.get("principal_id") or "", request_id=row.get("request_id") or "")
        return [Part(None if facts.wake_kind == wakes.BOT else _AUTHOR_ORIGINS[facts.author_kind], None, text)]
    if "native_text_v1" in payload:
        spans = payload["native_text_v1"].get("written")
        return list(from_spans(text, spans)) or [Part(None, None, text)]
    author = input_facts(payload, principal_id=row.get("principal_id") or "", request_id=row.get("request_id") or "").author_kind
    if author != "person":  # a program's request; a kanban card's brief has no origin of its own
        return [Part(_AUTHOR_ORIGINS[author] if author in ("api", "cron") else None, None, text)]
    # A person's own client. A run nobody attends, a script's one-shot, another bot's words and a hidden send prove no
    # person typed the text.
    cli = payload.get("cli_turn_v1") or {}
    if (sent := cli.get("host_prompt")) is not None:  # a command wrote it (``SessionAuthority._submit``)
        return [Part(known_origin(sent.get("origin")), None, text)]
    typed = (is_viewer_input(row) and not peer and not payload.get("unattended") and not payload.get("finite")
             and not cli.get("turn_author") and not (payload.get("display_v1") or {}).get("kind"))
    return [Part("human" if typed else None, None, text)]
