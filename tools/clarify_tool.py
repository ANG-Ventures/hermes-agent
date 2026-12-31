"""Clarify tool: structured multiple-choice / open-ended questions to the user.
Schema, validation and a thin dispatcher; the UI lives in a platform-provided
callback (cli.py, gateway/run.py, tui_gateway)."""

import copy
import json
import re
import uuid
from typing import Any, Callable, Dict, Optional
from urllib.parse import urlsplit

from approval.human_input_hooks import ClarifyQuestion, human_input_request
from gateway import ask_store

MAX_CHOICES = 4  # the UI always appends an "Other (type your answer)" row
MAX_QUESTIONS = 5  # independent questions per call
# Per-choice cap. Surfaces wrap long choice text (newlines kept), so anything longer is rejected here, at the
# source, instead of a surface silently dropping a choice that ``choices_offered`` still reports as shown.
MAX_CHOICE_CHARS = 8000
# wait=false: question and options share one chat message (Discord: 2000 characters, 80 per button).
ASK_QUESTION_CHARS = 280
ASK_CHOICE_CHARS = 75
_ASK_POSTED = (
    "Not asked yet: the question goes out right under your final message of this turn. End the turn normally and "
    "do not repeat the question or its options in that message. The answer arrives later as a user message that "
    "quotes the question, or as a typed reply.")
_ASK_LISTED = (
    " Each question stays on the user's Needs you list until it is tapped or closed. As soon as one is settled any "
    "other way (a typed answer, your own decision) or no longer matters, call clarify with close=[its id].")
_ASK_BUTTONS = (
    " The buttons of each question stay live until one is tapped. When the user answers a question in words instead "
    "(typed or by voice), or it is settled or no longer matters, call clarify with only close=[its id], so that a late "
    "tap cannot answer it a second time.")
_ASK_LETTERED = (
    " The user sees the options lettered A, B, C, D in your order and may answer with the letter alone, in either case: ")
_ASK_LETTERED_ONE = "\"b\", or a bare \"2\", is the second option."
_ASK_LETTERED_SEVERAL = "\"2b\" is question 2, second option, and \"1A 2C\" answers two questions."
# Applied to the first choice here (not per-surface) so every adapter renders it identically.
RECOMMENDED_LABEL = "(Recommended)"
_UNAVAILABLE = "Clarify tool is not available in this execution context."
_SHAPE = "Pass questions=[{question, choices?, multi_select?}]; a single question is a one-entry array."


def mark_recommended(choices: list[str]) -> list[str]:
    """Suffix the first choice (schema says best-first) with RECOMMENDED_LABEL; idempotent,
    and a lone choice is left untouched (nothing to prefer it over)."""
    first = str(choices[0]).strip() if choices else ""
    if len(choices) < 2 or first != strip_recommended(first):
        return choices
    return [f"{first} {RECOMMENDED_LABEL}"] + list(choices[1:])


def strip_recommended(text: str) -> str:
    """Remove the recommendation label so presentation never leaks into ``user_response``."""
    stripped = str(text).strip()
    if stripped.casefold().endswith(RECOMMENDED_LABEL.casefold()):
        return stripped[: -len(RECOMMENDED_LABEL)].strip()
    return stripped


