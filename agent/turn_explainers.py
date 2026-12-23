"""Per-turn file-mutation bookkeeping and turn-completion explanations for ``AIAgent``.

The recorder tracks which files this turn's ``write_file`` / ``patch`` calls changed; the explainer
summarises why a turn ended without a final answer. Every method resolves through ``AIAgent``'s MRO.
"""
import logging
import os
import re
from contextlib import suppress
from typing import Any, Dict, Optional

from agent.i18n import t
from persistence.core.errors import PERSISTENCE_ERROR_CAUSES
from agent.tool_dispatch_helpers import (
    _extract_file_mutation_targets, _extract_landed_file_mutation_paths
)
from tools.results import (
    FILE_MUTATING_TOOL_NAMES as _FILE_MUTATING_TOOLS, file_mutation_result_landed
)

# One text for "the model produced nothing after retries" on every surface (CLI explainer,
# gateway ``(empty)`` rewrite, desktop). English source kept as a constant for importers; surfaces
# rendering to a human use ``empty_response_explanation`` (``explainer.empty_response``).
EMPTY_RESPONSE_EXPLANATION = (
    "{model} didn't produce a reply this time, even after retries. "
    "Send `continue` to try again, or switch models with /model."
)


def empty_response_explanation(model: str = "") -> str:
    """Localized ``EMPTY_RESPONSE_EXPLANATION`` with the model name (or "The model") filled in."""
    return t("explainer.empty_response", model=model or t("explainer.shared.the_model"))


# Exact ``turn_exit_reason`` → catalog key of the explanation body (prefixed with the no-reply marker).
_EXIT_REASON_EXPLANATIONS: dict[str, str] = {
    "empty_response_exhausted": "explainer.empty_response",
    "all_retries_exhausted_no_response": "explainer.exit.all_retries_exhausted_no_response",
    "partial_stream_recovery": "explainer.exit.partial_stream_recovery",
    "fallback_prior_turn_content": "explainer.exit.fallback_prior_turn_content",
    "redirect_restart_limit_exceeded": "explainer.exit.redirect_restart_limit_exceeded",
    "rebuilt_restart_limit_exceeded": "explainer.exit.rebuilt_restart_limit_exceeded",
    "budget_exhausted": "explainer.exit.budget_exhausted",
    "ollama_runtime_context_too_small": "explainer.exit.ollama_runtime_context_too_small",
    "pending_tool_result": "explainer.exit.pending_tool_result",
}

# Parameterised reasons (``max_iterations_reached(3/3)`` …) matched by prefix.
# ``interrupted_during_api_call(<issuer>)`` names a system watchdog (#112647).
_EXIT_REASON_PREFIX_EXPLANATIONS = tuple(
    (prefix, f"explainer.exit.{prefix}") for prefix in ("interrupted_during_api_call", "max_iterations_reached", "error_near_max_iterations", "repeated_outer_errors")
)

# ``session_persistence_failed`` refined by the classified cause (lock contention ≠ disk full).
_PERSISTENCE_CAUSES = frozenset({"compression", "compression_closed", "turn_lease", "session_row_missing", "locked", "replaced", "deleted_wal", "corrupt", "fts_index", "disk"})


# Causes whose copy carries steps that still apply after a tool round (refresh the client, free disk space, run
# `doctor`, which files to keep); the unclassified default's copy does too. The other causes' copy (busy,
# compression, another process took the session) is only retry advice.
_RECOVERY_CAUSES = frozenset({
    "compression_closed", "session_row_missing", "replaced", "deleted_wal", "corrupt", "fts_index", "disk"})


_PERSISTENCE_EVIDENCE_BASE = (
    "the turn was stopped because session storage could not be written (the transcript would "
    "have been lost on restart). "
)
_PERSISTENCE_EVIDENCE_RESTART = (
    "The gateway shut down or restarted mid-turn, so the append could not complete. Nothing was "
    "lost — send your message again now that it is back up."
)


