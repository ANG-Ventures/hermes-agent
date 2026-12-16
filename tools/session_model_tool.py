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
    "minimal": r"minimal|min|none|(?<!fast )(?<!mode )off(?!\s+fast)|no reasoning",
    # "a high priority" / "low priority" rank a task; they name no effort.
    "low": r"low(?!\s+priority)", "medium": r"medium|med|mid",
    # "extra high" / "x high" name xhigh, so their second word is not consent to plain high.
    "high": r"(?<!extra )(?<!\bx )high(?!\s+priority)", "xhigh": r"x[- ]?high|extra[- ]?high", "max": r"max(?:imum)?",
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
# A model or effort word denied by a copula right after it ("Neon is not wanted", "High reasoning
# isn't needed"). A bare "not" is no denial there: "opus not sonnet" still asks for opus.
_COPULA_DENIAL_AFTER = re.compile(
    r"^\s*(?:(?:reasoning|effort|thinking|model|mode)\s+)?"
    r"(?:(?:is|are|was|were|would|will|should|shall|must|be)\s+(?:no|not|never)\b"
    r"|(?:is|are|was|were|would|will|should|must|does|do|did)n['\u2019]?t\b)", re.I)
# A model name is asked for only in a sentence with a request word, or one that opens with the name as a
# bare pick ("opus, high effort"). A mention ("what do you think of opus?", "opus is slow") is not.
_SWITCH_ASK = re.compile(r"(?:^|\s)/model\b|\b(?:switch|swap|change|move|go|use|try|run|put|set|pick|select|"
                         r"load|back|revert|return|want|prefer|give me|make it|let['\u2019]?s)\b", re.I)
_POLITE_ASK = re.compile(r"^\W*(?:please\s+)?(?:can|could|would|will)\s+you\b", re.I)
_BARE_PICK_LEAD = re.compile(r"^\W*(?:(?:ok(?:ay)?|now|then|please|and|yes|right)\W+)*$", re.I)
_DESCRIBES = re.compile(r"^\s*(?:is|was|are|were|has|had|does|did|seems|sounds|looks|feels|can|could|would|"
                        r"will|might)\b", re.I)
_SENTENCE_END = re.compile(r"[.!?](?=\s|$)|\n")
# /model's parser (hermes_cli.model_switch.parse_model_flags_detailed) reads a Unicode dash before a flag
# keyword as "--": normalise the same way, so "\u2014once" is refused like "--once".
_DASH_FLAG = re.compile(r"[\u2012\u2013\u2014\u2015](provider|reasoning|global|session|refresh|once|exact)")
# A typed disable of reasoning in the person's words: also with linking words ("reasoning should be
# disabled", "reasoning is off"); a negated form ("should not be disabled") does not match.
_DISABLED_WORDS = (r"minimal|min|none|(?<!fast )(?<!mode )off(?!\s+fast)|no reasoning"
                   r"|(?:--)?(?:reasoning|thinking)\s*[:=]?\s*"
                   r"(?:(?:is|be|been|should|must|to|get|gets|stay|stays|set|turned|switched)\s+){0,3}"
                   r"(?:false|disabled|off)"
                   r"|disabled?\s+(?:the\s+)?(?:reasoning|thinking)")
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
    # "a high priority" ranks a task; it names no speed.
    "fast": r"(?<!ultra )(?<!ultra-)(?<!off )(?<!disable )fast(?!\s+(?:mode\s+)?off)|(?<!high )(?<!low )(?<!top )priority",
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
    """The raw text the sender typed in the message that opened the running turn, '' when none.

    Read only from the ``(sender id, raw typed text)`` pair the gateway binds on the agent for exactly
    this run (gateway.run_busy.opener_consent), and only when that sender is this session's user. The
    formatted turn text (vision descriptions, transcripts, @file expansions, reply quotes, backfill,
    sender and triggering-note wrappers, merged batches) and the persisted override are never read."""
    from gateway.session_context import get_session_env
    agent = (getattr(runner, "_running_agents", None) or {}).get(session_key)
    consent = getattr(agent, "_gateway_opener_consent", None)
    if not (isinstance(consent, tuple) and len(consent) == 2 and all(isinstance(v, str) for v in consent)):
        return ""
    sender, text = consent
    return text if sender and sender == get_session_env("HERMES_SESSION_USER_ID", "") else ""


