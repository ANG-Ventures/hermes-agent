"""One chat line when a session's replies leave its expected route, one when they are back (t_446cee77).

The expected route is the chat's model pin, else the session's primary. An episode opens with the first
reply another route gave because the expected one failed, and closes with the first reply on the expected
route again:

* ``⚠️ replying on B, not A — <why>; next try after Thu 14:32 PST`` opens it;
* ``⚠️ still replying on B, not A — ...`` follows only when a repeat refusal moved the return time;
* ``✅ back on A`` closes it, only when the chat saw the opening line.

Any turn whose reply is delivered counts, whoever started it: a wake's reply is read in the chat too. A turn
that delivers nothing posts nothing, and the next delivered one tells what is still true (t_8e149401).

A turn that FAILS off the expected route is no route's reply, so it neither opens nor closes an episode. Its
own message says it instead (t_48d76a72): ``⚠️ A could not answer (<why>; next try after ...), so B was tried
in its place and refused this message.``

The open episode is stored on the session entry, so an agent rebuild or a gateway restart neither repeats
the first line nor loses the last one. ``model.announce_route_episodes: false`` switches every line of this
module off. The per-hop 🔄 lines (``model.announce_route_change`` / ``announce_recovery``) repeat these at
every switch and are posted only when the config turns them on.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Optional

from agent.error_classifier import FailoverReason
from agent.fallback_notice import lane_name
from agent.notice_text import NoticeKind, NoticeText
from agent.route_reasons import failover_phrase

logger = logging.getLogger(__name__)

METADATA_KEY = "route_episode"
# A return time that moved by less than this is not worth a second line. It is also the shortest wait
# that gets one: a lane retried every few minutes would otherwise post at every third refusal.
EXTENDED_BY_S = 600.0


def announce_served_route(turn: Any, model: Any, provider: Any, result: dict, final_response: Any) -> Any:
    """Turn end: tell the chat when the route that gave this reply is not the expected one. Returns the turn's
    text, which a failed turn's sentence is part of. Never raises."""
    line = _served_route_line(turn, model, provider, result, final_response)
    return with_failed_route(turn, result, final_response, line) if line else final_response


def with_failed_route(turn: Any, result: dict, final_response: Any, line: str) -> str:
    """The failed turn's message with ``line`` first. The text is made ready for the chat before that: the
    filter that hides a raw provider error knows one by how the text starts."""
    from gateway.run import _normalize_empty_agent_response, _sanitize_gateway_final_response
    text = _normalize_empty_agent_response(result, final_response or "")
    return f"{line}\n\n{_sanitize_gateway_final_response(turn._ctx.source.platform, text)}".rstrip()


def _served_route_line(turn: Any, model: Any, provider: Any, result: dict, final_response: Any) -> Optional[str]:
    """Posts the line of a delivered reply; returns the sentence of a failed turn."""
    from gateway.response_filters import is_intentional_silence_agent_result, is_machinery_display_kind
    ctx = turn._ctx
    machinery = is_machinery_display_kind(ctx.effective_display_kind)
    failed = bool(result.get("failed"))
    if not (final_response or failed) or is_intentional_silence_agent_result(
            result, final_response, internal=machinery):
        return None
    store = getattr(turn._runner, "session_store", None)
    if getattr(type(store), "lookup_chat_model_pin", None) is None or not _enabled(ctx.user_config):
        return None
    try:
        from agent.chat_completion_helpers import chat_pin_is_own, format_chat_pin_notice
        from agent.conversation_loop import is_interrupt_placeholder
        from gateway.session_cli_turn import turn_selects_route
        agent = (ctx.agent_holder or [None])[0]
        served = {"provider": provider, "model": model, "base_url": getattr(agent, "base_url", None),
                  "requested_provider": getattr(agent, "requested_provider", None)}
        _, pin = store.lookup_chat_model_pin(ctx.source)  # ty: ignore[missing-union-attribute]  # checked store
        if pin and not chat_pin_is_own(agent, pin, store.get_chat_model_pin(ctx.session_key)[1]):  # ty: ignore[missing-union-attribute]  # checked store
            # Another session's reply in a pinned chat: one line per reply, wakes included.
            notice = format_chat_pin_notice(model, lane_name(served), pin, reason=result.get("failure_reason"))
            if notice and final_response:
                _tell(turn, notice)
            return None
        if agent is None:
            return None
        # A wake whose text the chat never gets: a muted diagnostic, or the placeholder of a cut turn.
        if machinery and (ctx.mute_notification_reply or is_interrupt_placeholder(final_response)):
            return None
        if turn_selects_route(turn):  # the route the turn itself asked for is the expected one
            episode: _Episode = _SelectedRouteEpisode(turn, store, agent, _own_route(agent), pinned=False)
        else:
            episode = _Episode(turn, store, agent, pin or _own_route(agent), pinned=bool(pin))
        if failed:  # no route's reply: the episode stays as it is
            return episode.failed_line(served, result.get("failure_reason"))
        episode.step(served)
    except Exception:
        logger.warning("route episode announcement failed", exc_info=True)
    return None


