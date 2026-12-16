#!/usr/bin/env python3
"""``session_model``: the agent reads or changes ITS OWN gateway session's model, reasoning
effort and speed tier when the user asks for it in chat ("switch yourself to neon, high effort",
"priority speed").

The change goes through the user's own ``/model``, ``/reasoning`` and ``/fast`` handlers, unchanged:
the tool resolves the target with the same resolver (so an unknown name gets the exact ``/model``
refusal now) and gates the speed tier on the route it will run on, then queues
``/model <target> --session``, ``/reasoning <level>`` and ``/fast <tier>`` (session-scoped; never
``--global``) to run at this session's next turn boundary, after the current reply is delivered.
Every part is validated before anything is queued, so a refused part queues nothing. The running turn never changes model;
the handlers post their usual confirmation lines to the chat when they run.

Gateway sessions only: cron jobs, kanban workers and delegate children have their own model
routing and are refused.
"""

import concurrent.futures
import json
import os
import re
import sys

from tools.registry import registry, tool_error

# Consent: every change needs the user's own words in THIS turn's message, not negated. The words
# for each effort level (skill reasoning-effort-controls: xhigh/max only on request).
_EFFORT_WORDS = {
    # "fast mode off" / "turn off fast" switch the speed tier, not reasoning.
    "minimal": r"minimal|min|none|(?<!fast )(?<!mode )off(?!\s+fast)|no reasoning", "low": r"low", "medium": r"medium|med|mid",
    # "extra high" / "x high" name xhigh, so their second word is not consent to plain high.
    "high": r"(?<!extra )(?<!\bx )high", "xhigh": r"x[- ]?high|extra[- ]?high", "max": r"max(?:imum)?",
    "ultra": r"ultra(?![-\s]*fast)",  # "ultra fast" names the speed tier, not the effort
}
# A negation shortly before the word in the same clause ("do not use max", "no opus") withdraws it.
# Contractions take either apostrophe (smart keyboards send U+2019): don't, don’t, won’t, dont.
_NEGATION = re.compile(
    r"\b(?:no|(?<!whether or )not|never|\w*n['\u2019]t|dont|do not|without|avoid|instead of|stop)\b"
    r"[^.!?;,]{0,24}$", re.I)
# A denial of the speed word itself, right after it ("fast mode is not wanted", "fast isn't
# needed") withdraws it too. Only the tier's own predicate counts: "fast and do not change the
# model" and "fast or auto, whether or not ..." deny something else.
_NEGATION_AFTER = re.compile(
    r"^\s*(?:(?:mode|speed|tier)\s+)?(?:(?:is|are|was|would|will|should|be)\s+)?"
    r"(?:no|not|never|\w*n['\u2019]t|dont|nope)\b", re.I)
# gateway/run_inbound.py _expand_inbound_context_references (agent/context_references.py) appends
# the expanded @file/@url text after these markers: file content, never the sender's words.
_EXPANSION_MARKERS = ("\n\n--- Context Warnings ---\n", "\n\n--- Attached Context ---\n")
_BACKFILL_MARKER = "\n\n[New message]\n"
_LOOP_WAIT_S = 15.0

# Speed: the tool's argument words -> the /fast argument queued (cold is not offered here).
_SPEED_ALIASES = {
    "fast": "fast", "priority": "fast", "on": "fast",
    "ultrafast": "ultrafast", "ultra fast": "ultrafast", "ultra-fast": "ultrafast",
    "normal": "normal", "standard": "normal", "default": "normal", "off": "normal",
    "auto": "auto",
}
# The user's words for each tier. "ultra fast" is not consent to plain fast, and "turn fast mode
# off" / "disable fast" name normal, never fast.
_OFF_FAST = r"(?:(?:turn|switch)(?:ing)?\s+off|disable)\s+(?:ultra[- ]?)?fast"
_SPEED_WORDS = {
    # "turn off ultra fast" / "ultra fast off" name normal, never ultrafast.
    "ultrafast": r"(?<!off )(?<!disable )ultra[- ]?fast(?!\s+(?:mode\s+)?off)",
    "fast": r"(?<!ultra )(?<!ultra-)(?<!off )(?<!disable )fast(?!\s+(?:mode\s+)?off)|priority",
    # "turn off" alone names no speed ("turn off reasoning"): the off has to be fast's.
    "normal": (r"normal|standard|regular|(?:turn|switch)(?:ing)?\s+(?:ultra[- ]?)?fast(?:\s+mode)?\s+off"
               rf"|{_OFF_FAST}"),
    "auto": r"auto",
}