def _clean_answer(raw, multi: bool):
    """Strip presentation (the label, multi-select JSON) from a locked answer: a multi-select
    answer is a list, a JSON array string, or one typed ("Other") answer."""
    if not multi:
        return strip_recommended(raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        raw = parsed if isinstance(parsed, list) else [raw]
    return [strip_recommended(item) for item in raw if str(item).strip()]


def _normalize_questions(questions) -> tuple:
    """Validate ``questions`` -> ``(normalized, error)``. Entries carry ``qid`` (stable wire id
    ``q<index>`` surfaces key answers by), ``question``, decorated ``choices``, bare
    ``choices_offered`` and ``multi_select``."""
    if not isinstance(questions, list) or not questions:
        return None, f"questions must be a non-empty array. {_SHAPE}"
    if len(questions) > MAX_QUESTIONS:
        return None, f"questions supports at most {MAX_QUESTIONS} items."
    normalized = []
    for index, item in enumerate(questions):
        if not isinstance(item, dict):
            return None, f"questions[{index}] must be an object. {_SHAPE}"
        text = str(item.get("question") or "").strip()
        # The UI numbers the questions, so drop the caller's own "1. ", "2) ", "(3) ", "Q1: ", "Question 1: ". Only this
        # question's position: any other number is content ("12. März: ...", "Q3: ...").
        text = re.sub(rf"^(?:\(?(?:Q(?:uestion)?\s*)?{index + 1}[.):]\s+)+", "", text, flags=re.IGNORECASE)
        if not text:
            return None, f"questions[{index}].question must be non-empty text."
        choices = item.get("choices")
        if choices is not None:
            if not isinstance(choices, list) or not all(isinstance(c, str) for c in choices):
                return None, f"questions[{index}].choices must be a list of strings."
            for pos, choice in enumerate(choices):
                if len(choice.strip()) > MAX_CHOICE_CHARS:
                    return None, (f"questions[{index}].choices[{pos}] is {len(choice.strip())} characters; the limit is "
                                  f"{MAX_CHOICE_CHARS}. Move detail into the question text and resend.")
            cleaned = [c.strip() for c in choices if c.strip()][:MAX_CHOICES]
            if choices and not cleaned:
                # A card with no options strands the turn: say so instead of silently asking open-ended.
                return None, (f"questions[{index}].choices has {len(choices)} entries but all are blank. "
                              "Send real labels, or omit choices to ask open-ended.")
            choices = cleaned or None
        normalized.append({
            "qid": f"q{index}", "question": text,
            "choices": mark_recommended(list(choices)) if choices else None,
            "choices_offered": list(choices) if choices else None,
            "multi_select": bool(item.get("multi_select")) and bool(choices),
            "blocking": item.get("blocking") is True})
    return normalized, None


def _response_status(qid: str, answers: dict, multi: bool) -> tuple:
    raw = answers.get(qid)
    cleaned = _clean_answer(raw, multi) if raw not in (None, "") else None
    if cleaned:
        return "answered", cleaned
    return ("skipped" if qid in answers else "unanswered"), None


def _result(normalized: list[dict], reply: dict, shown: list[dict] | None = None) -> str:
    """Result JSON from a callback reply ``{"answers": {qid: raw | None}, "outcome", "notice"?}``:
    every response carries ``status`` and ``user_response`` (null unless answered); ``outcome``
    says how the wait ended and ``notice`` (surface-supplied) says why. A picked display-copy
    choice (from ``shown``) maps back to the raw choice by position."""
    answers = reply.get("answers") or {}
    responses = []
    for entry, seen in zip(normalized, shown or normalized):
        status, value = _response_status(entry["qid"], answers, entry["multi_select"])
        back = dict(zip(seen["choices_offered"] or [], entry["choices_offered"] or []))
        if back and value:
            value = [back.get(v, v) for v in value] if isinstance(value, list) else back.get(value, value)
        responses.append({"question": entry["question"], "choices_offered": entry["choices_offered"],
                          "status": status, "user_response": value})
    result: dict[str, object] = {"responses": responses, "outcome": reply["outcome"]}
    if reply.get("notice"):
        result["notice"] = str(reply["notice"])
    return json.dumps(result, ensure_ascii=False)


def _build_asks(questions: list[dict], normalized: list[dict], prose: Callable) -> tuple:
    """Validate the wait=false form -> ``(asks, error)``. ``irreversible`` has no default: a mis-tap
    is easy, so the agent has to say for every question whether one would matter."""
    asks = []
    for index, (item, entry) in enumerate(zip(questions, normalized)):
        choices = entry["choices_offered"] or []
        where = f"questions[{index}]"
        if not 2 <= len(choices) == len(item["choices"]) or entry["multi_select"]:
            return None, f"{where}: wait=false needs 2 to {MAX_CHOICES} non-blank choices and no multi_select."
        if not isinstance(item.get("irreversible"), bool):
            return None, (f"{where}.irreversible is required with wait=false: true if an answer spends money or "
                          "starts something that cannot be undone, else false.")
        if len(entry["question"]) > ASK_QUESTION_CHARS or max(map(len, choices)) > ASK_CHOICE_CHARS:
            return None, (f"{where}: wait=false allows {ASK_QUESTION_CHARS} characters for the question and "
                          f"{ASK_CHOICE_CHARS} per choice. Put the detail in your message.")
        why = " ".join(str(item.get("why") or "").split())
        if len(why) > ASK_QUESTION_CHARS:
            return None, f"{where}.why allows {ASK_QUESTION_CHARS} characters."
        asks.append({"question": entry["question"], "choices": choices, "irreversible": item["irreversible"],
                     "blocking": entry["blocking"], **({"why": prose([why])[0]} if why else {}),
                     "prefix": f"{index + 1}. " if len(questions) > 1 else ""})
    return asks, None


def _is_web_address(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


def _list_fields(questions: list[dict], prose: Callable) -> tuple:
    """What the "Needs you" list shows beside each question -> ``(fields, error)``. ``blocks`` may be missing:
    a conversation keeps the schema it started with, which has no such field if the list was off then."""
    fields = []
    for index, item in enumerate(questions):
        blocks, link = str(item.get("blocks") or "").strip(), str(item.get("link") or "").strip()
        if len(blocks) > ASK_QUESTION_CHARS:
            return None, f"questions[{index}].blocks allows {ASK_QUESTION_CHARS} characters."
        if link and not _is_web_address(link):
            return None, f"questions[{index}].link must be an http(s) address the user can open."
        fields.append({"ref": uuid.uuid4().hex[:8], "blocks": prose([blocks])[0] if blocks else None, "link": link or None,
                       "hands_on": bool(item.get("hands_on"))})
    return fields, None


def _close(refs, questions, close_callback: Optional[Callable]) -> str:
    if questions:
        return tool_error("Send close on its own, without questions.")
    if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
        return tool_error("close must be a list of question ids.")
    result = close_callback(refs) if close_callback is not None else None
    return tool_error("This chat has nothing to close: the list of open questions is switched off.") if result is None else json.dumps(
        result, ensure_ascii=False)


def clarify_tool(questions, callback: Optional[Callable] = None, wait: bool = True,
                 ask_callback: Optional[Callable] = None, headless_callback: Optional[Callable] = None,
                 close: Optional[list] = None, close_callback: Optional[Callable] = None) -> str:
    """Ask 1-5 questions in one call. ``callback(questions) -> {"answers", "outcome", "notice"?}``
    is platform injected (cli.py / gateway / tui_gateway) and receives the normalized list.
    ``wait=False`` goes to ``ask_callback(asks) -> bool`` where the surface has one (messaging
    gateway) and returns before anyone answers; elsewhere it asks and waits as usual.
    ``headless_callback() -> reply | None`` answers either form at once while nobody can be asked.
    ``close`` settles posted questions through ``close_callback(refs) -> result | None``."""
    if close is not None:
        return _close(close, questions, close_callback)
    normalized, error = _normalize_questions(questions)
    if error:
        return tool_error(error)
    posting = not wait and ask_callback is not None
    from agent.redact import redact_approval_display

    def prose(texts):
        if not texts:
            return texts
        out: list[str] = []
        for text in (redact_approval_display(t, prose=True) for t in texts):
            label, n = text, 1
            while label in out:  # choices that redact alike (two `***` secrets) stay distinct, so a pick maps back to its own raw
                n += 1
                label = f"{text} ({n})"
            out.append(label)
        return out
    # Every surface renders the prose display copy of the question and choices; the result echoes the raw text.
    shown = []
    for q in normalized:
        offered = prose(q["choices_offered"])
        shown.append({**q, "question": prose([q["question"]])[0], "choices_offered": offered,
                      "choices": mark_recommended(list(offered)) if offered else None})
    if posting:
        asks, error = _build_asks(questions, shown, prose)
        if error:
            return tool_error(error)
        listed = bool(ask_store.owner_lane())
        if listed:
            fields, error = _list_fields(questions, prose)
            if error:
                return tool_error(error)
            asks = [{**ask, **extra} for ask, extra in zip(asks, fields)]
        elif close_callback is not None and close_callback([]) is not None:  # only where buttons can go stale
            asks = [{**ask, "ref": uuid.uuid4().hex[:8]} for ask in asks]
    if headless_callback is not None and (reply := headless_callback()) is not None:
        return _result(normalized, reply)  # nobody is asked, so the human-input hooks below stay silent
    if callback is None and not posting:
        return tool_error(_UNAVAILABLE)
    if posting:
        if not ask_callback(asks):
            return tool_error("There is no chat to post the question to.")
        notice = _ASK_POSTED + _ASK_LETTERED + (_ASK_LETTERED_SEVERAL if len(asks) > 1 else _ASK_LETTERED_ONE)
        ids = [ask.get("ref") for ask in asks]
        if any(ids):
            return json.dumps({"outcome": "posted", "ids": ids, "notice": notice + (_ASK_LISTED if listed else _ASK_BUTTONS)})
        return json.dumps({"outcome": "posted", "notice": notice})
    # Observers see the questions only; the answers stay in the tool result.
    asked = tuple(ClarifyQuestion(str(q["qid"]), str(q["question"]), tuple(q["choices_offered"] or ()), bool(q["multi_select"]))
                  for q in shown)
    with human_input_request("clarify", prompt="\n".join(str(q["question"]) for q in shown), questions=asked) as human:
        try:
            reply = callback(shown)
            human.outcome = str(reply.get("outcome") or "")
            return _result(normalized, reply, shown)
        except Exception as exc:
            human.outcome = "error"
            return tool_error(f"Failed to get user input: {exc}")


def check_clarify_requirements() -> bool:
    """Clarify tool has no external requirements -- always available."""
    return True


CLARIFY_SCHEMA = {
    "name": "clarify",
    "description": (
        "Ask the user one or more questions when you need a decision or feedback. In a chat "
        "(Discord, Telegram, ...) end your turn with wait=false when the "
        "work can stop there: the call returns at once, the options appear "
        "under your final message (as buttons where the chat has them), and the answer arrives later "
        "as a user message, even hours later. The default waits for the "
        "answer. Pass every question "
        "in `questions` — a single question is a "
        "one-entry array, and several INDEPENDENT questions belong in ONE "
        "call (one form beats a chain of clarify calls; if one answer would "
        "change another question, ask separately). The UI numbers the "
        "questions and letters the choices (A, B, C, D): never start one "
        "with its number or letter. Per question: "
        "single-select (put your recommended "
        "option FIRST, the UI marks it '(Recommended)' and auto-appends an "
        "'Other' free-text row), multi-select (multi_select=true), or "
        "open-ended (omit choices). Options go ONLY in `choices`, never "
        "enumerated inside the question text (choices render as pickable "
        "rows; options written into the question are dead prose the user "
        "can't click). Result: {responses: [...], outcome} in question order. "
        "Each response has status answered, skipped or unanswered "
        "(user_response is null unless answered); outcome is submitted, "
        "cancelled, timed_out or undelivered, with a notice saying why "
        "when the wait ended without a submit. Prefer deciding "
        "low-stakes questions yourself; don't use this for dangerous-command "
        "confirmation (the terminal tool handles that)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_QUESTIONS,
                "description": (
                    "The question(s). Each: question text (options excluded), "
                    "optional choices (recommended first; omit for free-text), "
                    "optional multi_select. Responses come back in question "
                    "order with the question text echoed."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "question": {"type": "string"},
                        "choices": {
                            "type": "array",
                            "items": {"type": "string"},  # no maxLength: llama.cpp's grammar converter rejects >=2000 (#131278); the limit is enforced above
                            "maxItems": MAX_CHOICES,
                        },
                        "multi_select": {"type": "boolean"},
                        "irreversible": {
                            "type": "boolean",
                            "description": (
                                "Required with wait=false. true if any answer "
                                "spends money or starts something that cannot "
                                "be undone: a tap must then be confirmed."
                            ),
                        },
                        "why": {
                            "type": "string",
                            "description": (
                                "wait=false: one line, why the first choice is "
                                "the recommended one. Shown as \"Rec: A. <why>\"."
                            ),
                        },
                        "blocking": {
                            "type": "boolean",
                            "description": (
                                "Optional. true if work is stopped until the "
                                "user answers: he may be texted, then "
                                "called, while he is away."
                            ),
                        },
                    },
                    "required": ["question"],
                },
            },
            "wait": {
                "type": "boolean",
                "description": (
                    "false: post the question under your final message and "
                    f"return at once (2-{MAX_CHOICES} choices each, question up to "
                    f"{ASK_QUESTION_CHARS} characters, choice up to {ASK_CHOICE_CHARS}). Default true."
                ),
            },
        },
        "required": ["questions"],
    },
}