def _turn_texts(runner, session_key: str) -> list:
    """The opener's text, then the raw typed text of each mid-turn steer from the SAME sender
    delivered into this turn (gateway.run_busy.turn_steer_texts). Any error: the opener alone."""
    opener = _current_user_text(runner, session_key)
    try:
        from gateway.run_busy import turn_steer_texts
        from gateway.session_context import get_session_env
        agent = (getattr(runner, "_running_agents", None) or {}).get(session_key)
        return [opener, *turn_steer_texts(agent, get_session_env("HERMES_SESSION_USER_ID", ""))]
    except Exception:
        return [opener]


# Each setting's own nouns: a steer that names only the noun decides only when it declines the setting.
_SETTING_NOUNS = {"speed": r"speed|priority|fast mode", "effort": r"reasoning|effort|thinking", "model": r"model"}
_LEFT_ALONE = re.compile(r"^\s*(?:\w+\s+)?(?:alone|as[- ]is|unchanged|the same)\b", re.I)
_DO_NOT_CHANGE = re.compile(r"\b(?:don['\u2019]?t|do not|never|no need to)\s+(?:change|touch|alter|adjust|switch|set)"
                            r"(?:\s+(?:the|your|my))?\s*$", re.I)


def _names(words: str, text: str) -> list:
    return list(re.finditer(rf"(?<![\w.-])(?:{words})(?![\w-]|\.\w)", text, re.I))


def _deciding_text(setting: str, words: str, texts: list) -> str:
    """The latest steer about ``setting`` decides, else the opener (``texts[0]``, read as on main). A steer
    is about it when it names one of ``words`` (for speed and effort not when it names only another
    setting's noun: "set the model to normal" is not about speed), or when it declines the setting by its
    noun ("do not change the speed", "leave the model alone"): then '' (refused)."""
    own = _SETTING_NOUNS[setting]
    other = "|".join(v for k, v in _SETTING_NOUNS.items() if k != setting)
    for text in reversed(texts[1:]):
        flat = re.sub(r"\s+", " ", text)
        valued = _names(words, flat) and (setting == "model" or _names(own, flat) or not _names(other, flat))
        if not valued and not _names(own, flat):
            continue
        # A decline wins over any value word in the same message: "disable reasoning" / "turn off
        # priority" consent only to the off value (as that opener does), a negated noun to nothing.
        if re.search(rf"(?:disable|(?:turn|switch)(?:ing)?\s+off)\s+(?:the\s+|your\s+)?(?:{own})"
                     rf"|(?:turn|switch)(?:ing)?\s+(?:the\s+)?(?:{own})(?:\s+mode)?\s+off", flat, re.I):
            return _DISABLED[setting]
        if any(_NEGATION.search(flat[max(0, m.start() - 40):m.start()]) or _LEFT_ALONE.match(flat[m.end():])
               for m in _names(own, flat)):
            return ""
        if valued:
            return text
    # The opener decides, unless it declines the setting by its noun ("leave reasoning alone", "do not
    # change the model"): then no value word anywhere in it is consent.
    flat = re.sub(r"\s+", " ", texts[0])
    if any(_LEFT_ALONE.match(flat[m.end():]) or _DO_NOT_CHANGE.search(flat[max(0, m.start() - 40):m.start()])
           for m in _names(own, flat)):
        return ""
    return texts[0]


_DISABLED = {"speed": "disable fast", "effort": "no reasoning", "model": ""}


_ALL_EFFORT_WORDS = "|".join(_EFFORT_WORDS.values())
_ALL_SPEED_WORDS = "|".join(_SPEED_WORDS.values())


def _asked_matches(words: str, user_text: str, denial_after: bool, copula_denial: bool):
    """Each match of ``words`` in ``user_text`` with no negation right before it (nor, per flag, a
    denial right after it in the same clause)."""
    # A dot inside a name is part of it ("gpt-4.1" does not name "gpt-4"); a full stop is not.
    for m in re.finditer(rf"(?<![\w.-])(?:{words})(?![\w-]|\.\w)", user_text or "", re.I):
        if _NEGATION.search(user_text[max(0, m.start() - 40):m.start()]):
            continue
        after = user_text[m.end():m.end() + 40]
        if (denial_after and _NEGATION_AFTER.search(after)) or (copula_denial and _COPULA_DENIAL_AFTER.search(after)):
            continue
        yield m