def _runner():
    ref = getattr(sys.modules.get("gateway.run"), "_gateway_runner_ref", None)
    return ref() if callable(ref) else None


def _refusal() -> str | None:
    """Why this call is not a gateway chat session's own request, or None."""
    from gateway.session_context import get_session_env
    try:
        from agent.delegation_context import is_delegated_child_context
        if is_delegated_child_context():
            return "session_model is not available to delegate children: they run on the route the parent gave them."
    except Exception:
        pass
    if get_session_env("HERMES_CRON_SESSION", "") == "1":
        return "session_model is not available to cron jobs: a job's model is set on the job (cronjob model field)."
    if os.environ.get("HERMES_KANBAN_TASK"):
        return "session_model is not available to kanban workers: the card's model routing decides the worker's model."
    if _runner() is None:
        return "session_model works only in a gateway chat session; in the CLI use /model and /reasoning."
    return None


def _current_user_text(runner, session_key: str) -> str:
    """Text the sender wrote in the message that opened the running turn ('' when unknown, and
    '' for a self-injected turn: a goal continuation, loop, heartbeat or wake is no person's words).

    The persisted override is the sender's own text whenever the gateway wrapped the API copy
    (observed group chatter, recovery notes); the turn row is the API copy, read only without one."""
    agent = (getattr(runner, "_running_agents", None) or {}).get(session_key)
    row = getattr(agent, "_turn_user_row", None)
    if isinstance(row, dict) and row.get("display_kind") == _INTERNAL_TURN_KIND:
        return ""
    content = getattr(agent, "_persist_user_message_override", None)
    if content is None:
        content = row.get("content") if isinstance(row, dict) else None
    if isinstance(content, list):
        content = " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return _senders_words(str(content or ""))


# gateway.response_filters.INTERNAL_NOTIFICATION_DISPLAY_KIND: the user row of a self-injected turn.
_INTERNAL_TURN_KIND = "internal_notification"
# gateway.run_busy.PERSON_STEERS_ATTR: a person's messages the gateway steered into the running turn.
_PERSON_STEERS_ATTR = "_gateway_person_steers"


def _opener_steers(agent, turn, user_id: str) -> tuple[list, bool]:
    """``(steers, trust_opener)``: the opener's messages the gateway steered into *turn* (the
    out-of-band user messages), oldest first, as ``(text, plain)``; and whether the opening message
    still counts. Only the gateway's steer path records them, from the platform event, so tool
    output or a page that imitates the steer marker never counts (t_8a0c19d5). A steer counts only
    when ``user_id`` (the opener, whose slash-command access the queued change runs under) sent it
    during *turn* (the turn id, never the row object). A turn whose steers could not be recorded or
    attributed is void: no consent stands. When the cap evicted some of the opener's steers, the
    opening message no longer counts (an evicted steer may have withdrawn it)."""
    state = vars(agent).get(_PERSON_STEERS_ATTR) if agent is not None and hasattr(agent, "__dict__") else None
    if not (turn and isinstance(state, dict) and state.get("turn") == turn):
        return [], True
    if state.get("void"):
        raise _Void("a message steered into this turn could not be read or attributed")
    if not user_id:
        return [], True
    steers = list((state.get("steers") or {}).get(str(user_id)) or ())
    return steers, str(user_id) not in (state.get("evicted") or ())


class _Void(Exception):
    pass