def announce_in_process_route(agent: Any, result: Any, display_kind: Any) -> None:
    """The same lines for a turn that runs outside a gateway (``hermes serve`` keeping its own sessions): they go
    to the agent's status callback and the open episode lives as long as the agent does. Never raises."""
    from agent.conversation_loop import is_interrupt_placeholder
    from gateway.response_filters import is_intentional_silence_agent_result, is_machinery_display_kind
    try:
        result = result if isinstance(result, dict) else {}
        reply, failed = result.get("final_response"), bool(result.get("failed"))
        machinery = is_machinery_display_kind(display_kind)
        if not (reply or failed) or is_intentional_silence_agent_result(result, reply, internal=machinery) or (
                machinery and is_interrupt_placeholder(reply)) or getattr(agent, "_mute_notification_reply", False):
            return
        from hermes_cli.config import read_raw_config
        if not _enabled(read_raw_config()):
            return
        episode = _InProcessEpisode(None, None, agent, _own_route(agent), pinned=False)
        served = {k: getattr(agent, k, None) for k in ("provider", "model", "requested_provider", "base_url")}
        if not failed:
            episode.step(served)
        elif line := episode.failed_line(served, result.get("failure_reason")):
            episode._post(line)
    except Exception:
        logger.warning("route episode announcement failed", exc_info=True)


def pre_agent_notice_sent(agent: Any, fut: Any) -> None:
    """The "A unavailable; using B" line went out, so an episode need not tell that departure again. A
    send the platform refuses (``fut``; None for a local viewer) takes that back."""
    if agent is None:
        return

    def _settle(sent: Any) -> None:
        agent._pre_agent_notice_told = (not sent.cancelled() and sent.exception() is None
                                        and bool(getattr(sent.result(), "success", False)))

    agent._pre_agent_notice_told = True
    if fut is not None:
        fut.add_done_callback(_settle)


def _tell(turn: Any, line: NoticeText) -> bool:
    """Post one line where this turn's reply is read; False when nobody could get it. An API reply is read on
    its request's own stream: the API adapter cannot send, so a line given to it would only queue forever."""
    from gateway.config import Platform
    from gateway.session_api_turn import publish_api_status
    streamed = publish_api_status(getattr(turn, "_approval_owner", None), "info", line)
    if turn._ctx.source.platform == Platform.API_SERVER:
        return streamed
    return bool(turn._status_callback_sync("info", line)) or streamed


def is_departure_line(text: str) -> bool:
    """One of this module's ⚠️ lines (``away_line``), not the per-hop 🔄 or the cross-session pin line."""
    return text.startswith(("⚠️ replying on ", "⚠️ still replying on ")) and ", not " in text


def _enabled(user_config: Any) -> bool:
    from utils import is_truthy_value
    model = (user_config or {}).get("model")
    return not isinstance(model, dict) or is_truthy_value(model.get("announce_route_episodes"), default=True)


def _pre_agent(agent: Any) -> bool:
    return getattr(agent, "_pre_agent_fallback", False) is True