def _persistence_evidence_explanation(agent: Any) -> str:
    """Fork evidence path (2026-08-10 incident): never assert a cause that was not measured.

    Prefer, in order: a REAL disk-full signal (``is_disk_full_error``, the same detector the TUI
    gateway uses), then a restart landing mid-turn, then an honest "not identified" that hands
    over the real exception text.
    """
    exc = getattr(agent, "_session_persistence_error", None)
    try:
        from storage_errors import is_disk_full_error
        disk_full = is_disk_full_error(exc)
    except Exception:
        disk_full = False
    if disk_full:
        return _PERSISTENCE_EVIDENCE_BASE + (
            "The disk is full — free some space, then send your message again."
        )
    if bool(getattr(agent, "_shutdown_landed_mid_turn", False)):
        return _PERSISTENCE_EVIDENCE_BASE + _PERSISTENCE_EVIDENCE_RESTART
    try:
        from gateway.shutdown_forensics import shutdown_landed_within
        if shutdown_landed_within(300.0):
            return _PERSISTENCE_EVIDENCE_BASE + _PERSISTENCE_EVIDENCE_RESTART
    except Exception:
        pass
    detail = f" ({type(exc).__name__}: {exc})" if exc is not None else ""
    return _PERSISTENCE_EVIDENCE_BASE + (
        f"The cause was not identified{detail}. Check the disk (`df -h`), state.db permissions, "
        "and whether the gateway restarted mid-turn, then send your message again."
    )


def _persistence_explanation_keys(cause: Optional[str], tools_may_have_run: bool = False) -> tuple[str, ...]:
    key = f"explainer.persistence.{cause}" if cause in _PERSISTENCE_CAUSES else "explainer.persistence.default"
    if not tools_may_have_run:
        return (key,)
    # Once a tool may have run, "send it again" alone could repeat its action: retry-only copy is replaced,
    # recovery copy keeps its steps and gains the check-before-repeating sentence.
    if cause in _RECOVERY_CAUSES or key == "explainer.persistence.default":
        return (key, "explainer.persistence.tool_round_check")
    return ("explainer.persistence.tool_round_busy" if cause == "locked" else "explainer.persistence.tool_round",)


def _display_flag_enabled(agent, *, env_var: str, config_key: str, cache_attr: str) -> bool:
    """``display.<config_key>`` (default True), cached per agent on ``cache_attr``.

    ``env_var`` overrides on every call and is never cached. Reads the persisted config.yaml
    so gateway and CLI share the setting; ``load_config`` is imported lazily (startup cycle,
    and tests patch it at ``hermes_cli.config``). Any failure → True (safe default: on)."""
    try:
        env = os.environ.get(env_var)
        if env is not None:
            return env.strip().lower() not in {"0", "false", "no", "off"}
        cached = getattr(agent, cache_attr, None)
        if cached is not None:
            return cached
        try:
            from hermes_cli.config import load_config as _load_config
            _cfg = _load_config() or {}
        except Exception:
            _cfg = {}
        _display = _cfg.get("display") if isinstance(_cfg, dict) else None
        if isinstance(_display, dict) and config_key in _display:
            enabled = bool(_display.get(config_key))
        else:
            enabled = True
        setattr(agent, cache_attr, enabled)
        return enabled
    except Exception:
        return True