def _consent_refusal(model: str, effort: str, speed: str, opener: str, steers: list,
                     trust_opener: bool = True) -> str | None:
    """The refusal when the opener's words this turn do not ask for every setting requested; None
    when they do. The opening message decides by its own matcher; then each steer, oldest first,
    that touches the setting decides over it: it GRANTS only as an explicit request (an imperative
    to the setting, or the bare slash command, in a plain text message), and otherwise DENIES (a
    question, an observation, a negation, a withdrawal, media, or text it cannot read). Run when the
    tool is called and again before each queued change applies."""
    for setting, value in (("model", model), ("effort", effort), ("speed", speed)):
        if not value:
            continue
        refusal = _opener_refusal(setting, value, opener) if trust_opener else _not_asked(setting, value)
        for text, plain in steers:
            verdict = _steer_verdict(setting, value, text, plain)
            if verdict is not None:
                refusal = None if verdict else _not_asked(setting, value)
        if refusal:
            return refusal
    return None


def _not_asked(setting: str, value: str) -> str:
    if setting == "model":
        return (f"'{value}' is not named in the user's message this turn; switch only to a model the user "
                "asked for, or ask the user.")
    shown = _effort_level(value) if setting == "effort" else (_speed_tier(value) or value)
    return f"{setting} '{shown}' is set only when the user asks for it in this message; ask the user."


def _opener_refusal(setting: str, value: str, opener: str) -> str | None:
    """The opening message's matcher, unchanged by steers."""
    if setting == "model":
        return None if user_asked_for(_model_words(value), opener) else _not_asked(setting, value)
    return (normalize_effort if setting == "effort" else normalize_speed)(value, opener)[1]


# A steer that says any of these touches every setting: it withdraws, never grants.
_WITHDRAWAL = re.compile(r"\b(?:no|nope|not|never|\w*n['\u2019]t|dont|do not|keep|cancel|stop|never ?mind|wait|"
                         r"hold|undo|revert|forget|leave|instead of|without|avoid)\b", re.I)
# An explicit request is a whole clause: fillers, an imperative verb, an optional object and
# preposition, the value, optional setting nouns and closers, and nothing else.
_FILLERS = r"(?:(?:please|pls|ok(?:ay)?|yes|yeah|yep|sure|actually|now|alright|right)[\s,]+)*"
_VERB = r"(?:switch|use|set|change|go|turn|move)"
_OBJECT = (r"(?:(?:it|yourself|us|this|this session|this chat|the session|the chat|your)\s+)?"
           r"(?:(?:model|speed|tier|effort|reasoning|mode)\s+)?(?:(?:back\s+|over\s+)?(?:to|on|into|onto|with)\s+)?"
           r"(?:the\s+|a\s+)?")
_CLOSER = (r"(?:\s+(?:speed|mode|tier|effort|reasoning|thinking|model))*"
           r"(?:\s+(?:now|please|instead|then|again|for now|for this|for this (?:turn|session|chat)))*\s*")
_TIER_WORDS = {"fast": r"fast|priority", "ultrafast": r"ultra[- ]?fast", "normal": r"normal|standard|regular",
               "auto": r"auto"}
_FAST_OFF = (r"(?:turn|switch)\s+(?:(?:ultra[- ]?)?fast(?:\s+mode)?\s+off|off\s+(?:the\s+)?(?:ultra[- ]?)?fast"
             r"(?:\s+mode)?)|disable\s+(?:the\s+)?(?:ultra[- ]?)?fast(?:\s+mode)?")
_SLASH = {"model": ("/model",), "effort": ("/reasoning", "/effort"), "speed": ("/fast",)}
_SETTING_NOUN = {"effort": r"effort|reasoning|thinking|think", "speed": r"speed|tier|fast|priority"}


def _steer_verdict(setting: str, value: str, text, plain: bool) -> bool | None:
    """True: the steer explicitly asks for *value*. False: it touches the setting (or withdraws, or
    cannot be read) without asking for it. None: it says nothing about the setting."""
    if not isinstance(text, str) or _has_quoted_context(text):
        return False  # unreadable, or holds a reply quote / backfill / attachment text: deny
    if _WITHDRAWAL.search(text):
        return False
    if not _touches(setting, value, text):
        return None
    if not plain or "?" in text:
        return False
    text = re.sub(r"\s+", " ", text).strip()
    for cmd in _SLASH[setting]:  # the bare slash form, as the user would type it
        if text.lower().startswith(cmd + " "):
            return re.fullmatch(_value_words(setting, value), text[len(cmd):].strip(), re.I) is not None
    # One sentence must be the whole request: "go fast and break things" or "switch to opus, high
    # effort" is not one, so it denies (ask again) rather than guess which part was meant.
    return any(_is_request(setting, value, clause.strip()) for clause in re.split(r"[!;\n]+|\.(?=\s|$)", text))


