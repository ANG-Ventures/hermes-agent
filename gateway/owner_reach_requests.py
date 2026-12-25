"""Which requests from a desktop, web, CLI or worker client are sent with nobody at the keyboard.

``gateway.owner_reach`` counts every other request as the owner being there. So a client poll that is missing here
keeps every question from reaching him while that client is open; ``tests-js/owner-reach-client-polls.test.ts``
reads the clients' timers and fails on one. A request a person can also send by hand is listed when the client
sends it on its own as well: the desktop app says separately when he last touched the computer (``client.activity``).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

# Polls, reads and re-attaches after a reconnect, metrics, and requests from workers and other gateways.
AUTOMATIC = frozenset({
    "a2a.forward", "approval.pending", "approval.received", "billing.state", "bot_delivery.list", "bot_relay.cancel",
    "bot_relay.deliver", "bot_relay.outbox.drain", "bot_relay.reply", "bot_relay.roster.sync", "bot_relay.settle",
    "client.activity", "client.capabilities", "client.hello", "commands.catalog", "config.get", "connectors.accounts",
    "connectors.catalog", "connectors.list", "connectors.operation.status", "connectors.policy.get",
    "connectors.tools", "cron.cancel", "cron.recover", "cron.status", "cron.submit", "delegation.status",
    "display.observe", "display.status", "display.thumbnail", "free_tier.challenge_result", "free_tier.claim_nudge",
    "free_tier.provision", "free_tier.status", "gateway.ping", "groups.capabilities", "groups.list", "groups.list_all",
    "groups.log", "groups.peer.invite", "groups.peer.register", "groups.replica_state", "groups.replicate",
    "groups.state", "i18n.catalog", "i18n.languages", "image.render", "inbox.list", "kanban.run", "learning.frames",
    "mcp.servers.list", "mcp.servers.status", "model.options", "onboarding.state", "pet.cells", "pet.gallery",
    "pet.generate.status", "pet.info", "pet.info.meta", "pet.thumb", "ping", "plugins.catalog.lookup", "process.list",
    "profiles.describe", "profiles.get_asset", "profiles.list", "projects.discover_repos", "projects.list",
    "projects.project_sessions", "projects.record_repos", "projects.tree", "prompt.history.list", "prompt.receipt",
    "provider.auth.refresh", "provider.auth.status", "runtime.describe", "session.activate", "session.active_list",
    "session.context_breakdown", "session.control.read", "session.detach", "session.events.since", "session.history",
    "session.info", "session.list", "session.most_recent", "session.resume", "session.stats", "session.usage",
    "session.worktrees", "setup.runtime_check", "setup.status", "shared_metrics.desktop_connections",
    "shared_metrics.desktop_daily", "shared_metrics.desktop_dislike", "shared_metrics.desktop_feature_use",
    "shared_metrics.desktop_friction", "shared_metrics.desktop_long_frames", "shared_metrics.desktop_onboarding",
    "shared_metrics.startup_latency", "shared_metrics.status", "shared_metrics.update_run", "spawn_tree.save",
    "subagent.list", "subagent.roster", "subagent.tail", "subscription.state", "system.battery", "terminal.resize",
    "vault.list", "vault.sources", "wake.feed", "wake.pause", "wake.resume", "wake.status", "worker.adopt",
    "worker.persist", "worker.register"})

_MIRRORED_TOGGLES = frozenset({"display.message_reactions", "display.in_app_tips", "display.in_app_tours"})
_LOOP_CALLS = frozenset({
    "abandon_blocker_verify", "abandon_fire", "abandon_tick", "complete_tick", "due_prompt", "evaluate_after_turn",
    "fire_tick", "goal_blocks_tick", "is_waiting", "start_blocker_verify", "state"})


def _reads(params: dict) -> bool:
    action = params.get("action")
    return action in ("list", "presence") or (action == "auto_update" and "enable" not in params)


def _unless_saved(params: dict) -> bool:
    return not params.get("persist")


# Sent by hand too, and told apart by their parameters.
AUTOMATIC_WHEN: dict[str, Callable[[dict], bool]] = {
    "complete.path": lambda p: p.get("word") == "@file:",  # the composer's suggestions when a chat opens
    "config.set": lambda p: p.get("key") in _MIRRORED_TOGGLES,  # the desktop repeats these on every connect
    "cron.manage": _reads,
    "plugins.manage": _reads,
    "profiles.configure": lambda p: set(p.get("ui_meta") or ()) == {"hermes-bots-groups"},  # the group chat sync
    # finite: `chat -q`, run by scripts. A display kind other than hidden: a notification the CLI turns into a turn.
    "prompt.submit": lambda p: bool(p.get("finite")) or p.get("display_kind") not in (None, "", "hidden"),
    "reload.mcp": lambda p: "rev" in p,  # the TUI saw the config change
    "session.automation": lambda p: p.get("call") in _LOOP_CALLS,  # the CLI's goal, loop and heartbeat timers
    "session.create": lambda p: p.get("source") in ("tool", "oneshot") or bool(p.get("hidden")),
    "skills.manage": _reads,
    "slash.exec": lambda p: p.get("command") == "goal status",
    "wake.start": _unless_saved,
    "wake.stop": _unless_saved,
}

# What the gateway asks a window, which answers by itself. Any other answer is a person's.
_ANSWERED_BY_THE_WINDOW = frozenset({
    "device.cancel", "device.exec", "device.release", "preview.act", "preview.read", "terminal.read", "theme.apply",
    "tour", "window.read"})

_AUTOMATIC_PATH = re.compile(
    r"/api/(auth/ws-ticket|webapp/(socket-ticket|experiments/evaluate)|sessions/owner-backfill"
    r"|profiles/sessions/pull-requests|audio/(speak|stt-lease|tts-lease|voice-live/session)"
    r"|git/review/pr-list"  # a read: the sidebar and the composer refresh the state of pull requests
    r"|cloud/(machines/refresh|agents/[^/]+/(token|connect)))")
_RELAYED = re.compile(r"/api/relay/[^/]+(?=/)")

# Terminal sizes, and what a terminal emulator answers to a program's own query. Keys, paste and the mouse are his.
_TERMINAL_REPLY = re.compile(
    rb"(?:\x1b\[RESIZE:\d+;\d+\]|\x1b\[(?:[?>=][0-9;]*c|\?\d+u|\??[0-9;]+(?:[Rnt]|\$y))"
    rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1bP[^\x1b]*\x1b\\)+")
# First byte of a remote-screen message without input: the handshake, pixel format, encodings, "send me the picture".
_SCREEN_REQUEST = frozenset({0, 1, 2, 3, ord("R"), 150, 248})


def _is_window_answer(frame: dict) -> bool:
    from gateway import session_server_requests
    from tui_gateway import server_requests
    error = frame.get("error")
    if isinstance(error, dict) and error.get("code") in session_server_requests.DECLINE_CODES:
        return True
    asked = session_server_requests.open_method(frame.get("id")) or server_requests.open_method(frame.get("id"))
    return asked in _ANSWERED_BY_THE_WINDOW


def is_automatic(frame: Any) -> bool:
    """One frame of the session socket. In doubt False: it counts as the owner."""
    if not isinstance(frame, dict):
        return False
    method, params = frame.get("method"), frame.get("params")
    if method is None:
        return _is_window_answer(frame)
    when = AUTOMATIC_WHEN.get(method)
    return method in AUTOMATIC or (when is not None and when(params if isinstance(params, dict) else {}))


def direct_path(path: str) -> str:
    """The path on the gateway that serves it: the Webapp reaches other gateways under ``/api/relay/<id>``."""
    return _RELAYED.sub("", path, count=1) if path.startswith("/api/relay/") else path


def is_automatic_path(path: str) -> bool:
    return _AUTOMATIC_PATH.fullmatch(direct_path(path)) is not None


def is_automatic_message(path: str, message: dict) -> bool:
    """One message on a terminal or remote-screen socket."""
    data = message.get("bytes")
    if data is None:
        data = (message.get("text") or "").encode()
    if path == "/api/display/ws":
        return bool(data) and data[0] in _SCREEN_REQUEST
    return path in ("/api/pty", "/api/host-terminal") and _TERMINAL_REPLY.fullmatch(data) is not None
