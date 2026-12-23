"""The JSON wire: the stdin payload a hook receives and the stdout directive it may return,
translated into the Hermes shape per event (``_parse_response``)."""

from __future__ import annotations

import json
import logging
import sys
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_DEFAULT_BLOCK_MESSAGE = "Blocked by shell hook."

# kwargs promoted to top-level payload keys; everything else lands under ``extra``.
_TOP_LEVEL_PAYLOAD_KEYS = {"tool_name", "args", "session_id", "parent_session_id"}


def _utc_now_iso() -> str:
    return datetime.now(tz=UTC).isoformat().replace("+00:00", "Z")


def _payload_fields(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Common stdin/POST payload fields (shared with outbound webhooks); key order is wire order."""
    try:
        cwd = str(Path.cwd())
    except OSError:
        cwd = ""
    from hermes_cli.profiles import get_active_profile_name
    from agent.delegation_context import owned_kanban_task
    extra = {k: v for k, v in kwargs.items() if k not in _TOP_LEVEL_PAYLOAD_KEYS}
    # Resolve in the firing execution before the descendant environment is scrubbed.
    # This is payload metadata, never permission for the hook to act as the worker.
    extra["kanban_task_id"] = owned_kanban_task()
    return {
        "tool_name": kwargs.get("tool_name"),
        "tool_input": kwargs.get("args") if isinstance(kwargs.get("args"), dict) else None,
        "session_id": kwargs.get("session_id") or kwargs.get("parent_session_id") or "",
        "cwd": cwd,
        # Resolved at fire time: a multiplexed gateway's hook script must know which profile fired it.
        "profile": get_active_profile_name(),
        "extra": extra,
    }


def _terminal_session_cwd(kwargs: dict[str, Any]) -> Optional[str]:
    """The calling session's recorded terminal cwd, keyed exactly as terminal_tool keys it
    (approval session key, else task_id). Payload ``cwd`` is the hosting process's cwd, so a
    pre_tool_call hook has no other way to know where a no-workdir command starts. None when the
    terminal tool is not loaded (nothing can be recorded) or nothing is recorded."""
    terminal_tool = sys.modules.get("tools.terminal_tool")
    if terminal_tool is None:
        return None
    from approval.context import get_current_session_key
    session_key = get_current_session_key(default="") or kwargs.get("task_id") or ""
    # In the shell the call runs in: a delegated child's own cwd record, not its parent's (t_09df9eb7).
    scope = getattr(terminal_tool, "call_shell_scope", None)
    with scope(kwargs.get("task_id"), session_key) if scope else nullcontext():
        return terminal_tool.get_session_cwd(session_key)


def _terminal_session_git_env(kwargs: dict[str, Any]) -> Optional[dict[str, bool]]:
    """GIT_* state (``{"GIT_DIR": True}``: set in the shell when its last reported command finished) of
    the environment this terminal call would run in NOW, whichever session's command reported it.
    None when the terminal tool is not loaded, there is no environment yet, or it has no record."""
    terminal_tool = sys.modules.get("tools.terminal_tool")
    if terminal_tool is None or not hasattr(terminal_tool, "current_env_git_id"):
        return None
    return terminal_tool.get_session_git_env(terminal_tool.current_env_git_id(kwargs.get("task_id")))


def _terminal_session_git_config_env(kwargs: dict[str, Any]) -> Optional[dict[str, Any]]:
    """``session_git_config_env`` (card t_ad553a56): whether each config-selecting git variable of the
    environment this terminal call would run in NOW changed since that environment's session started.
    ``{"status": "ok", "covered": [...], "changed": {name: bool}}``, or ``{"status": "unknown", "covered":
    [...]}`` when there is no trustworthy report (none yet, UNKNOWN, no baseline, malformed). None (field
    absent, like ``session_git_env``) when the terminal tool is not loaded or the call has no environment yet:
    it would start a fresh shell. Values never appear, only booleans."""
    terminal_tool = sys.modules.get("tools.terminal_tool")
    if terminal_tool is None or not hasattr(terminal_tool, "get_session_git_cfg"):
        return None
    env_id = terminal_tool.current_env_git_id(kwargs.get("task_id"))
    if env_id is None:
        return None
    from terminal_backends.environment_session_env import SESSION_GIT_CONFIG_COVERAGE
    out: dict[str, Any] = {"status": "unknown", "covered": list(SESSION_GIT_CONFIG_COVERAGE)}
    cfg = terminal_tool.get_session_git_cfg(env_id)
    if not isinstance(cfg, dict) or not cfg or not all(
            isinstance(name, str) and isinstance(value, bool) for name, value in cfg.items()):
        return out
    return {**out, "status": "ok", "changed": dict(sorted(cfg.items()))}


def _serialize_payload(event: str, kwargs: dict[str, Any]) -> str:
    """Render the stdin JSON payload; unserialisable values are stringified.

    ``pre_tool_call`` for ``terminal`` carries a top-level ``session_cwd`` when the session has a
    recorded cwd, and ``session_git_env`` (``{"GIT_DIR": true, ...}``, set names only; ``{}`` = none
    set) once a command in the session has reported its shell's GIT_* state; each key is absent
    otherwise (card t_20695198). Once the call has an environment it also carries ``session_git_config_env``
    (``_terminal_session_git_config_env``, card t_ad553a56)."""
    fields = _payload_fields(kwargs)
    if event == "pre_tool_call" and kwargs.get("tool_name") == "terminal":
        session_cwd = _terminal_session_cwd(kwargs)
        if session_cwd:
            fields["session_cwd"] = session_cwd
        git_env = _terminal_session_git_env(kwargs)
        if git_env is not None:
            fields["session_git_env"] = {name: True for name, value in git_env.items() if value}
        git_config_env = _terminal_session_git_config_env(kwargs)
        if git_config_env is not None:
            fields["session_git_config_env"] = git_config_env
    return json.dumps({"hook_event_name": event, **fields}, ensure_ascii=False, default=str)


def _block_message(primary: Any, secondary: Any) -> str:
    """Validated string block message (primary wins), falling back to the default."""
    raw = primary or secondary
    return raw if isinstance(raw, str) and raw else _DEFAULT_BLOCK_MESSAGE

# pre_tool_call dialects in check order — Hermes ``action`` then Claude-Code ``decision`` — as (verb key,
# block-message primary, secondary, modify payload key); both translate to the canonical Hermes shape.
_PRE_TOOL_DIALECTS = (("action", "message", "reason", "args"), ("decision", "reason", "message", "tool_input"))


def _parse_pre_tool_call(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    for verb, primary, secondary, _ in _PRE_TOOL_DIALECTS:
        if data.get(verb) == "block":
            return {"action": "block", "message": _block_message(data.get(primary), data.get(secondary))}
    for verb, _, _, payload in _PRE_TOOL_DIALECTS:
        if data.get(verb) == "modify" and isinstance(data.get(payload), dict):
            return {"action": "modify", "args": data[payload]}
    # Hermes-only escalation to the human-approval gate (#92553). Claude-Code's ``decision:
    # approve`` means auto-ALLOW, so it is deliberately not mapped onto this.
    if data.get("action") == "approve":
        directive: dict[str, Any] = {"action": "approve"}
        for key in ("message", "rule_key"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                directive[key] = value.strip()
        return directive
    return None


def _parse_pre_verify(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    # "continue" (Hermes) / "block" (Claude-Code Stop) both mean keep going; no message is a no-op.
    action = str(data.get("action") or data.get("decision") or "").strip().lower()
    message = data.get("message") or data.get("reason")
    if action in {"continue", "block"} and isinstance(message, str) and message.strip():
        return {"action": "continue", "message": message.strip()}
    return None


def _parse_context(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    context = data.get("context")
    return {"context": context} if isinstance(context, str) and context.strip() else None


def _parse_pre_llm_call(data: dict[str, Any]) -> Optional[dict[str, Any]]:
    # A turn veto before any inference request, in either dialect (as for pre_tool_call); else context.
    for verb, primary, secondary, _ in _PRE_TOOL_DIALECTS:
        if data.get(verb) == "block":
            return {"action": "block", "message": _block_message(data.get(primary), data.get(secondary))}
    return _parse_context(data)

_RESPONSE_PARSERS: dict[str, Callable[[dict[str, Any]], Optional[dict[str, Any]]]] = {
    "pre_tool_call": _parse_pre_tool_call, "pre_verify": _parse_pre_verify, "pre_llm_call": _parse_pre_llm_call,
}


def _parse_response(event: str, stdout: str) -> Optional[dict[str, Any]]:
    """Translate stdout JSON into a Hermes wire-shape dict, or ``None``."""
    stdout = (stdout or "").strip()
    if not stdout:
        return None
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        logger.warning("shell hook stdout was not valid JSON (event=%s): %s", event, stdout[:200])
        return None
    return _RESPONSE_PARSERS.get(event, _parse_context)(data) if isinstance(data, dict) else None