def _listed_schema() -> dict:
    """The extra parameters while the "Needs you" list is on; ``{}`` leaves the stock schema untouched."""
    if not ask_store.owner_lane():
        return {}
    parameters: Any = copy.deepcopy(CLARIFY_SCHEMA["parameters"])
    parameters["properties"]["questions"]["items"]["properties"].update({
        "blocks": {"type": "string", "description": (
            "Required with wait=false. What waits on the answer, in one plain sentence; say so if nothing does.")},
        "link": {"type": "string", "description": (
            "wait=false: http(s) address of a picture or page showing the thing to decide.")},
        "hands_on": {"type": "boolean", "description": (
            "wait=false: true when you ask the user to do something by hand; use the choices Done and Not today.")}})
    parameters["properties"]["close"] = {
        "type": "array", "items": {"type": "string"},
        "description": (
            "On its own, without questions: ids of wait=false questions of this chat that are settled or dropped. "
            "[] only lists the ones still open.")}
    parameters["required"] = []
    return {"parameters": parameters}


# --- Registry ---
from tools.registry import registry, tool_error

registry.register(
    name="clarify",
    toolset="clarify",
    schema=CLARIFY_SCHEMA,
    handler=lambda args, **kw: clarify_tool(args.get("questions"), callback=kw.get("callback")),
    check_fn=check_clarify_requirements,
    emoji="❓",
    self_checked_args=("questions",),
    compat_args=("close",),  # the result of a wait=false question with buttons names it; in the schema only with the list
    dynamic_schema_overrides=_listed_schema,
)