class TurnExplainersMixin:
    """File-mutation bookkeeping + turn-completion explainer (see module docstring)."""

    def _record_file_mutation_result(
        self, tool_name: str, args: dict[str, Any], result: Any, is_error: bool,
        *, task_id: Optional[str] = None,
    ) -> None:
        """Record the paths a landed ``write_file`` / ``patch`` changed this turn.

        Feeds ``_turn_file_mutation_paths`` (turn stop gates) and the checkpoint agent-write
        ledger. No-op when the per-turn set is not initialised (tool dispatched outside
        ``run_conversation``).
        """
        from tools.context import host_feature_enabled
        if tool_name not in _FILE_MUTATING_TOOLS or not host_feature_enabled("file_mutation_bookkeeping"):
            return  # hosted: the target is in the agent's sandbox; it is never resolved or stat'd here
        changed = getattr(self, "_turn_file_mutation_paths", None)
        if changed is None or not _extract_file_mutation_targets(tool_name, args):
            return
        if not file_mutation_result_landed(tool_name, result):
            return
        landed_paths = _extract_landed_file_mutation_paths(tool_name, args, result)
        changed.update(landed_paths)
        # Feed the checkpoint agent-write ledger so /rollback's safe mode can tell
        # Hermes-authored content from later user hand-edits.
        mgr = getattr(self, "_checkpoint_mgr", None)
        if mgr is not None and getattr(mgr, "enabled", False):
            from terminal_backends.workspace_paths import container_backend_for_task
            if container_backend_for_task(task_id or "default") is None:  # container paths carry no host ledger entry
                for _p in landed_paths:
                    with suppress(Exception):
                        mgr.record_agent_write(_p)

    def _turn_completion_explainer_enabled(self) -> bool:
        """``display.turn_completion_explainer`` / ``HERMES_TURN_COMPLETION_EXPLAINER``."""
        return _display_flag_enabled(
            self, env_var="HERMES_TURN_COMPLETION_EXPLAINER", config_key="turn_completion_explainer",
            cache_attr="_turn_completion_explainer_enabled_cache",
        )

    @staticmethod
    def _format_turn_completion_explanation(
        turn_exit_reason: str, cause_or_agent: Any = None, db_path=None, model: str = "",
        tools_may_have_run: bool = False, *, persistence_cause: Optional[str] = None,
    ) -> str:
        """User-facing explanation for an abnormal turn ending, or "" for normal / unknown reasons.

        ``tools_may_have_run`` (a tool round could not be saved after a tool may have run) makes the
        storage copy ask the user to check before repeating anything.

        ``text_response(...)`` is the healthy terminal; unknown/diagnostic-only reasons (e.g.
        ``guardrail_halt``, which surfaces its own message) are not second-guessed.

        The second parameter carries EITHER the classified persistence cause string
        (``persistence.core.errors.PERSISTENCE_ERROR_CAUSES``) OR the live agent (fork evidence-based
        diagnosis: ``is_disk_full_error`` + restart-mid-turn forensics, 2026-08-10 incident). Both
        shapes are accepted so every existing caller and both test contracts keep working.
        """
        if not turn_exit_reason:
            return ""
        if persistence_cause is None and isinstance(cause_or_agent, str):
            persistence_cause = cause_or_agent
        agent = cause_or_agent if not isinstance(cause_or_agent, str) else None
        reason = str(turn_exit_reason)
        if reason.startswith("text_response"):
            return ""
        key = _EXIT_REASON_EXPLANATIONS.get(reason)
        if key is None:
            for prefix, prefix_key in _EXIT_REASON_PREFIX_EXPLANATIONS:
                if reason.startswith(prefix):
                    key = prefix_key
                    break
        if key is not None:
            body = t(key, model=model or t("explainer.shared.the_model"))
        elif reason == "session_persistence_failed":
            from hermes_constants import display_hermes_home, profile_cli_selector
            from storage_user_copy import STORAGE_RECOVERY_DOCS_URL

            # Copy-pasteable, so pin every `hermes` command to the profile whose store failed:
            # a multi-profile backend (Desktop serve) hosts sessions whose state.db is NOT the
            # process default, and a bare `hermes` follows active_profile (#105887).
            fill: dict[str, str] = {
                "home": display_hermes_home(), "profile_arg": profile_cli_selector(),
                "recovery_docs": STORAGE_RECOVERY_DOCS_URL, "db_path": "", "backups_dir": "",
            }
            if persistence_cause in ("corrupt", "fts_index"):
                from hermes_constants import get_default_hermes_root
                from persistence_assembly import profile_scope, store_location

                fill["db_path"] = str(db_path or store_location(profile_scope()))
                fill["backups_dir"] = str(get_default_hermes_root() / "backups")
            if agent is not None and persistence_cause not in _PERSISTENCE_CAUSES:
                body = _persistence_evidence_explanation(agent)
                if tools_may_have_run:
                    body = f"{body} {t('explainer.persistence.tool_round_check', **fill)}"
            else:
                body = " ".join(t(key, **fill) for key in _persistence_explanation_keys(persistence_cause, tools_may_have_run))
            if persistence_cause == "locked":
                # Name who held the write lock (t_c54736c9): the raw diagnostic, like a Details: line.
                from agent.redact import redact_sensitive_text
                from persistence.sqlite._state.lockowners import last_timeout_holder
                from persistence_assembly import profile_scope, store_location

                # Scoped to the failing store: a multiplexed process serves several profiles, and
                # another store's holder must not reach this chat (Prism eb32d69446e1).
                store_path = db_path or store_location(profile_scope())
                holder = last_timeout_holder(store_path) if store_path else None
                if holder:  # argv reaches chat here, not only the log: redact it
                    body = f"{body} [state.db write-lock holder: {redact_sensitive_text(holder)}]"
        else:
            body = None
        return t("explainer.no_reply_prefix") + body if body else ""