def user_asked_for(words: str, user_text: str, *, denial_after: bool = False, copula_denial: bool = False) -> bool:
    """True when ``user_text`` names one of ``words`` (a regex alternation) without a negation
    right before it (and, with ``denial_after`` / ``copula_denial``, no denial right after it)."""
    return next(_asked_matches(words, user_text, denial_after, copula_denial), None) is not None


def _asked_to_switch(words: str, user_text: str) -> bool:
    """True when ``user_text`` asks for one of ``words`` as a model: not negated or denied, in a sentence
    that holds a request word or opens with the name as a bare pick, and not in a plain question."""
    text = user_text or ""
    for m in _asked_matches(words, text, False, True):
        start = max((b.end() for b in _SENTENCE_END.finditer(text, 0, m.start())), default=0)
        end_match = _SENTENCE_END.search(text, m.end())
        end = end_match.start() if end_match else len(text)
        sentence = text[start:end]
        if end_match and text[end] == "?" and not _POLITE_ASK.match(sentence):
            continue
        if _SWITCH_ASK.search(sentence) or (_BARE_PICK_LEAD.match(text[start:m.start()])
                                            and not _DESCRIBES.match(text[m.end():end])):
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


def _providers_named(model: str) -> list:
    """The providers a /model argument pins: a ``provider:`` prefix that is a real provider id, and
    the ``--provider`` slug. Each must be in the person's words as well as the model."""
    tokens, out = (model or "").split(), []
    for i, tok in enumerate(tokens):
        if tok == "--provider" and i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
            out.append(tokens[i + 1])
    targets = [tok for i, tok in enumerate(tokens)
               if not tok.startswith("--") and (i == 0 or not tokens[i - 1].startswith("--"))]
    if targets:
        left, colon, right = targets[0].partition(":")
        if colon and right and "/" not in left and _is_provider_prefix(left):
            out.append(left)
    return out


def _split_reasoning(model: str) -> tuple[str, list, str | None]:
    """``(model without its --reasoning pairs, [values], None)``, or a refusal when a --reasoning
    has no value. Chat /model refuses any --reasoning (t_d61d063b), so an effort never rides with it."""
    tokens, kept, values = (model or "").split(), [], []
    i = 0
    while i < len(tokens):
        if tokens[i] != "--reasoning":
            kept.append(tokens[i])
            i += 1
            continue
        if i + 1 >= len(tokens) or tokens[i + 1].startswith("-"):
            return model, [], "'--reasoning' in model needs a level; pass the effort in effort instead."
        values.append(tokens[i + 1])
        i += 2
    return " ".join(kept), values, None


def _flag_effort(value: str, user_text: str) -> tuple[str | None, str | None, bool]:
    """``(level for /reasoning, None, asked)`` for a --reasoning value taken out of the model argument,
    or ``(None, refusal, False)`` for a value that is not a level. ``asked``: the person's message
    names this level (a disable value: a typed disable of reasoning)."""
    from hermes_constants import REASONING_EFFORT_SYNONYMS, parse_reasoning_effort
    raw = value.lower()
    if raw in {"off", "none", "false", "disabled"}:
        return "none", None, user_asked_for(_DISABLED_WORDS, user_text, copula_denial=True)
    parsed = parse_reasoning_effort(REASONING_EFFORT_SYNONYMS.get(raw, raw))
    if parsed is None or parsed.get("enabled") is False:
        from agent.i18n import t
        return None, t("gateway.reasoning.unknown_arg", arg=value), False
    level = parsed["effort"]
    return level, None, user_asked_for(_EFFORT_WORDS.get(level, re.escape(level)), user_text, copula_denial=True)