def _value_words(setting: str, value: str) -> str:
    if setting == "model":
        return _model_words(value)
    if setting == "speed":
        return _TIER_WORDS.get(_speed_tier(value) or "", r"(?!)")
    level = _effort_level(value)
    return _EFFORT_WORDS.get(level, re.escape(level)) if level else r"(?!)"


def _is_request(setting: str, value: str, clause: str) -> bool:
    if setting == "speed" and _speed_tier(value) == "normal":
        if re.fullmatch(rf"{_FILLERS}(?:{_FAST_OFF}){_CLOSER}", clause, re.I):
            return True
    if not re.fullmatch(rf"{_FILLERS}{_VERB}\s+{_OBJECT}(?:{_value_words(setting, value)}){_CLOSER}", clause, re.I):
        return False
    # "set it to high" names no setting: effort must be said as effort.
    return setting != "effort" or re.search(rf"\b(?:{_SETTING_NOUN['effort']})\b", clause, re.I) is not None


def _has_quoted_context(text: str) -> bool:
    return (_BACKFILL_MARKER.strip() in text or any(m.strip() in text for m in _EXPANSION_MARKERS)
            or _REPLY_QUOTE.match(text) is not None)


def _touches(setting: str, value: str, text: str) -> bool:
    if setting == "model":
        return _mentions_a_model(_model_words(value), text)
    words = _EFFORT_WORDS if setting == "effort" else _SPEED_WORDS
    return (any(_mentions(w, text) for w in words.values())
            or re.search(rf"\b(?:{_SETTING_NOUN[setting]})\b", text, re.I) is not None)


def _mentions(words: str, text: str) -> bool:
    return re.search(rf"(?<![\w.-])(?:{words})(?![\w-]|\.\w)", text or "", re.I) is not None


def _mentions_a_model(words: str, text: str) -> bool:
    """*text* names the requested model (*words*), a model family (opus, gpt-5.5, ...), a configured
    alias or slot (neon, sol, ...) or says "model". A failed alias/slot lookup raises: the caller
    then refuses (a steer it cannot classify is no consent)."""
    from hermes_cli.model_registry import slot_view
    from hermes_cli.model_switch import MODEL_ALIASES, _load_direct_aliases
    names = set(MODEL_ALIASES) | set(_load_direct_aliases()[0]) | set(slot_view())
    names = sorted((n for n in names if isinstance(n, str) and len(n) >= 2 and n != "step"),
                   key=len, reverse=True)  # "next step" names no model
    families = "|".join(re.escape(k) for k in names)
    return _mentions(words, text) or re.search(rf"\b(?:{families})(?=[\d.-]|\b)|\bmodels?\b",
                                               text or "", re.I) is not None


def _senders_words(content: str) -> str:
    """*content* without a reply quote, Discord history backfill, or expanded @file/@url text."""
    text = _strip_reply_quote(content)
    # Discord history backfill (_prefix_inbound_sender_context) is other people's words, joined
    # before the trigger message as '<backfill>\n\n[New message]\n<text>'.
    marker = text.rfind(_BACKFILL_MARKER)
    if marker >= 0:
        text = text[marker + len(_BACKFILL_MARKER):]
    cut = min((i for i in (text.find(m) for m in _EXPANSION_MARKERS) if i >= 0), default=len(text))
    return text[:cut]


# gateway/run_inbound.py _prepend_inbound_reply_context: '[Replying to<who>: "<quoted>"]\n\n<text>',
# outermost but for a timestamp / Discord note. The quote is someone else's words, never consent.
_REPLY_QUOTE = re.compile(r"\s*(?:\[[^\]\n]*\]\s*)*\[Replying to[^\n:]*: \"")


def _strip_reply_quote(text: str) -> str:
    """The sender's text without a leading reply quote. The quote may itself hold '"]\\n\\n', so
    cut at the LAST one: an ambiguous split drops sender words (refuses), never keeps quoted ones."""
    if not _REPLY_QUOTE.match(text):
        return text
    end = text.rfind('"]\n\n')
    return text[end + 4:] if end >= 0 else ""