def _own_route(agent: Any) -> dict:
    """The session's primary; an agent built on a resolution-time fallback stands in for another one."""
    route = getattr(agent, "_pre_agent_primary_route" if _pre_agent(agent) else "_primary_runtime", None)
    if not isinstance(route, dict):
        return {}
    if _pre_agent(agent) and str(route.get("provider") or "auto").strip().lower() == "auto":
        # The config names no provider: the one the resolver had picked when it failed.
        return {**route, "provider": (getattr(agent, "_pre_agent_away", None) or {}).get("provider") or None}
    return route


def _provider_id(route: dict) -> str:
    """The provider a route resolves to, whatever its spelling: an alias (``claude``) is its provider, and a
    named custom entry's ``custom`` runtime is that entry."""
    from hermes_cli.auth import AuthError, resolve_provider
    from hermes_cli.runtime_provider_custom import session_provider_identity
    name = session_provider_identity(route.get("provider"), route.get("requested_provider"), route.get("base_url"),
                                     route.get("model")).lower()
    if name in ("", "auto"):
        return ""
    try:
        return resolve_provider(name)
    except AuthError:
        return name  # a custom entry's own name


def _same_route(a: dict, b: dict) -> bool:
    from agent.chat_completion_helpers import _model_matches_pin, _route_matches_pin
    if _route_matches_pin(*({**r, "provider": lane_name(r)} for r in (a, b))):
        return True
    # Every ``providers:`` entry runs as ``custom``: with both endpoints known, that word alone is no match.
    if _route_matches_pin(a, b) and not (a.get("provider") == "custom" and a.get("base_url") and b.get("base_url")):
        return True
    return bool(a.get("model")) and _model_matches_pin(a["model"], b) and _provider_id(a) == _provider_id(b) != ""


