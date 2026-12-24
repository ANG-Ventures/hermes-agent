"""One hook run: the callback ``invoke_hook()`` calls per firing, and the failure semantics that turn
a run of ``spawn.spawn_hook`` into the hook's contribution."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Optional

from agent import shell_hooks_missing as _missing
from agent.shell_hooks.consent import _SCRIPT_EXTENSIONS, _command_script_path
from agent.shell_hooks.rewake import WAKE_EXIT_CODE, start, wake_output
from agent.shell_hooks.spawn import spawn_hook
from agent.shell_hooks.spec import _BLOCKING_EVENTS, _TOOL_EVENTS, MAX_TIMEOUT_SECONDS, ShellHookSpec
from agent.shell_hooks.wire import _DEFAULT_BLOCK_MESSAGE, _parse_response, _serialize_payload

logger = logging.getLogger(__name__)

# Exit code that signals "block this action" independent of stdout (Claude Code / Cursor).
BLOCK_EXIT_CODE = 2

_STDERR_MESSAGE_LIMIT = 400


def _hook_script(spec: ShellHookSpec) -> Optional[Path]:
    """The hook's script file, when the command names one (``python3 /x/hook.py``, ``/x/hook.sh``)."""
    script = Path(os.path.expanduser(_command_script_path(spec.command)))
    return script if script.suffix.lower() in _SCRIPT_EXTENSIONS else None


def _spawn(spec: ShellHookSpec, stdin_json: str, tool_name: Optional[str] = None) -> dict[str, Any]:
    """Run the hook, first repairing absent tracked hook files (agent/shell_hooks_missing.py).
    A result carrying ``infra_failure`` means the hook's files were absent on disk and could not
    be restored. That result is never a policy verdict.

    The first run inside an ``invoke_hook`` call takes its result from the call's shared dispatcher
    run (agent/shell_hooks_batch.py) when the hook is eligible; a re-run after a restore, or a hook
    the dispatcher did not answer for, spawns on its own as before.
    """
    first = [True]

    def spawn_once(s: ShellHookSpec, payload: str) -> dict[str, Any]:
        if first[0]:
            first[0] = False
            try:
                from agent.shell_hooks_batch import batched_result
                result = batched_result(s, payload, tool_name)
            except Exception as exc:
                logger.warning("shell hook batch failed (%s); spawning on its own", type(exc).__name__)
                result = None
            if result is not None:
                return result
        return spawn_hook(s, payload)

    return _missing.spawn_with_self_heal(spec, stdin_json, spawn_once, _hook_script(spec))


def _make_callback(spec: ShellHookSpec) -> Callable[..., Optional[dict[str, Any]]]:
    """Build the closure that ``invoke_hook()`` will call per firing."""

    def _callback(**kwargs: Any) -> Optional[dict[str, Any]]:
        try:
            from agent.safe_worker_policy import safe_worker_enabled
            from tools.context import host_feature_enabled

            # A hosted scope's events carry the tenant's payload; a shell hook is a process on this host.
            if safe_worker_enabled() or not host_feature_enabled("shell_hooks"):
                return None
            if spec.event in _TOOL_EVENTS and not spec.matches_tool(kwargs.get("tool_name")):
                return None
            if spec.async_rewake:  # never waits, never directs: the event goes on at once
                start(spec, getattr(_callback, "shell_hook_key", None), kwargs, _serialize_payload(spec.event, kwargs))
                return None
            return _evaluate_result(spec, _spawn(spec, _serialize_payload(spec.event, kwargs), kwargs.get("tool_name")))
        except Exception as exc:  # health: allow BLE001 -- any crash must resolve to the hook's fail policy
            # A crashed callback must still fail closed on a blocking fail_closed hook (fork #819).
            logger.warning("shell hook callback failed (event=%s command=%s): %s", spec.event, spec.command, exc)
            if spec.fail_closed and spec.event in _BLOCKING_EVENTS:
                return _fail_closed_block(spec, f"callback error ({type(exc).__name__})")
            return None

    # Secret-free name: hook commands carry inline credentials (fork #841).
    _callback.__name__ = _callback.__qualname__ = f"shell_hook[{spec.event}:{hook_display_name(spec.command)}]"
    _callback._hermes_timeout_fail_closed = spec.fail_closed
    _callback._hermes_shell_spec = spec  # shell_hooks_batch finds the call's other hooks by it
    return _callback


# A display label may ONLY be a plain basename-shaped token. This is an
# ALLOWLIST on purpose: blocklisting "unsafe" command shapes means every shape
# nobody anticipated (``env TOK=secret prog``, ``https://user:secret@host``,
# an unbalanced quote) silently becomes a label and smuggles its content out.
# Anything that does not match is dropped and identity falls to the digest.
_HOOK_LABEL_ALLOWED = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._+-]*\Z")

# Leading tokens that are launchers rather than the hook's own identity: keep
# looking past them for the script that actually names the hook, since real
# configs read ``/usr/bin/python3 /path/to/my-guard.py``.
_HOOK_LAUNCHER_STEMS = frozenset({
    "sh", "bash", "zsh", "dash", "ksh", "fish", "env",
    "python", "python2", "python3", "perl", "ruby", "node", "deno", "bun",
    "uv", "uvx", "npx", "pwsh", "powershell",
})