def user_asked_for(words: str, user_text: str, *, denial_after: bool = False) -> bool:
    """True when ``user_text`` names one of ``words`` (a regex alternation) without a negation
    right before it (and, with ``denial_after``, none right after it in the same clause)."""
    # A dot inside a name is part of it ("gpt-4.1" does not name "gpt-4"); a full stop is not.
    for m in re.finditer(rf"(?<![\w.-])(?:{words})(?![\w-]|\.\w)", user_text or "", re.I):
        if _NEGATION.search(user_text[max(0, m.start() - 40):m.start()]):
            continue
        if denial_after and _NEGATION_AFTER.search(user_text[m.end():m.end() + 40]):
            continue
        return True
    return False


def _is_provider_prefix(left: str) -> bool:
    """True when ``left`` is an explicit provider id, by the same test /model's inline
    ``provider:model`` parser uses (hermes_cli.model_switch._parse_inline_provider_model)."""
    try:
        from hermes_cli.model_switch import _inline_provider_matches_exact_id, resolve_provider_full
        pdef = resolve_provider_full(left)
        return pdef is not None and _inline_provider_matches_exact_id(left, pdef.id)
    except Exception:
        return False


def _model_words(model: str) -> str:
    """The names in a /model argument that say WHICH model: the target as written and its model
    part with only the qualifiers stripped (a ``provider:`` prefix that is a real provider id, a
    ``vendor/`` namespace). A variant suffix stays on the model (``glm-5.2:free``, never ``free``),
    and a provider (prefix or ``--provider`` slug) alone is not consent: "sonnet on anthropic"
    does not name opus."""
    tokens = (model or "").split()
    targets = [tok for i, tok in enumerate(tokens)
               if not tok.startswith("--") and (i == 0 or not tokens[i - 1].startswith("--"))]
    parts = set()
    for name in targets[:1]:
        parts.add(name)
        left, colon, right = name.partition(":")
        if colon and right and "/" not in left and _is_provider_prefix(left):
            name = right
            parts.add(name)
        base, colon, variant = name.partition(":")
        if "/" in base:
            parts.add(base.rsplit("/", 1)[1] + colon + variant)
    parts = {p for p in parts if len(p) >= 2}
    return "|".join(re.escape(p) for p in sorted(parts, key=len, reverse=True)) or r"(?!)"


def normalize_effort(effort: str, user_text: str) -> tuple[str | None, str | None]:
    """``(level, None)`` to pass to ``/reasoning``, or ``(None, refusal)``. ``none`` maps to
    ``minimal``; the level must be named (not negated) in this turn's user message."""
    level = _effort_level(effort)
    if level is None:
        from agent.i18n import t
        return None, t("gateway.reasoning.unknown_arg", arg=effort)
    if not user_asked_for(_EFFORT_WORDS.get(level, re.escape(level)), user_text):
        return None, (f"effort '{level}' is set only when the user asks for it in this message; "
                      "ask the user.")
    return level, None


def _speed_tier(speed: str) -> str | None:
    return _SPEED_ALIASES.get(re.sub(r"[\s_]+", " ", (speed or "").strip().lower()))


def _effort_level(effort: str) -> str | None:
    """The /reasoning level *effort* names (``none`` maps to ``minimal``), or None."""
    from hermes_constants import REASONING_EFFORT_SYNONYMS, parse_reasoning_effort

    raw = (effort or "").strip().lower()
    if raw in {"none", "off", "disabled", "false"}:
        raw = "minimal"
    raw = REASONING_EFFORT_SYNONYMS.get(raw, raw)
    parsed = parse_reasoning_effort(raw)
    if parsed is None or parsed.get("enabled") is False:
        return None
    return parsed["effort"]