class _Episode:
    def __init__(self, turn: Any, store: Any, agent: Any, expected: dict, *, pinned: bool) -> None:
        self.turn, self.store, self.agent, self.pinned = turn, store, agent, pinned
        self.route = expected
        self.expected = {"provider": lane_name(expected), "model": expected.get("model")}

    def step(self, served: dict) -> None:
        from agent.chat_completion_helpers import _format_model_route_label
        if not (self.expected["model"] and served["model"]):
            return
        opened = self._load()
        if opened and not _same_route(opened["expected"], self.route):
            # The user (or config) expects another route now: that is no return.
            self._discard_unsent()
            self._save(None)
            opened = None
        # An open episode keeps the spelling its first line used.
        named = opened["expected"] if opened else self.expected
        label = _format_model_route_label(named["provider"], named["model"])
        if _same_route(served, self.route):
            if opened:
                self._returned(opened, label)
        elif self._is_away():
            self._left(opened, _format_model_route_label(lane_name(served), served["model"]), label)

    def failed_line(self, served: dict, reason: Any) -> Optional[str]:
        """What a turn that failed off the expected route says in its own message; None on that route."""
        from agent.chat_completion_helpers import _format_model_route_label
        from agent.fallback_cause import away_reason_text
        if not (self.expected["model"] and served["model"]) or _same_route(served, self.route) or not self._is_away():
            return None
        expected, tried = (_format_model_route_label(lane_name(r), r["model"]) for r in (self.expected, served))
        phrase = failover_phrase(reason)
        if phrase is None:  # our own side ended the turn, not that model
            ended = f"this turn ran on {tried} and failed"
        elif reason == FailoverReason.content_policy_blocked.value:
            ended = f"{tried} was tried in its place and refused this message"
        else:
            ended = f"{tried} was tried in its place and failed too ({phrase})"
        # The fixed phrase, without the vendor's own words: the tried model's are quoted under this sentence.
        away = self._away() or {}
        why = away_reason_text({**away, "why": away.get("cause") or away.get("why")}, time.time())
        return f"⚠️ {expected} could not answer ({why}), so {ended}."

    def _is_away(self) -> bool:
        return self.pinned or _pre_agent(self.agent) or self._fell_back()

    def _fell_back(self) -> bool:
        return getattr(self.agent, "_provider_fallback_active", False) is True

    def _left(self, opened: Optional[dict], live: str, label: str) -> None:
        from agent.fallback_cause import away_line, return_time
        self._resend_unsent()  # still off the route: a line that was not sent is due
        if opened and not opened["shown"] and self._muted():
            return
        now, away = time.time(), self._away()
        back_at = return_time(away, now)
        still = bool(opened and opened["shown"])
        if still and not (back_at and min(back_at - opened["back_at"], back_at - now) > EXTENDED_BY_S):
            return
        # A resolution-time fallback may have told it before the turn ("A unavailable; using B"); when that
        # line was muted or lost, this one tells it.
        told = _pre_agent(self.agent) and getattr(self.agent, "_pre_agent_notice_told", False) is True
        line = "" if told and not still else away_line(live, label, away, now, still=still)
        shown = not line or self._post(line)
        if still and not shown:
            return  # nothing was sent: the next reply off the route says it
        if shown:
            # A wake turn holds the "A unavailable; using B" line back for the next person's turn: told now.
            self.agent._pending_fallback_notice = self.agent._hidden_fallback_notice = None
        # A line without a time promised nothing later than the moment it was posted.
        self._save({"expected": opened["expected"] if opened else self.expected, "shown": shown, "back_at": back_at or now,
                    "line": opened["line"] if still else line})

    def _returned(self, opened: dict, label: str) -> None:
        unsent = self._discard_unsent()
        if opened["shown"] and opened["line"] not in unsent and not self._post(f"✅ back on {label}"):
            return  # nothing was sent: the next reply on this route says it
        self._save(None)

    def _resend_unsent(self) -> None:
        self.turn._flush_route_notice_outbox(episode=True)

    def _discard_unsent(self) -> list:
        """A departure still waiting for redelivery was never seen, and is no longer true."""
        from gateway.route_notice_outbox import default_outbox
        return default_outbox().discard(
            self.turn._route_notice_chat_key(), self.turn._ctx.session_key or "", is_departure_line)

    def _away(self) -> Optional[dict]:
        if _pre_agent(self.agent):
            return getattr(self.agent, "_pre_agent_away", None)
        if not self._fell_back():
            return None
        event = getattr(self.agent, "_last_fallback_event", None)
        if isinstance(event, dict) and event.get("away"):
            return event["away"]
        from agent.fallback_wiring import sticky_away
        return sticky_away(self.agent)

    def _post(self, line: str) -> bool:
        return _tell(self.turn, NoticeText(line, NoticeKind.ROUTE_CHANGE))

    def _muted(self) -> bool:
        from gateway.response_filters import route_notice_muted
        return route_notice_muted(self.turn._ctx.source, self.turn._ctx.user_config)

    def _load(self) -> Optional[dict]:
        # The agent's copy serves a session that has no routing entry.
        return (self.store.get_session_metadata(self.turn._ctx.session_key, METADATA_KEY)
                or getattr(self.agent, "_route_episode", None))

    def _save(self, state: Optional[dict]) -> None:
        self.agent._route_episode = state
        self.store.set_session_metadata(self.turn._ctx.session_key, METADATA_KEY, state)


class _SelectedRouteEpisode(_Episode):
    """A turn that names its own route (an API request's model, ``/model --once``). Kept on the agent built for
    that route: the session's own episode and its queued line are about another route and stay as they are."""

    def _resend_unsent(self) -> None:
        pass

    def _discard_unsent(self) -> list:
        return []

    def _load(self) -> Optional[dict]:
        return getattr(self.agent, "_selected_route_episode", None)

    def _save(self, state: Optional[dict]) -> None:
        self.agent._selected_route_episode = state


class _InProcessEpisode(_SelectedRouteEpisode):
    """No gateway turn, store or outbox: what the agent's own status callback takes is told."""

    def _muted(self) -> bool:
        return False

    def _post(self, line: str) -> bool:
        return self.agent._emit_status(NoticeText(line, NoticeKind.ROUTE_CHANGE))