def hook_display_name(command: str) -> str:
    """Return a stable, secret-free identifier for a hook *command*.

    A hook command is operator-supplied and routinely carries credentials
    inline (``sh -c 'export TOK=…; …'``). The raw command must therefore never
    reach a model-visible channel; only the log gets it. This yields
    ``<label>#<digest>``, where *label* is a plain basename-shaped token taken
    from the front of the command and *digest* is a short stable hash of the
    whole command so two hooks are always distinguishable even when their
    labels collide (or when no token qualifies as a label at all).
    """
    digest = hashlib.sha256(command.encode("utf-8", "replace")).hexdigest()[:8]
    try:
        tokens = shlex.split(command)
    except ValueError:
        # Unbalanced quotes — fall back to whitespace splitting. The allowlist
        # below is what keeps this safe, not the quality of the parse.
        tokens = command.split()
    label = ""
    for token in tokens:
        if token.startswith("-"):
            # A flag; anything after it may be an inline program body
            # (``-c 'export TOK=…'``). Never walk into that.
            break
        base = os.path.basename(token)
        if not _HOOK_LABEL_ALLOWED.match(base):
            break
        if base.split(".")[0].lower() in _HOOK_LAUNCHER_STEMS:
            label = base  # remember the launcher, prefer a script after it
            continue
        label = base
        break
    return f"{label or 'hook'}#{digest}"


def _fail_closed_block(spec: ShellHookSpec, reason: str) -> dict[str, Any]:
    """Canonical block shape for a ``fail_closed`` hook that failed. Names the hook by
    :func:`hook_display_name`, never ``spec.command``: this message reaches the model."""
    return {"action": "block", "message": f"hook {hook_display_name(spec.command)} failed closed: {reason}"}


_STDOUT_DETAIL_LIMIT = 200
_STDERR_DETAIL_LINES = 3


def _output_detail(r: dict[str, Any], stdout: str, stderr: str) -> str:
    """``rc=… stdout=… stderr=…`` suffix for a bad-stdout refusal, so a blocked session can name the
    cause (t_6e147ce9: the 11-14 outage refused with only ``unparseable stdout``). Bounded and
    secret-redacted: this text reaches the model."""
    from agent.redact import redact_sensitive_text

    detail = f"rc={r.get('returncode')} stdout={stdout[:_STDOUT_DETAIL_LIMIT]!r}"
    lines = [line.strip() for line in stderr.splitlines() if line.strip()][:_STDERR_DETAIL_LINES]
    if lines:
        detail += " stderr=" + " | ".join(lines)[:_STDERR_MESSAGE_LIMIT]
    return redact_sensitive_text(detail, force=True)


_TRACEBACK_HEADER = "Traceback (most recent call last):"
_MISSING_MODULE = re.compile(r"No module named ['\"]([A-Za-z0-9_.]+)['\"]")
_EXCEPTION_LINE = re.compile(
    r"\A(?P<cls>[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"
    r"(?:Error|Exception|Interrupt|Exit))\s*(?::|\Z)"
)


def _crash_diagnosis(stderr: str) -> Optional[str]:
    """Name a hook's CRASH from its stderr, or ``None`` if it is not one.

    A hook that dies is indistinguishable at the transport from a hook that denies: both arrive as a
    block. Measured 2026-09-22 — a hook whose sibling module was absent from the deployed tree surfaced
    only as ``hook exited 1``, naming the POLICY it would have enforced (fork #893).
    """
    if _TRACEBACK_HEADER not in stderr:
        return None
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    for line in reversed(lines):
        match = _EXCEPTION_LINE.match(line)
        if not match:
            continue
        exc_class = match.group("cls")
        module = _MISSING_MODULE.search(line)
        if module:
            return f"{exc_class}: the hook could not import `{module.group(1)}`, so it never evaluated this call"
        return f"{exc_class} raised before the hook could evaluate this call"
    return None


def _malfunction_block(spec: ShellHookSpec, returncode: int, stderr: str) -> dict[str, Any]:
    """Block for a fail-closed hook that MALFUNCTIONED rather than denied (denial = exit 2 or a
    ``block`` directive). Still FAILS CLOSED; only the classification and the message change."""
    diagnosis = _crash_diagnosis(stderr)
    detail = diagnosis or f"exited {returncode} without emitting a policy directive"
    return {
        "action": "block",
        "message": (
            f"hook {hook_display_name(spec.command)} CRASHED — this is a BROKEN "
            f"ENFORCEMENT HOOK, not a policy denial. {detail}. Failing closed, "
            "so nothing was permitted that the hook would have refused. Fix the "
            "hook itself (a missing module named above is usually a partial "
            "deploy: restore it on the path the hook runs from, then retry). Do "
            "NOT disable the guard to clear this — the policy did not object to "
            "this call, the hook never ran."
        ),
        "error_class": "hook_internal_error",
    }