def normalize_effort(effort: str, user_text: str) -> tuple[str | None, str | None]:
    """``(level, None)`` to pass to ``/reasoning``, or ``(None, refusal)``. ``none`` maps to
    ``minimal``; the level must be named (not negated) in this turn's user message."""
    from hermes_constants import REASONING_EFFORT_SYNONYMS, parse_reasoning_effort

    raw = (effort or "").strip().lower()
    if raw in {"none", "off", "disabled", "false"}:
        raw = "minimal"
    raw = REASONING_EFFORT_SYNONYMS.get(raw, raw)
    parsed = parse_reasoning_effort(raw)
    if parsed is None or parsed.get("enabled") is False:
        from agent.i18n import t
        return None, t("gateway.reasoning.unknown_arg", arg=effort)
    level = parsed["effort"]
    if not user_asked_for(_EFFORT_WORDS.get(level, re.escape(level)), user_text, copula_denial=True):
        return None, (f"effort '{level}' is set only when the user asks for it in this message; "
                      "ask the user.")
    return level, None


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
    texts = _turn_texts(runner, session_key)

    commands, out = [], {"success": True, "status": "queued",
                         "applies": "after this reply is delivered, before the next turn; this turn keeps its model"}
    if model:
        model = _DASH_FLAG.sub(r"--\1", model)
        tokens = model.split()
        if "--global" in tokens or "--once" in tokens:
            return tool_error("session_model changes this session only; drop --global/--once.")
        # An effort never rides with /model in chat: a --reasoning in model is queued as its own /reasoning.
        model, flag_values, error = _split_reasoning(model)
        if error is not None:
            return tool_error(error)
        if flag_values and (effort or len(flag_values) > 1):
            return tool_error("give the effort once, in effort, not also as --reasoning in model.")
        if not model.strip():
            return tool_error("model names no model; pass the effort in effort.")
        model_text = _deciding_text("model", _model_words(model), texts)
        if not _asked_to_switch(_model_words(model), model_text):
            return tool_error(f"'{model}' is not named in the user's message this turn; switch only "
                              "to a model the user asked for, or ask the user.")
        unnamed = [p for p in _providers_named(model) if not user_asked_for(re.escape(p), model_text)]
        if unnamed:
            return tool_error(f"provider '{unnamed[0]}' is not named in the user's message this turn; "
                              "drop it or ask the user.")
        flag_level, dropped = None, ""
        if flag_values:
            level, error, asked = _flag_effort(flag_values[0], _deciding_text("effort", _ALL_EFFORT_WORDS, texts))
            if error is not None:
                return tool_error(error)
            if asked:
                flag_level = level
            else:
                dropped = f"--reasoning {flag_values[0]}"
        result, error = runner._preview_agent_model_switch(session_key, model)
        if error is not None:
            return tool_error(error)
        model_result = result
        commands.append(f"/model {model} --session")
        out["model"] = {"requested": model, "provider": result.target_provider, "model": result.new_model}
        if getattr(result, "warning_message", None):
            out["model"]["warning"] = result.warning_message
        if dropped:
            out["model"]["dropped"] = f"{dropped} (the user's message does not name this effort)"
        if flag_level:
            commands.append(f"/reasoning {flag_level}")
            out["effort"] = {"requested": f"--reasoning {flag_values[0]}", "level": flag_level}
    if effort:
        level, error = normalize_effort(effort, _deciding_text("effort", _ALL_EFFORT_WORDS, texts))
        if error is not None:
            return tool_error(error)
        commands.append(f"/reasoning {level}")
        out["effort"] = {"requested": effort, "level": level}
    if speed:
        tier, error = normalize_speed(speed, _deciding_text("speed", _ALL_SPEED_WORDS, texts))
        if error is not None:
            return tool_error(error)
        try:  # the route the tier will run on: the queued model's when one is, else the session's
            refused = _run_coro(runner, lambda: runner._preview_agent_speed_switch(
                session_key, tier, model_result=model_result))
        except Exception as exc:
            return tool_error(f"could not check the speed tier on this route: {type(exc).__name__}: {exc}")
        if refused:
            return tool_error(refused)
        commands.append(f"/fast {tier}")  # after /model: the handler gates on the new route
        out["speed"] = {"requested": speed, "tier": tier}
    try:
        user_id = get_session_env("HERMES_SESSION_USER_ID", "")
        refused = _call_on_loop(runner, lambda: runner._queue_agent_route_request(session_key, commands, user_id=user_id))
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