_MODEL_SLOT = "\x00model\x00"


def _explainer_reasons() -> tuple[str, ...]:
    return (*_EXIT_REASON_EXPLANATIONS, *(prefix for prefix, _ in _EXIT_REASON_PREFIX_EXPLANATIONS),
            "session_persistence_failed")


# The lock holder the evidence text names; it differs per incident, so no rendered variant can hold it.
_LOCK_HOLDER_SUFFIX_RE = re.compile(r" \[state\.db write-lock holder: [^\n]*\]\Z")


def is_turn_explainer_reply(reply: Any, turn_exit_reason: Optional[str] = None, *, model: Optional[str] = None,
                            formatter=None) -> bool:
    """True when ``reply`` is exactly a rendered turn-completion explainer and nothing else (what the
    cron scheduler withholds from delivery). A reply that only starts with the no-reply prefix is not.

    ``turn_exit_reason`` / ``model`` name the turn (the scheduler knows both); without a reason every
    explainer is tried, and without a model the model name is a wildcard slot in the rendered text.
    ``formatter`` defaults to ``TurnExplainersMixin._format_turn_completion_explanation``.
    """
    text = reply.strip() if isinstance(reply, str) else ""
    if not text:
        return False
    if turn_exit_reason in (None, "session_persistence_failed"):
        text = _LOCK_HOLDER_SUFFIX_RE.sub("", text)
        evidence_head = t("explainer.no_reply_prefix") + _PERSISTENCE_EVIDENCE_BASE
        if text.startswith(evidence_head) and "\n" not in text:  # its paths and sizes differ per host
            return True
    fmt = formatter or TurnExplainersMixin._format_turn_completion_explanation
    forms: tuple[dict[str, Any], ...] = tuple(
        {**form, **after_tools}
        for form in (({"model": model}, {}) if model is not None else ({"model": _MODEL_SLOT}, {}))
        for after_tools in ({}, {"tools_may_have_run": True})
    )
    for reason in ((turn_exit_reason,) if turn_exit_reason else _explainer_reasons()):
        for cause in (None, *PERSISTENCE_ERROR_CAUSES):
            for kwargs in forms:
                try:
                    try:
                        variant = fmt(reason, cause, **kwargs)
                    except TypeError:  # a formatter without the cause/model parameters
                        variant = fmt(reason)
                except Exception:  # an unrenderable variant cannot match; the reply is delivered
                    logging.getLogger(__name__).debug("explainer variant %r/%r failed to render", reason, cause,
                                                      exc_info=True)
                    continue
                if not isinstance(variant, str) or not variant.strip():
                    continue
                variant = variant.strip()
                if _MODEL_SLOT in variant:
                    head, _, tail = variant.partition(_MODEL_SLOT)
                    if text.startswith(head) and text.endswith(tail) and len(text) > len(head) + len(tail):
                        return True
                elif text == variant:
                    return True
    return False