def _evaluate_result(spec: ShellHookSpec, r: dict[str, Any], *, page: bool = True) -> Optional[dict[str, Any]]:
    """``_spawn`` result → hook contribution (live callback and ``run_once``). Spawn error/timeout fail
    open unless fail_closed; exit 2 on a blocking event blocks (message: stdout JSON, then stderr, then
    default); other non-zero exits block if fail_closed (a MALFUNCTION, not a denial) else warn then parse
    stdout; empty/invalid stdout on a fail_closed hook blocks (allow/modify and the legacy ``{}`` pass).
    ``infra_failure`` results (hook files absent) resolve through the missing-hook policy, never as a verdict."""
    blocking_event = spec.event in _BLOCKING_EVENTS
    fail_closed = spec.fail_closed and blocking_event
    if r.get("infra_failure"):
        if blocking_event:
            return _missing.missing_hook_verdict(spec, r, page=page, display=hook_display_name(spec.command))
        if page:
            _missing.page_once(str(r["infra_failure"]), str(r.get("restore_outcome") or r["error"]))
        return None
    if r.get("restore_outcome") and page:
        _missing.page_once(str(_hook_script(spec)), str(r["restore_outcome"]))
    if r["error"]:
        # Log/operator channel gets the DETAILED reason; the model-facing block below gets the redacted one.
        logger.warning("shell hook failed (event=%s command=%s): %s", spec.event, spec.command, r.get("error_detail") or r["error"])
    elif r["timed_out"]:
        logger.warning("shell hook timed out after %.2fs (event=%s command=%s)", r["elapsed_seconds"], spec.event, spec.command)
    if r["error"] or r["timed_out"]:
        return _fail_closed_block(spec, r["error"] or f"timed out after {spec.timeout}s") if fail_closed else None
    stderr = r["stderr"].strip()
    if stderr:
        logger.debug("shell hook stderr (event=%s command=%s): %s", spec.event, spec.command, stderr[:_STDERR_MESSAGE_LIMIT])
    if r["returncode"] == BLOCK_EXIT_CODE and blocking_event:
        parsed = _parse_response(spec.event, r["stdout"])
        if isinstance(parsed, dict) and parsed.get("action") == "block":
            return parsed
        message = stderr[:_STDERR_MESSAGE_LIMIT] or _DEFAULT_BLOCK_MESSAGE
        logger.info("shell hook exited %d — blocking (event=%s command=%s): %s", BLOCK_EXIT_CODE, spec.event, spec.command, message)
        return {"action": "block", "message": message}
    # Other non-zero exits: a fail_closed hook has MALFUNCTIONED (fork #893); otherwise still parse
    # stdout so exit-code failures can carry a block directive.
    if r["returncode"] != 0:
        logger.warning("shell hook exited %d (event=%s command=%s); stderr=%s",
                       r["returncode"], spec.event, spec.command, stderr[:_STDERR_MESSAGE_LIMIT])
        if fail_closed:
            diagnosis = _crash_diagnosis(stderr)
            if diagnosis and page:
                script = _hook_script(spec)
                _missing.page_once(str(script or hook_display_name(spec.command)),
                                   f"hook present but unloadable at {script}: {diagnosis}")
            return _malfunction_block(spec, r["returncode"], stderr)
    stdout = (r["stdout"] or "").strip()
    parsed = _parse_response(spec.event, stdout)
    if parsed is None and fail_closed:
        # A fail-closed gate must not silently allow on empty or garbage stdout (e.g. a stack trace);
        # an explicit allow directive or the legacy no-op ``{}`` is still accepted (fork #656).
        try:
            data = json.loads(stdout)
        except (ValueError, RecursionError):
            # Empty stdout / a stack trace: not JSON at all (distinct from a well-formed but
            # unknown directive, so an operator can tell a crashed hook from a typo).
            return _fail_closed_block(spec, "unparseable stdout (expected a JSON object); "
                                      + _output_detail(r, stdout, stderr))
        if isinstance(data, dict):
            actions = [data[key] for key in ("action", "decision") if key in data]
            if not data or (actions and all(action == "allow" for action in actions)):
                return None
        return _fail_closed_block(spec, "invalid stdout (expected allow, block, or modify); "
                                  + _output_detail(r, stdout, stderr))
    return parsed


def run_once(spec: ShellHookSpec, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Fire one hook with a synthetic payload (``hermes hooks test`` / doctor) through the production path.
    An ``async_rewake`` hook runs in the foreground here, capped at the synchronous maximum, and reports
    the wake it would deliver."""
    if spec.async_rewake:
        result = spawn_hook(replace(spec, timeout=min(spec.timeout, MAX_TIMEOUT_SECONDS)), _serialize_payload(spec.event, kwargs))
        result["parsed"] = {"wake": wake_output(result) if result["returncode"] == WAKE_EXIT_CODE else None}
        return result
    result = _spawn(spec, _serialize_payload(spec.event, kwargs))
    result["parsed"] = _evaluate_result(spec, result, page=False)
    return result