def normalize_speed(speed: str, user_text: str) -> tuple[str | None, str | None]:
    """``(tier, None)`` to pass to ``/fast``, or ``(None, refusal)``. The tier must be named (not
    negated) in this turn's user message, and no other tier may be: a message naming two tiers is
    ambiguous and is refused rather than guessed (never a silent downgrade)."""
    raw = re.sub(r"[\s_]+", " ", (speed or "").strip().lower())
    tier = _SPEED_ALIASES.get(raw)
    if tier is None:
        return None, (f"speed '{speed}' is not offered; use fast (priority), ultrafast (ultra fast), "
                      "normal or auto.")
    text = re.sub(r"\s+", " ", user_text or "")  # "ultra  fast" is ultra fast, never plain fast
    named = {name for name, words in _SPEED_WORDS.items() if user_asked_for(words, text, denial_after=True)}
    if tier not in named:
        return None, (f"speed '{tier}' is set only when the user asks for it in this message; "
                      "ask the user.")
    if len(named) > 1:
        return None, (f"the user's message names more than one speed ({', '.join(sorted(named))}); "
                      "ask which one.")
    return tier, None


def _run_coro(runner, factory):
    """Await ``factory()`` on the gateway loop from this tool thread (or run it here when no loop
    is running) and return its result."""
    import asyncio

    loop = getattr(runner, "_gateway_loop", None)
    if loop is None or not loop.is_running():
        return asyncio.run(factory())
    fut = asyncio.run_coroutine_threadsafe(factory(), loop)
    try:
        return fut.result(timeout=_LOOP_WAIT_S)
    except concurrent.futures.TimeoutError:
        fut.cancel()
        raise


def _call_on_loop(runner, fn):
    """Run sync ``fn`` on the gateway loop (in this thread's context) and return its result.
    On a timeout ``fn`` is cancelled if it has not started, so a refused call never queues late."""
    loop = getattr(runner, "_gateway_loop", None)
    if loop is None or not loop.is_running():
        return fn()
    fut: concurrent.futures.Future = concurrent.futures.Future()

    def _run():
        if not fut.set_running_or_notify_cancel():
            return  # the caller already gave up
        try:
            fut.set_result(fn())
        except BaseException as exc:  # noqa: BLE001 - surfaced to the caller below
            fut.set_exception(exc)

    loop.call_soon_threadsafe(_run)  # runs in a copy of this thread's context (session vars)
    try:
        return fut.result(timeout=_LOOP_WAIT_S)
    except concurrent.futures.TimeoutError:
        fut.cancel()
        raise


