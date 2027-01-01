"""The user-visible fallback-switch notice: why the picked model could not respond, and when it is shown.

The fallback walk (``chat_completion_helpers.try_activate_fallback``) builds one line per switch and
shows it at the switch, before the fallback model is called, so the user sees which model is answering
while the turn runs. The error handler that classified the failure records the provider's own words on
``agent._fallback_trigger``; the switch for that same reason quotes them, redacted and truncated.
"""

from __future__ import annotations

import logging

from agent.error_classifier import FailoverReason
from agent.route_reasons import CONNECT_FAILED, UNEXPLAINED, failover_phrase

logger = logging.getLogger(__name__)

_FALLBACK_DETAIL_MAX_CHARS = 200


def fallback_reason_text(reason: FailoverReason | None) -> str:
    """Why a fallback switch happened, in plain words (``agent/route_reasons.py``)."""
    return failover_phrase(reason) or UNEXPLAINED


def lane_name(route) -> str | None:
    """The name the config gives the lane of ``route`` (an agent, or a route dict). A ``providers:`` entry runs
    as provider ``custom``; its own name survives only in ``requested_provider`` and the endpoint. The menu key
    ``custom:<name>`` is that name too."""
    def read(key):
        return route.get(key) if isinstance(route, dict) else getattr(route, key, None)
    provider, requested = read("provider"), str(read("requested_provider") or "").strip()
    if str(provider or "").strip().lower() != "custom":
        return provider.removeprefix("custom:") if isinstance(provider, str) else provider
    try:
        from hermes_cli.runtime_provider_custom import session_provider_identity
        name = session_provider_identity(provider, requested, read("base_url"), read("model"))
    except Exception:  # health: allow BLE001 -- an unreadable config must not cost the switch or its line
        logger.debug("no configured name for a custom lane", exc_info=True)
        name = provider
    name = requested if name == "custom" and requested.lower() not in ("", "auto", "custom") else name
    return name.removeprefix("custom:")


def per_hop_line_on(key: str) -> bool:
    """``model.announce_route_change`` / ``announce_recovery``: a 🔄 line at every switch, only when the config asks.
    gateway/route_episode.py tells the chat once per episode; an unreadable config adds nothing to that."""
    try:
        from hermes_cli.config import read_raw_config
        from utils import is_truthy_value
        return is_truthy_value(read_raw_config()["model"][key], default=False)
    except Exception:  # health: allow BLE001 -- an unreadable or absent setting is the default, off
        return False


def shown_failure(reason: FailoverReason | None, ledger_row: dict | None) -> FailoverReason | None:
    """The failure a notice names. An attempt that ended on our own timer after a recorded error
    (``cause_wait``) names that error, never the timer (t_94a2b0e4)."""
    if ledger_row and ledger_row.get("cause_wait") and ledger_row.get("reason"):
        try:
            return FailoverReason(ledger_row["reason"])
        except ValueError:
            return ledger_row["reason"]
    return reason


def recorded_cause(reason: FailoverReason | None, shown: FailoverReason | None, ledger_row: dict | None) -> str | None:
    """What a kanban worker records beside ``reason`` when the chat line names another failure, else None."""
    from agent.fallback_policy import head_label_override
    try:
        if ledger_row and head_label_override(ledger_row) == CONNECT_FAILED:
            return "connect_failed"
    except Exception:  # health: allow BLE001 -- a label failure must not cost the chat its switch line
        logger.debug("no head label for the recorded cause", exc_info=True)
    shown = shown_failure(shown if shown is not None else reason, ledger_row)
    return None if shown == reason else str(getattr(shown, "value", shown))


def record_fallback_trigger(agent, reason: FailoverReason | None, error_text: str) -> None:
    """Remember the provider's words for the switch this failure may cause. Masked here, while the
    failing route's credentials are still on the agent: a provider echoing an opaque key back
    (``Credential <key> rejected``) is caught by value, which pattern masking alone can miss."""
    from agent.credential_pool_errors import redact_error_text
    known = (getattr(agent, "api_key", None), getattr(agent, "_anthropic_api_key", None))
    agent._fallback_trigger = (reason, redact_error_text(str(error_text or ""), known))


def fallback_trigger_text(agent, reason: FailoverReason | None) -> str:
    """The reason label plus the provider's own error. The error handler that classified the failure
    stashes ``(reason, summary)`` on ``_fallback_trigger``; it is used once, and only by a switch for
    that same reason, so an empty-response or truncation switch never borrows an older error."""
    label = fallback_reason_text(reason)
    stashed = getattr(agent, "_fallback_trigger", None)
    agent._fallback_trigger = None
    if not (isinstance(stashed, tuple) and len(stashed) == 2 and reason is not None and stashed[0] == reason):
        return label
    from agent.redact import redact_sensitive_text
    detail = " ".join(redact_sensitive_text(str(stashed[1] or "")).split())
    if not detail:
        return label
    if len(detail) > _FALLBACK_DETAIL_MAX_CHARS:
        detail = detail[:_FALLBACK_DETAIL_MAX_CHARS - 1].rstrip() + "…"
    return f"{label}: {detail}"