def session_model_tool(action: str, model: str = "", effort: str = "", speed: str = "") -> str:
    refusal = _refusal()
    if refusal:
        return tool_error(refusal)
    from gateway.session_context import get_session_env
    session_key = get_session_env("HERMES_SESSION_KEY", "")
    if not session_key:
        return tool_error("No gateway session is bound to this turn.")
    runner = _runner()
    action = (action or "").strip().lower()
    if action == "get":
        return json.dumps({"success": True, **runner._agent_route_status(session_key)}, ensure_ascii=False)
    if action != "set":
        return tool_error("action must be 'get' or 'set'.")
    model, effort, speed = (model or "").strip(), (effort or "").strip(), (speed or "").strip()
    if not model and not effort and not speed:
        return tool_error("set needs a model, an effort, a speed, or any of them.")
    model_result = None
    user_id = get_session_env("HERMES_SESSION_USER_ID", "")
    agent = (getattr(runner, "_running_agents", None) or {}).get(session_key)
    bound = getattr(agent, "_current_turn_id", None)  # the change belongs to this turn only
    turn = bound if getattr(agent, "_turn_user_row", None) is not None else None
    opener = _current_user_text(runner, session_key)

    def _consent() -> str | None:
        """Asked now, before queueing, and before each queued change applies. Any fault refuses."""
        try:
            current = (getattr(runner, "_running_agents", None) or {}).get(session_key)
            if getattr(agent, "_current_turn_id", None) != bound or (current is not None and current is not agent):
                return "the turn that asked for this change has ended; ask the user again."
            steers, trust_opener = _opener_steers(agent, turn, user_id)
            return _consent_refusal(model, effort, speed, opener, steers, trust_opener)
        except _Void as exc:
            return f"{exc}; ask the user."
        except Exception as exc:
            return f"the user's consent could not be checked ({type(exc).__name__}); ask the user."

    commands, out = [], {"success": True, "status": "queued",
                         "applies": "after this reply is delivered, before the next turn; this turn keeps its model"}
    if model:
        tokens = model.split()
        if "--global" in tokens or "--once" in tokens:
            return tool_error("session_model changes this session only; drop --global/--once.")
        if not (len(tokens) == 1 or (len(tokens) == 3 and tokens[1] == "--provider")):
            # Only the model the user named: another flag (--reasoning high, ...) is a change they did not ask for.
            return tool_error("model takes one model name, optionally with --provider <slug>; set effort and "
                              "speed with their own fields, only when the user asked for them.")
    if effort and _effort_level(effort) is None:
        return tool_error(normalize_effort(effort, "")[1])
    if speed and _speed_tier(speed) is None:
        return tool_error(normalize_speed(speed, "")[1])
    refused = _consent()
    if refused:
        return tool_error(refused)
    if model:
        result, error = runner._preview_agent_model_switch(session_key, model)
        if error is not None:
            return tool_error(error)
        model_result = result
        commands.append(f"/model {model} --session")
        out["model"] = {"requested": model, "provider": result.target_provider, "model": result.new_model}
        if getattr(result, "warning_message", None):
            out["model"]["warning"] = result.warning_message
    if effort:
        level = _effort_level(effort)
        commands.append(f"/reasoning {level}")
        out["effort"] = {"requested": effort, "level": level}
    if speed:
        tier = _speed_tier(speed)
        try:  # the route the tier will run on: the queued model's when one is, else the session's
            refused = _run_coro(runner, lambda: runner._preview_agent_speed_switch(
                session_key, tier, model_result=model_result))
        except Exception as exc:
            return tool_error(f"could not check the speed tier on this route: {type(exc).__name__}: {exc}")
        if refused:
            return tool_error(refused)
        commands.append(f"/fast {tier}")  # after /model: the handler gates on the new route
        out["speed"] = {"requested": speed, "tier": tier}
    try:  # asked again on the loop right before queueing, and before each command applies
        refused = _call_on_loop(runner, lambda: _consent() or runner._queue_agent_route_request(
            session_key, commands, user_id=user_id, recheck=_consent))
    except Exception as exc:
        return tool_error(f"could not queue the switch: {type(exc).__name__}: {exc}")
    if refused:
        return tool_error(refused)
    out["note"] = ("/model, /reasoning and /fast post their confirmation lines to the chat when they run; "
                   "call action=get on the next turn to read back what landed.")
    return json.dumps(out, ensure_ascii=False)


def check_session_model_requirements() -> bool:
    """Only a gateway process has a session to switch."""
    return _runner() is not None


SESSION_MODEL_SCHEMA = {
    "name": "session_model",
    "description": (
        "Read or change the model, reasoning effort and speed tier of THIS chat session, when the "
        "user asks for it ('switch to neon, high effort', 'go back to opus', 'medium reasoning', "
        "'priority speed', 'ultra fast'). 'set' takes effect after your current reply, through the "
        "same path as the user's /model, /reasoning and /fast, for this session only; your current "
        "turn keeps its model. Report the resolved provider/model/effort/speed from the result, or "
        "its refusal text verbatim; a refused part changes nothing. 'get' returns the effective "
        "route and where each part comes from. Effort xhigh/max/ultra and any speed only when the "
        "user asked for it in this message."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["get", "set"]},
            "model": {
                "type": "string",
                "description": "For set: anything /model accepts (alias like neon, opus, sol; a model id; "
                               "'provider:model'; or 'model --provider <slug>').",
            },
            "effort": {
                "type": "string",
                "description": "For set: anything /reasoning accepts (minimal, low, medium, high, xhigh, max). "
                               "'none' maps to minimal.",
            },
            "speed": {
                "type": "string",
                "description": "For set: fast (alias priority), ultrafast (alias 'ultra fast'), normal, or auto. "
                               "Refused when this session's route (or the model being switched to) "
                               "does not support the tier; never substitute another tier.",
            },
        },
        "required": ["action"],
    },
}


registry.register(
    name="session_model", toolset="session_model", schema=SESSION_MODEL_SCHEMA,
    handler=lambda args, **kw: session_model_tool(
        action=args.get("action", ""), model=args.get("model", ""), effort=args.get("effort", ""),
        speed=args.get("speed", "")),
    check_fn=check_session_model_requirements, emoji="🔀",
)