def fallback_notice_hidden(agent) -> bool:
    """A background wake turn (a completed process, a plugin's scheduled check: no user message) shows
    no switch notice. Most of those turns end silent, and the notice is posted before anyone knows,
    so during an outage every wake would post one into the chat. The kind is known at turn start,
    so a turn the user sent still gets its notice before the fallback answers."""
    from gateway.response_filters import is_machinery_display_kind
    return is_machinery_display_kind(getattr(agent, "_turn_display_kind", None))


def surface_hidden_fallback(agent) -> None:
    """Turn-start reconciliation of a switch a wake turn did not show (call after the primary-restore
    attempt). The fallback still serving (a quota cooldown keeps it across turns): the next turn the
    user watches announces the held notice before it runs, so a hidden switch is never an
    undisclosed one. The primary back: the user never saw it leave, so the held notice is dropped."""
    held = getattr(agent, "_hidden_fallback_notice", None)
    if not held or fallback_notice_hidden(agent):
        return
    agent._hidden_fallback_notice = None
    if getattr(agent, "_provider_fallback_active", False):
        announce_fallback_switch(agent, held)


def announce_primary_restored(agent, previous_model: str, previous_provider: str) -> None:
    """The recovery line after a turn-start restore. None for a switch the user never saw (hidden
    on a wake turn), and none on a wake turn: during an outage each wake would restore, re-fail and
    post it again."""
    unseen = getattr(agent, "_hidden_fallback_notice", None)
    agent._hidden_fallback_notice = None
    if unseen or fallback_notice_hidden(agent):
        return
    try:
        agent._emit_diagnostic_status(
            f"✅ Primary model restored: {agent.model} via {agent.provider}; "
            f"fallback {previous_model} via {previous_provider} is no longer active.")
    except Exception:  # health: allow BLE001 -- a surface failure must never undo a successful restore
        logger.debug("primary restored notice failed to emit", exc_info=True)


def announce_fallback_switch(agent, notice: str) -> None:
    """Show the switch now, before the fallback model starts answering: the user must see which
    model this turn runs on while it runs, not after it ends. Display-only (status rail), so the
    cached prompt is untouched; it obeys the muted-warnings setting like every diagnostic. Not
    buffered with the retry chatter, so a terminal-failure flush cannot repeat it.

    Its own ``fallback`` kind: messaging adapters edit one status message per kind in a turn, so on
    the shared ``lifecycle`` kind the next retry or re-prompt line replaced it (Telegram)."""
    if fallback_notice_hidden(agent):
        logger.info("fallback switch notice not shown on a background wake turn: %s", notice)
        agent._hidden_fallback_notice = notice
        return
    agent._hidden_fallback_notice = None
    from gateway.warning_notifications import DiagnosticText
    try:
        agent._emit_status_kind(FALLBACK_STATUS_KIND, DiagnosticText(notice), origin="fallback_switch")
    except Exception:  # health: allow BLE001 -- a surface failure must never fail the switch itself
        logger.debug("fallback switch notice failed to emit", exc_info=True)


FALLBACK_STATUS_KIND = "fallback"


# Replies another program or model reads: a line added to them could break their format.
_MACHINE_READ_PLATFORMS = frozenset({"subagent", "cron", "api_server"})


def name_context_refusal(agent, result) -> None:
    """End the reply of a turn that left a route refusing it as too large (``turn_overflow``) with one
    line naming both routes. Delivery text only: the stored transcript keeps the model's own words. A
    reply meant to stay silent is left alone, or the marker would no longer silence it. So is the reply
    of a finite command-line run (``chat --quiet``, ``-z``): its caller may parse stdout."""
    refused = agent._context_refusal_route
    if refused is None or agent.platform in _MACHINE_READ_PLATFORMS or result.get("completed") is not True:
        return
    from gateway.response_filters import is_autonomous_silence_response
    from gateway.session_finite import is_finite_turn
    if is_finite_turn():
        return
    text = result.get("final_response")
    if result.get("failed") or not isinstance(text, str) or not text.strip() or is_autonomous_silence_response(text):
        return
    result["final_response"] = (f"{text}\n\n{refused[0]}/{refused[1]} refused this conversation as too large; "
                                f"{agent.provider}/{agent.model} answered.")
